"""Settled decisions survive reloads, while actual revisions use the current profile."""

from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime

from gleanerd.app import export_due_digest
from gleanerd.config import Config
from gleanerd.model import ModelClient, ModelDecision, ModelSettings
from gleanerd.preferences import select_stories
from gleanerd.processing.pipeline import process_batch
from gleanerd.publications import Publication
from gleanerd.storage import Source, open_database, save_publication, save_source

_NOW = datetime(2026, 12, 12, tzinfo=UTC)
_FIRST = Config(
    sources={"news": {"processing": "local"}},
    topics={"science": {"terms": ["telescope"]}},
    telegram_mode="stream",
    destinations={"science": -1001234567890},
)
_CHANGED = replace(
    _FIRST,
    topics={"science": {"terms": ["galaxy"]}},
    interests={"exclude": ["telescope"]},
    criteria_mode="apply",
    criteria={"spotlight": "Discovery."},
    source_criteria={"news": {"spotlight": "highlight"}},
)
_POST = Publication(
    "news", "1", "Telescope found a star.", _NOW, "https://example.org/1"
)


class _NoRequests:
    def open(self, request, *, timeout):
        raise AssertionError("Unexpected inference")


def _seed(db, client):
    save_source(db, Source("news", "rss", "https://example.org/feed"))
    save_publication(db, _POST)
    assert process_batch(db, _FIRST, client, now=_NOW, limit=1).processed == 1
    assert select_stories(db, _FIRST, client=client, limit=1) == 1


def test_restart_preserves_audit_and_delivers_existing_selection_once(tmp_path):
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=_NoRequests()
    )
    path = tmp_path / "gleanerd.sqlite3"
    sent = []

    class Sender:
        def send(self, destination, html):
            sent.append((destination, html))
            return len(sent)

    with closing(open_database(path)) as db:
        _seed(db, client)
        history = db.execute("SELECT * FROM decision_log ORDER BY id").fetchall()
        assert len(history) == 1 and history[0]["outcome"] == "accepted"

    for config in (_CHANGED, _FIRST):
        with closing(open_database(path)) as db:
            assert process_batch(db, config, client, now=_NOW, limit=1).processed == 0
            assert select_stories(db, config, client=client, limit=1) == 0
            assert (
                db.execute("SELECT * FROM decision_log ORDER BY id").fetchall()
                == history
            )
        export_due_digest(
            config, data_dir=tmp_path, clock=lambda: _NOW, sender=Sender()
        )
        assert len(sent) == 1
    ((destination, html),) = sent
    assert destination == _FIRST.destinations["science"]
    assert "https://example.org/1" in html


def test_edited_story_uses_the_new_criteria_and_topic_terms(tmp_path):
    evaluated = []

    class Model(ModelClient):
        def match_criteria(self, source, criteria):
            evaluated.append((source.text, criteria))
            return ("spotlight",), False

        def compare(self, incoming, candidates, **kwargs):
            return ModelDecision("update", next(iter(candidates)), (incoming.id,))

    client = Model(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=_NoRequests()
    )
    with closing(open_database(tmp_path / "edit.db")) as db:
        _seed(db, client)
        edited = replace(_POST, text="Telescope found a new galaxy.")
        assert save_publication(db, edited)
        assert process_batch(db, _CHANGED, client, now=_NOW, limit=1).processed == 1
        assert select_stories(db, _CHANGED, client=client, limit=1) == 1
        assert evaluated == [(edited.text, _CHANGED.criteria)]
        original, revised = db.execute("SELECT * FROM decision_log ORDER BY id")
        assert original["story_id"] == revised["story_id"]
        assert revised["story_version"] == 2 and revised["revision"] == 2
        assert revised["criterion_decision"] == "highlight"
        assert revised["outcome"] == "accepted" and revised["topic"] == "science"
        assert select_stories(db, _CHANGED, client=client, limit=1) == 0


def test_removed_route_holds_unsent_story_until_destination_returns(tmp_path):
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=_NoRequests()
    )
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        _seed(db, client)

    class Sender:
        def send(self, destination, html):
            assert destination == _FIRST.destinations["science"]
            return 1

    disabled = replace(_FIRST, topics={}, destinations={})
    assert export_due_digest(disabled, data_dir=tmp_path, sender=Sender()).sent == 0
    assert export_due_digest(_FIRST, data_dir=tmp_path, sender=Sender()).sent == 1
