import io
import json
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from gleanerd.config import Config
from gleanerd.model import ModelClient, ModelSettings
from gleanerd.publications import Publication
from gleanerd.storage import (
    Source,
    open_database,
    pending_publications,
    save_publication,
    save_source,
)

_CONFIG = Config(
    sources={"news": {"processing": "local"}},
    criteria={"keep": "A software release.", "drop": "An advertisement."},
    source_criteria={"news": {"keep": "highlight", "drop": "ignore"}},
)
_PUBLICATION = Publication(
    "news", "1", "Вышла новая версия.", datetime(2026, 12, 11, 12, tzinfo=UTC)
)


class _Endpoint:
    def __init__(self, matched, *, uncertain=False, before_response=None):
        self.result = {"matched": matched, "uncertain": uncertain}
        self.before_response = before_response
        self.requests = []

    def open(self, request, *, timeout):
        messages = json.loads(request.data)["messages"]
        self.requests.append(json.loads(messages[1]["content"]))
        if self.before_response is not None:
            self.before_response()
        body = {"choices": [{"message": {"content": json.dumps(self.result)}}]}
        return io.BytesIO(json.dumps(body).encode())


def _client(endpoint, *, model="fixture"):
    return ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", model), opener=endpoint
    )


@pytest.fixture
def database_path(tmp_path):
    path = tmp_path / "gleanerd.sqlite3"
    with closing(open_database(path)) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed.xml"))
        save_publication(db, _PUBLICATION)
    return path


@pytest.mark.parametrize(
    ("matched", "uncertain", "decision"),
    [
        ([], False, "normal"),
        (["drop"], False, "ignore"),
        (["keep", "drop"], False, "highlight"),
        ([], True, "uncertain"),
    ],
)
def test_criteria_decide_from_one_model_request(
    database_path, matched, uncertain, decision
):
    from gleanerd.processing.criteria import evaluate_criteria

    endpoint = _Endpoint(matched, uncertain=uncertain)
    with closing(open_database(database_path)) as db:
        (item,) = pending_publications(db, limit=1)
        result = evaluate_criteria(db, _CONFIG, _client(endpoint), item)

    assert result is not None
    assert (result.decision, sorted(result.matched)) == (decision, sorted(matched))
    (payload,) = endpoint.requests
    assert payload["publication"] == {
        "publication_id": item.id,
        "text": _PUBLICATION.text,
    }
    assert payload["criteria"] == _CONFIG.criteria


def test_unchanged_criteria_reuse_the_result_after_reopen(database_path):
    from gleanerd.processing.criteria import evaluate_criteria

    endpoint = _Endpoint(["keep"])
    with closing(open_database(database_path)) as db:
        (item,) = pending_publications(db, limit=1)
        first = evaluate_criteria(db, _CONFIG, _client(endpoint), item)
        assert first is not None
        assert first.decision == "highlight"

    with closing(open_database(database_path)) as db:
        save_publication(db, _PUBLICATION)
        (replayed,) = pending_publications(db, limit=1)
        assert evaluate_criteria(db, _CONFIG, _client(endpoint), replayed) == first

    assert len(endpoint.requests) == 1


@pytest.mark.parametrize("change", ["revision", "prompt", "model"])
def test_changed_criteria_input_requires_a_new_evaluation(database_path, change):
    from gleanerd.processing.criteria import evaluate_criteria

    endpoint = _Endpoint(["keep"])
    with closing(open_database(database_path)) as db:
        (item,) = pending_publications(db, limit=1)
        assert evaluate_criteria(db, _CONFIG, _client(endpoint), item) is not None

        config = _CONFIG
        client = _client(endpoint)
        if change == "revision":
            save_publication(db, replace(_PUBLICATION, text="Появилось обновление."))
            (item,) = pending_publications(db, limit=1)
        if change == "prompt":
            config = replace(
                _CONFIG, criteria={**_CONFIG.criteria, "keep": "A security release."}
            )
        if change == "model":
            client = _client(endpoint, model="updated-fixture")
        endpoint.result = {"matched": ["drop"], "uncertain": False}
        result = evaluate_criteria(db, config, client, item)

    assert result is not None
    assert result.decision == "ignore"
    if change == "revision":
        assert endpoint.requests[-1]["publication"]["text"] == "Появилось обновление."
    if change == "prompt":
        assert endpoint.requests[-1]["criteria"]["keep"] == "A security release."
    assert len(endpoint.requests) == 2


def test_disabled_source_does_not_send_a_criteria_request(database_path):
    from gleanerd.processing.criteria import evaluate_criteria

    endpoint = _Endpoint(["keep"])
    config = replace(_CONFIG, sources={"news": {"processing": "disabled"}})
    with closing(open_database(database_path)) as db:
        (item,) = pending_publications(db, limit=1)
        assert evaluate_criteria(db, config, _client(endpoint), item) is None

    assert not endpoint.requests


def test_unknown_match_does_not_save_a_criteria_result(database_path):
    from gleanerd.processing.criteria import evaluate_criteria

    endpoint = _Endpoint(["unconfigured"])
    with closing(open_database(database_path)) as db:
        (item,) = pending_publications(db, limit=1)
        client = _client(endpoint)
        assert evaluate_criteria(db, _CONFIG, client, item) is None

        endpoint.result = {"matched": ["keep"], "uncertain": False}
        result = evaluate_criteria(db, _CONFIG, client, item)

    assert result is not None
    assert result.decision == "highlight"
    assert len(endpoint.requests) == 2


def test_edit_during_criteria_request_discards_the_old_result(database_path):
    from gleanerd.processing.criteria import evaluate_criteria

    def edit():
        with closing(open_database(database_path)) as concurrent:
            save_publication(
                concurrent, replace(_PUBLICATION, text="Вышло исправление.")
            )

    endpoint = _Endpoint(["keep"], before_response=edit)
    with closing(open_database(database_path)) as db:
        (original,) = pending_publications(db, limit=1)
        assert evaluate_criteria(db, _CONFIG, _client(endpoint), original) is None
        (revised,) = pending_publications(db, limit=1)
        assert revised.revision > original.revision

        revised_endpoint = _Endpoint(["drop"])
        result = evaluate_criteria(db, _CONFIG, _client(revised_endpoint), revised)

    assert result is not None
    assert result.decision == "ignore"
    assert len(revised_endpoint.requests) == 1


def test_a_channel_footer_is_left_out_of_the_criteria_request(tmp_path):
    from gleanerd.processing.criteria import evaluate_criteria

    footer = "💥 Subscribe to my channel — https://max.ru/example"
    endpoint = _Endpoint([])
    with closing(open_database(tmp_path / "footer.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed.xml"))
        for number in (1, 2):
            save_publication(
                db,
                replace(
                    _PUBLICATION, native_id=str(number), text=f"Old {number}\n{footer}"
                ),
            )
        save_publication(
            db,
            replace(
                _PUBLICATION, native_id="3", text=f"Traffic limits ahead.\n{footer}"
            ),
        )
        item = next(
            p
            for p in pending_publications(db, limit=5)
            if p.publication.native_id == "3"
        )
        assert evaluate_criteria(db, _CONFIG, _client(endpoint), item) is not None

    (payload,) = endpoint.requests
    assert payload["publication"]["text"] == "Traffic limits ahead."
