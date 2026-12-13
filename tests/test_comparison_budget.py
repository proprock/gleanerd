import io
import json
from pathlib import Path

import pytest

from gleanerd import metrics
from gleanerd.model import (
    ModelClient,
    ModelInputError,
    ModelSettings,
    ModelSource,
    observe_model,
)

_SETTINGS = ModelSettings(
    "http://127.0.0.1:8080/v1", "fixture", bounded_comparison=True
)


class _Endpoint:
    def __init__(self):
        self.requests = []

    def open(self, request, *, timeout):
        body = json.loads(request.data)
        self.requests.append(body)
        data = json.loads(body["messages"][1]["content"])
        reply = {
            "decision": "unrelated",
            "story_id": None,
            "publication_ids": [data["incoming"]["publication_id"]],
        }
        response = {"choices": [{"message": {"content": json.dumps(reply)}}]}
        return io.BytesIO(json.dumps(response).encode())


@pytest.mark.parametrize(
    ("padding", "denial", "correction"),
    [
        (
            "The team discussed routine matters. ",
            "The operator did not cancel 37 trains.",
            "Correction: only 12 trains were delayed.",
        ),
        (
            "На совещании обсудили текущие дела. ",
            "Перевозчик не отменял 37 поездов.",
            "Исправление: задержались только 12 поездов.",
        ),
    ],
    ids=("en", "ru"),
)
def test_long_input_keeps_middle_denial_and_final_correction(
    padding, denial, correction
):
    endpoint = _Endpoint()
    text = padding * 120 + denial + " " + padding * 120 + correction
    ModelClient(_SETTINGS, opener=endpoint).compare(
        ModelSource(1, text, "local"),
        {"service": ModelSource(2, "Rail service disruption.", "local")},
    )

    (request,) = endpoint.requests
    excerpt = json.loads(request["messages"][1]["content"])["incoming"]["text"]
    assert len(excerpt) <= 3000
    assert denial in excerpt
    assert correction in excerpt


def test_dense_claims_defer_before_request_and_count_over_budget():
    endpoint = _Endpoint()
    client = ModelClient(_SETTINGS, opener=endpoint)
    text = " ".join(f"Station {i} lost {i + 1} trains." for i in range(600))

    with (
        metrics.observe_cycle(emit=False) as stages,
        pytest.raises(ModelInputError),
        observe_model("model_comparison"),
    ):
        client.compare(
            ModelSource(1, text, "local"),
            {"service": ModelSource(2, "Rail service disruption.", "local")},
        )

    assert endpoint.requests == []
    assert stages["model_comparison"].details["over_budget"] == 1


def test_l9_correction_keeps_withdrawal_and_earlier_shown_revision():
    fixture = Path(__file__).parent / "fixtures" / "pilot_quality.json"
    texts = {
        row["id"]: row["text"]
        for row in json.loads(fixture.read_text())["publications"]
    }
    original = ModelSource(2, texts["l9-juniper-track-en"], "local")
    withdrawal = ModelSource(2, texts["l9-juniper-track-update"], "local")
    correction = ModelSource(1, texts["l9-juniper-track-correction"], "local")
    endpoint = _Endpoint()
    ModelClient(_SETTINGS, opener=endpoint).compare(
        correction,
        {"juniper": withdrawal},
        current={"juniper": withdrawal},
        shown={"juniper": [original]},
    )

    (request,) = endpoint.requests
    data = json.loads(request["messages"][1]["content"])
    (candidate,) = data["candidates"]
    assert data["incoming"]["text"] == correction.text
    assert candidate["current"]["text"] == withdrawal.text
    assert candidate["shown"] == [{"publication_id": 2, "text": original.text}]


def test_comparison_bounds_serialized_evidence_and_reserves_answer_for_five_stories():
    endpoint = _Endpoint()
    padding = "The meeting continued throughout the afternoon. " * 120
    stories = {
        str(i): ModelSource(i, padding + f"Route {i} was delayed.", "local")
        for i in range(1, 6)
    }
    ModelClient(_SETTINGS, opener=endpoint).compare(
        ModelSource(6, padding + "Route 4 resumed service.", "local"),
        stories,
        current=stories,
    )

    (request,) = endpoint.requests
    content = request["messages"][1]["content"]
    assert len(content) <= 12000
    assert request["max_tokens"] == 400
    candidates = json.loads(content)["candidates"]
    assert [row["story_id"] for row in candidates] == ["S1", "S2", "S3", "S4", "S5"]
    for i, row in enumerate(candidates, 1):
        assert f"Route {i} was delayed." in row["current"]["text"]


def test_budget_requires_explicit_opt_in(tmp_path):
    from gleanerd.config import ConfigError, load_config
    from gleanerd.model import configured_model

    config = tmp_path / "config.toml"
    base = '[model]\nendpoint="http://127.0.0.1:8000"\nname="test"\n[processing]\n'
    for mode in ("", "bounded_comparison=true"):
        config.write_text(base + mode)
        client = configured_model(load_config(config))
        assert client and client.settings.bounded_comparison == bool(mode)
    config.write_text(base + 'bounded_comparison="on"')
    with pytest.raises(ConfigError, match="bounded_comparison"):
        load_config(config)


@pytest.mark.parametrize(
    ("revision", "bounded", "compact"),
    [(1, False, True), (2, False, False), (1, True, False)],
)
def test_comparison_keeps_full_support_without_repeating_unedited_prefix(
    tmp_path, revision, bounded, compact
):
    from contextlib import closing
    from dataclasses import replace
    from datetime import UTC, datetime

    from gleanerd.config import Config
    from gleanerd.processing.candidates import MatchEvidence, StoryCandidate
    from gleanerd.processing.comparison import compare_publication
    from gleanerd.publications import Publication
    from gleanerd.storage import (
        Source,
        Story,
        mark_story_update_shown,
        open_database,
        pending_publications,
        save_processing_result,
        save_publication,
        save_source,
    )

    now = datetime(2026, 12, 12, tzinfo=UTC)
    text = "A" * 1200 + " The product is no longer available."
    endpoint = _Endpoint()
    client = ModelClient(
        replace(_SETTINGS, bounded_comparison=bounded), opener=endpoint
    )
    with closing(open_database(tmp_path / "db")) as db:
        save_source(db, Source("news", "rss", "https://example.org"))
        save_publication(db, Publication("news", "1", text, now))
        (original,) = pending_publications(db, limit=1)
        story = Story("story", text[:1200], "", 0, 1)
        assert save_processing_result(
            db, original, story, contribution="original", record_update=True
        )
        mark_story_update_shown(db, story.id, 1, shown_at=now)
        save_publication(db, Publication("news", "2", "Updated report.", now))
        (incoming,) = pending_publications(db, limit=1)
        candidate = StoryCandidate(
            story, replace(original, revision=revision), MatchEvidence()
        )
        compare_publication(
            db,
            Config(sources={"news": {}}),
            client,
            incoming,
            now=now,
            candidates=[candidate],
        )
    data = json.loads(endpoint.requests[0]["messages"][1]["content"])
    (row,) = data["candidates"]
    assert row["shown"] == []
    assert row["current"]["text"] == (text if compact else text[:1200])
    if compact:
        assert "text" not in row
    else:
        assert row["text"] == text
