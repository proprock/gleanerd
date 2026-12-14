"""Comparison requests do not repeat an unedited prefix of the current text."""

import io
import json
from itertools import count

import pytest

from gleanerd import metrics
from gleanerd.model import (
    ModelClient,
    ModelSettings,
    ModelSource,
    ModelTimeout,
    observe_model,
)

_SETTINGS = ModelSettings("http://127.0.0.1:8080/v1", "fixture")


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
    ("revision", "compact"),
    [(1, True), (2, False)],
)
def test_comparison_keeps_full_support_without_repeating_unedited_prefix(
    tmp_path, revision, compact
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
    client = ModelClient(_SETTINGS, opener=endpoint)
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


_INCOMING = ModelSource(987654321, "Закрытая новость " * 200, "local")


_SUPPORT = ModelSource(123456789, "Private evidence " * 200, "local")


class _Endpoint_comparison_cost:
    def __init__(self, **fields):
        self.fields = fields

    def open(self, request, *, timeout):
        decision = {
            "decision": "unrelated",
            "story_id": None,
            "publication_ids": [_INCOMING.id],
        }
        response = {
            "choices": [{"message": {"content": json.dumps(decision)}}],
            **self.fields,
        }
        return io.BytesIO(json.dumps(response).encode())


def test_comparison_cost_counts_only_submitted_text_after_compaction(monkeypatch):
    monkeypatch.setattr(metrics, "perf_counter", count(0.0, 0.1).__next__)
    client = ModelClient(
        _SETTINGS,
        opener=_Endpoint_comparison_cost(
            usage={"prompt_tokens": 4201, "completion_tokens": 25}
        ),
    )
    latest = ModelSource(2, "New facts", "local")
    prior = ModelSource(2, "Old facts", "local")
    candidates = {
        "private-story": _SUPPORT,
        "second": latest,
        **{str(i): ModelSource(i, "Текст", "local") for i in range(3, 6)},
    }

    with metrics.observe_cycle(emit=False) as stages, observe_model("model_comparison"):
        client.compare(
            _INCOMING,
            candidates,
            current={"second": latest},
            shown={"second": [latest, prior, prior]},
        )

    report = stages["model_comparison"].report()
    assert report["counts"] == {"requests": 1}
    assert report["failures"] == {}
    details = report["details"]
    assert isinstance(details, dict)
    assert details["submitted_5"] == 1
    assert details["incoming_chars"] == 3000
    assert details["support_chars"] == 3000 + 3 * len("Текст")
    assert details["current_chars"] == len(latest.text)
    assert details["history_chars"] == len(prior.text)
    assert details["truncated_inputs"] == 2
    assert details["prompt_tokens"] == 4201
    assert details["completion_tokens"] == 25
    assert details["outcome_unrelated"] == 1
    assert details["latency_lt_1s"] == 1
    serialized = json.dumps(report, ensure_ascii=False)
    for private in (
        "Закрытая",
        "Private evidence",
        "private-story",
        "987654321",
        "123456789",
    ):
        assert private not in serialized


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"usage": "private"},
        {"usage": {"prompt_tokens": -1, "completion_tokens": True}},
    ],
)
def test_unusable_usage_does_not_invalidate_comparison(fields):
    client = ModelClient(_SETTINGS, opener=_Endpoint_comparison_cost(**fields))
    with metrics.observe_cycle(emit=False) as stages, observe_model("model_comparison"):
        decision = client.compare(_INCOMING, {"first": _SUPPORT})

    assert decision.label == "unrelated"
    report = stages["model_comparison"].report()
    assert report["failures"] == {}
    details = report["details"]
    assert isinstance(details, dict)
    assert details["usage_missing"] == 1
    assert details.get("prompt_tokens", 0) == details.get("completion_tokens", 0) == 0
    assert "private" not in json.dumps(report)


def test_timeout_records_submitted_comparison_without_a_decision():
    class TimeoutEndpoint:
        def open(self, request, *, timeout):
            raise TimeoutError("private diagnostic")

    client = ModelClient(_SETTINGS, opener=TimeoutEndpoint())
    with (
        metrics.observe_cycle(emit=False) as stages,
        pytest.raises(ModelTimeout),
        observe_model("model_comparison"),
    ):
        client.compare(_INCOMING, {"first": _SUPPORT})

    report = stages["model_comparison"].report()
    assert report["counts"] == {"requests": 1}
    assert report["failures"] == {"timeout": 1}
    details = report["details"]
    assert isinstance(details, dict)
    assert details["submitted_1"] == 1
    assert details["support_chars"] == 3000
    assert not any(key.startswith("outcome_") for key in details)
    assert "private diagnostic" not in json.dumps(report)
