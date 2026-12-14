import io
import json
from contextlib import closing
from datetime import UTC, datetime

import pytest

from gleanerd.config import Config
from gleanerd.model import ModelClient, ModelSettings
from gleanerd.processing.pipeline import ProcessingResult, process_batch
from gleanerd.publications import Publication
from gleanerd.storage import (
    Source,
    eligible_story_updates,
    open_database,
    pending_publications,
    save_publication,
    save_source,
)

_NOW = datetime(2026, 12, 12, 10, tzinfo=UTC)
_CONFIG = Config(sources={"news": {"processing": "local"}})
_SETTINGS = ModelSettings("http://127.0.0.1:8080/v1", "fixture")


class _Endpoint:
    def __init__(self, mode):
        self.mode = mode
        self.calls = 0

    def open(self, request, *, timeout):
        self.calls += 1
        if self.mode == "timeout":
            raise TimeoutError
        if self.mode == "unavailable":
            raise OSError
        data = json.loads(json.loads(request.data)["messages"][1]["content"])
        (candidate,) = data["candidates"]
        reply = {
            "decision": "repeat",
            "story_id": candidate["story_id"],
            "publication_ids": [
                data["incoming"]["publication_id"],
                999 if self.mode == "invalid" else candidate["publication_id"],
            ],
        }
        return io.BytesIO(
            json.dumps(
                {"choices": [{"message": {"content": json.dumps(reply)}}]}
            ).encode()
        )


def _cycle(path, endpoint):
    with closing(open_database(path)) as db:
        return process_batch(
            db, _CONFIG, ModelClient(_SETTINGS, opener=endpoint), now=_NOW, limit=1
        )


@pytest.fixture
def queued(tmp_path):
    path = tmp_path / "test.sqlite3"
    with closing(open_database(path)) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed.xml"))
        save_publication(
            db, Publication("news", "original", "ACME-314 entered service.", _NOW)
        )
        save_publication(
            db, Publication("news", "copy", "Service began for ACME-314.", _NOW)
        )
    assert _cycle(path, _Endpoint("valid")) == ProcessingResult(processed=1)
    return path


@pytest.mark.parametrize("failure", ["invalid", "timeout"])
def test_third_comparison_failure_creates_one_reviewable_story(queued, failure):
    endpoint = _Endpoint(failure)
    for _ in range(2):
        assert _cycle(queued, endpoint) == ProcessingResult(deferred=1)
    assert _cycle(queued, endpoint) == ProcessingResult(processed=1)
    assert _cycle(queued, endpoint) == ProcessingResult()
    assert endpoint.calls == 3
    with closing(open_database(queued)) as db:
        original, fallback = eligible_story_updates(db)
        assert original.story_id != fallback.story_id
        assert fallback.contribution == "comparison_fallback"
        (decision,) = db.execute(
            "SELECT contribution FROM current_decisions WHERE publication_id=?",
            (fallback.publication_id,),
        )
        assert decision["contribution"] == "comparison_fallback"


def test_unavailable_endpoint_leaves_work_pending_until_valid_reply(queued):
    endpoint = _Endpoint("unavailable")
    for _ in range(4):
        assert _cycle(queued, endpoint) == ProcessingResult(deferred=1)
    with closing(open_database(queued)) as db:
        (copy,) = pending_publications(db, limit=2)
        assert len(eligible_story_updates(db)) == 1
    endpoint.mode = "valid"
    assert _cycle(queued, endpoint) == ProcessingResult(processed=1)
    assert _cycle(queued, endpoint) == ProcessingResult()
    assert endpoint.calls == 5
    with closing(open_database(queued)) as db:
        (original,) = eligible_story_updates(db)
        (link,) = db.execute(
            "SELECT story_id, contribution FROM story_sources WHERE publication_id=?",
            (copy.id,),
        )
        assert tuple(link) == (original.story_id, "repeat")
        assert (
            db.execute(
                "SELECT COUNT(*) FROM decision_log WHERE publication_id=? AND outcome='duplicate'",
                (copy.id,),
            ).fetchone()[0]
            == 1
        )


def test_upgrade_does_not_count_prior_outages_as_invalid_comparisons(queued):
    from gleanerd.storage import comparison_failures

    with closing(open_database(queued)) as db:
        db.execute("DROP TABLE comparison_failures")
        db.execute("ALTER TABLE publications DROP COLUMN has_media")
        db.execute("ALTER TABLE sources DROP COLUMN title")
        db.execute("ALTER TABLE telegram_test_parts DROP COLUMN transport")
        db.execute("ALTER TABLE story_updates DROP COLUMN announcement")
        db.execute("PRAGMA user_version=13")
        db.execute(
            "UPDATE publications SET processing_attempts=20 WHERE processing_state='pending'"
        )
    assert _cycle(queued, _Endpoint("invalid")) == ProcessingResult(deferred=1)
    with closing(open_database(queued)) as db:
        (item,) = pending_publications(db, limit=1)
        assert comparison_failures(db, item) == 1
        assert db.execute("pragma user_version").fetchone()[0] == 22
        assert not db.execute("pragma foreign_key_check").fetchall()


def test_retry_aliases_are_local_and_mapped_to_the_correct_story(queued):
    class Inspect(_Endpoint):
        def open(self, request, *, timeout):
            data = json.loads(json.loads(request.data)["messages"][1]["content"])
            assert data["incoming"]["publication_id"] == 1
            assert data["candidates"][0]["publication_id"] == 2
            return super().open(request, timeout=timeout)

    assert _cycle(queued, _Endpoint("invalid")) == ProcessingResult(deferred=1)
    assert _cycle(queued, Inspect("valid")) == ProcessingResult(processed=1)
    with closing(open_database(queued)) as db:
        assert (
            db.execute("select count(distinct story_id) from story_sources").fetchone()[
                0
            ]
            == 1
        )
        assert (
            db.execute(
                "select count(*) from decision_log where outcome='duplicate'"
            ).fetchone()[0]
            == 1
        )


def test_current_review_explains_deferred_comparison_without_raw_response(
    queued, capsys
):
    from gleanerd.decisions import print_decisions

    assert _cycle(queued, _Endpoint("invalid")) == ProcessingResult(deferred=1)
    with closing(open_database(queued)) as db:
        print_decisions(db, limit=1, publication_id=2, outcome="pending", history=False)
    record = json.loads(capsys.readouterr().out)
    assert record["comparison_failures"] == 1
    assert record["last_comparison_error"] == "invalid_reference"
