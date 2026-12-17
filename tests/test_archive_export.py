"""A confirmed delivery leaves the original available only as comparison evidence."""

from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from gleanerd.app import export_digest, export_due_digest
from gleanerd.config import Config
from gleanerd.model import ModelClient, ModelDecision, ModelSettings
from gleanerd.preferences import select_stories
from gleanerd.processing.pipeline import process_batch
from gleanerd.publications import Publication
from gleanerd.storage import (
    Source,
    open_database,
    pending_publications,
    save_publication,
    save_source,
    story_selections,
)

_NOW = datetime(2026, 12, 12, tzinfo=UTC)
_CONFIG = Config(
    sources={"news": {"processing": "local"}, "featured": {"processing": "local"}},
    topics={"science": {"terms": ["telescope"]}},
    telegram_mode="stream",
    destinations={"science": -1001234567890},
    criteria_mode="apply",
    criteria={"spotlight": "Discovery."},
    source_criteria={"featured": {"spotlight": "highlight"}},
    direct_excerpts=True,
)
_ORIGINAL = Publication(
    "news", "1", "Telescope XR-457 found 12 stars.", _NOW, "https://example.org/1"
)


class _Model(ModelClient):
    def _complete(self, stage, instructions, data):
        raise AssertionError(f"Unexpected inference during {stage}")

    def match_criteria(self, source, criteria):
        return ("spotlight",), False

    def compare(self, incoming, candidates, **kwargs):
        ((story_id, original),) = candidates.items()
        assert original.text == _ORIGINAL.text
        assert kwargs["shown"][story_id][0].text == _ORIGINAL.text
        return ModelDecision("correction", story_id, (incoming.id, original.id))


class _Sender:
    def __init__(self):
        self.sent = []

    def send(self, destination, html):
        self.sent.append((destination, html))
        return len(self.sent)


@pytest.fixture
def archived(tmp_path, monkeypatch):
    client = _Model(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
    monkeypatch.setattr("gleanerd.app.configured_model", lambda config: client)
    path = tmp_path / "gleanerd.sqlite3"
    sender = _Sender()
    with closing(open_database(path)) as db:
        for source in _CONFIG.sources:
            save_source(db, Source(source, "rss", f"https://example.org/{source}"))
        assert save_publication(db, _ORIGINAL)
        assert process_batch(db, _CONFIG, client, now=_NOW, limit=1).processed == 1
        assert select_stories(db, _CONFIG, client=client, limit=1) == 1
    assert (
        export_due_digest(
            _CONFIG, data_dir=tmp_path, clock=lambda: _NOW, sender=sender
        ).sent
        == 1
    )
    assert _ORIGINAL.text in sender.sent[0][1]
    return path, client, sender


def test_native_post_edit_after_delivery_cannot_reopen_the_archive(archived):
    path, client, sender = archived
    with closing(open_database(path)) as db:
        edited = replace(
            _ORIGINAL,
            text="Telescope XR-457 found 10 stars.",
            source_updated_at=_NOW + timedelta(days=1),
        )
        assert not save_publication(db, edited)
        assert not pending_publications(db, limit=1)
        assert tuple(
            db.execute("SELECT text, revision FROM publications").fetchone()
        ) == (_ORIGINAL.text, 1)
        assert process_batch(db, _CONFIG, client, now=_NOW, limit=1).processed == 0
    assert (
        export_digest(
            _CONFIG, data_dir=path.parent, clock=lambda: _NOW, sender=sender
        ).sent
        == 0
    )
    assert len(sender.sent) == 1


def test_new_destination_and_manual_export_do_not_redeliver(archived):
    path, client, sender = archived
    changed = replace(
        _CONFIG,
        destinations={"science": -1001234567891},
        interests={"exclude": ["stars"]},
    )
    for export in (export_digest, export_due_digest):
        with closing(open_database(path)) as db:
            assert select_stories(db, changed, client=client, limit=10) == 0
        assert (
            export(
                changed, data_dir=path.parent, clock=lambda: _NOW, sender=sender
            ).sent
            == 0
        )
    assert len(sender.sent) == 1


def test_late_highlight_cannot_invalidate_sent_selection(archived):
    path, client, sender = archived
    with closing(open_database(path)) as db:
        before = story_selections(db)
        copy = replace(
            _ORIGINAL, source_id="featured", original_url="https://example.org/copy"
        )
        assert save_publication(db, copy)
        assert process_batch(db, _CONFIG, client, now=_NOW, limit=1).processed == 1
        assert select_stories(db, _CONFIG, client=client, limit=1) == 0
        assert story_selections(db) == before
    assert (
        export_due_digest(
            _CONFIG, data_dir=path.parent, clock=lambda: _NOW, sender=sender
        ).sent
        == 0
    )
    assert len(sender.sent) == 1


def test_new_correction_can_cite_archived_original_without_resending_it(archived):
    path, client, sender = archived
    correction = Publication(
        "news",
        "2",
        "Correction. Telescope XR-457 found 10 stars.",
        _NOW,
        "https://example.org/2",
    )
    with closing(open_database(path)) as db:
        assert save_publication(db, correction)
        assert process_batch(db, _CONFIG, client, now=_NOW, limit=1).processed == 1
        assert select_stories(db, _CONFIG, client=client, limit=1) == 1
    assert (
        export_due_digest(
            _CONFIG, data_dir=path.parent, clock=lambda: _NOW, sender=sender
        ).sent
        == 1
    )
    assert (
        export_digest(
            _CONFIG, data_dir=path.parent, clock=lambda: _NOW, sender=sender
        ).sent
        == 0
    )
    assert len(sender.sent) == 2
    _, html = sender.sent[1]
    assert correction.text in html and _ORIGINAL.text not in html
    assert correction.original_url in html and _ORIGINAL.original_url in html


def test_correction_does_not_run_new_criteria_on_sent_sources(archived):
    path, client, _ = archived
    changed = replace(_CONFIG, source_criteria={"news": {"spotlight": "highlight"}})
    with closing(open_database(path)) as db:
        correction = replace(
            _ORIGINAL,
            native_id="2",
            text="Correction. Telescope XR-457 found 10 stars.",
        )
        save_publication(db, correction)
        assert process_batch(db, changed, client, now=_NOW, limit=1).processed == 1
        assert select_stories(db, changed, client=client, limit=1) == 1
        assert [
            row[0]
            for row in db.execute("SELECT publication_id FROM publication_criteria")
        ] == [2]


@pytest.mark.parametrize(
    ("accept_original", "accept_correction"),
    [(False, True), (True, False), (True, True)],
    ids=("correction-only", "original-only", "both-eligible"),
)
def test_unsent_versions_preserve_their_own_selection(
    tmp_path, monkeypatch, accept_original, accept_correction
):
    class UnsentModel(_Model):
        def compare(self, incoming, candidates, **kwargs):
            ((story_id, original),) = candidates.items()
            assert original.text == _ORIGINAL.text
            assert not kwargs["shown"][story_id]
            return ModelDecision("correction", story_id, (incoming.id, original.id))

    client = UnsentModel(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
    monkeypatch.setattr("gleanerd.app.configured_model", lambda config: client)
    path = tmp_path / "gleanerd.sqlite3"
    sender = _Sender()
    correction = replace(
        _ORIGINAL,
        native_id="2",
        text="Correction. Telescope XR-457 found 10 stars.",
        original_url="https://example.org/2",
    )
    excluded = replace(_CONFIG, interests={"exclude": ["telescope"]})
    before = _CONFIG if accept_original else excluded
    after = _CONFIG if accept_correction else excluded
    for post, config in ((_ORIGINAL, before), (correction, after)):
        with closing(open_database(path)) as db:
            save_source(db, Source("news", "rss", "https://example.org/news"))
            assert save_publication(db, post)
            assert process_batch(db, config, client, now=_NOW, limit=1).processed == 1
            assert select_stories(db, config, client=client, limit=1) == 1

    export_due_digest(after, data_dir=tmp_path, clock=lambda: _NOW, sender=sender)
    assert (
        export_digest(before, data_dir=tmp_path, clock=lambda: _NOW, sender=sender).sent
        == 0
    )
    html = "\n".join(part for _, part in sender.sent)
    assert html.count(_ORIGINAL.text) == int(accept_original)
    assert html.count(correction.text) == int(accept_correction)
    assert _ORIGINAL.original_url in html
    if accept_correction:
        assert correction.original_url in html
