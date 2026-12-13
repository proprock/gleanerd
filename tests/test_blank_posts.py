from contextlib import closing
from datetime import UTC, datetime

import pytest

from gleanerd.config import Config
from gleanerd.digest import build_digest_entries
from gleanerd.model import ModelClient, ModelSettings
from gleanerd.preferences import select_stories
from gleanerd.processing.pipeline import process_batch
from gleanerd.publications import Publication
from gleanerd.storage import (
    Source,
    Story,
    eligible_story_updates,
    mark_story_update_shown,
    open_database,
    pending_publications,
    read_history_cursor,
    save_processing_result,
    save_publication,
    save_source,
    store_history_page,
)

_NOW = datetime(2026, 12, 10, tzinfo=UTC)
_CONFIG = Config(
    sources={"news": {"processing": "local"}, "other": {"processing": "local"}},
    topics={"science": {"terms": ["telescope"]}},
    destinations={"science": -1001234567890},
    criteria_mode="apply",
    criteria={"ad": "A commercial promotion."},
    source_criteria={"other": {"ad": "ignore"}},
)


class _NoInference:
    def open(self, request, *, timeout):
        pytest.fail("A blank publication reached inference")


_CLIENT = ModelClient(
    ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=_NoInference()
)


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "test.sqlite3"
    with closing(open_database(path)) as db:
        save_source(db, Source("news", "telegram", "1234"))
        save_source(db, Source("other", "telegram", "2345"))
    return path


def _process(db):
    return process_batch(db, _CONFIG, _CLIENT, now=_NOW, limit=20)


def test_blanks_survive_restart_and_caption_reopens_once(database):
    empty = Publication("news", "1", " \n\t", _NOW)
    with closing(open_database(database)) as db:
        store_history_page(
            db,
            "news",
            previous=None,
            covered_through=2,
            publications=[empty, Publication("other", "2", "", _NOW)],
        )
        assert _process(db).processed == 2
        assert read_history_cursor(db, "news") == 2
        assert not eligible_story_updates(db)
    with closing(open_database(database)) as db:
        assert not save_publication(db, empty)
        assert _process(db).processed == 0
        assert (
            db.execute(
                "SELECT COUNT(*) FROM publications WHERE skip_reason='no_text'"
            ).fetchone()[0]
            == 2
        )
        save_publication(db, Publication("news", "1", "Telescope found", _NOW))
        assert _process(db).processed == 1
        assert _process(db).processed == 0
        assert len(eligible_story_updates(db)) == 1
        assert (
            db.execute(
                "SELECT skip_reason FROM publications WHERE source_id='news'"
            ).fetchone()[0]
            is None
        )


@pytest.mark.parametrize("reverse", [False, True])
def test_forward_without_caption_keeps_attribution_without_a_story(database, reverse):
    original = Publication("news", "1", "Telescope found", _NOW, "https://t.me/news/1")
    forward = Publication(
        "other",
        "2",
        "",
        _NOW,
        "https://t.me/other/2",
        forward_reference="https://t.me/c/1234/1",
    )
    with closing(open_database(database)) as db:
        for post in [forward, original] if reverse else [original, forward]:
            save_publication(db, post)
            _process(db)
        assert select_stories(db, _CONFIG, client=None, limit=5) == 1
        (entry,) = build_digest_entries(db, _CONFIG, client=None)
        assert [link.url for link in entry.source_links] == [
            original.original_url,
            forward.original_url,
        ]
        assert entry.source_links[1].contribution == "forward"


def test_removed_caption_keeps_shown_version(database):
    with closing(open_database(database)) as db:
        save_publication(db, Publication("news", "1", "Telescope found", _NOW))
        _process(db)
        (update,) = eligible_story_updates(db)
        mark_story_update_shown(db, update.story_id, 1, shown_at=_NOW)
        assert not save_publication(db, Publication("news", "1", "", _NOW))
        assert _process(db).processed == 0
        assert not eligible_story_updates(db)
        assert (
            db.execute(
                "SELECT COUNT(*) FROM story_updates WHERE shown_at IS NOT NULL"
            ).fetchone()[0]
            == 1
        )
        assert tuple(
            db.execute("SELECT text, revision FROM publications").fetchone()
        ) == ("Telescope found", 1)


def test_legacy_empty_story_does_not_consume_a_selection_slot(database):
    with closing(open_database(database)) as db:
        save_publication(db, Publication("other", "1", "", _NOW))
        (item,) = pending_publications(db, limit=1)
        save_processing_result(
            db,
            item,
            Story("old", "", "", 0, 1),
            contribution="original",
            record_update=True,
        )
        save_publication(db, Publication("news", "2", "Telescope found", _NOW))
        _process(db)
        assert select_stories(db, _CONFIG, client=_CLIENT, limit=1) == 1
        assert select_stories(db, _CONFIG, client=_CLIENT, limit=1) == 0


def test_schema_11_migration_preserves_blank_history_and_pending_work(
    downgrade_to_v12, database
):
    with closing(open_database(database)) as db:
        save_publication(db, Publication("news", "1", "", _NOW))
        (item,) = pending_publications(db, limit=1)
        save_processing_result(
            db,
            item,
            Story("old", "", "", 0, 1),
            contribution="original",
            record_update=True,
        )
        save_publication(db, Publication("news", "2", "https://example.org", _NOW))
        downgrade_to_v12(db)
        db.execute("ALTER TABLE publications DROP COLUMN skip_reason")
        db.execute("PRAGMA user_version=11")
    with closing(open_database(database)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 21
        assert (
            db.execute(
                "SELECT skip_reason FROM publications WHERE native_id='1'"
            ).fetchone()[0]
            == "no_text"
        )
        assert _process(db).processed == 1
        assert db.execute("SELECT COUNT(*) FROM stories").fetchone()[0] == 2
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_caption_added_to_a_legacy_blank_has_no_empty_comparison_target(database):
    with closing(open_database(database)) as db:
        save_publication(db, Publication("news", "1", "", _NOW))
        (item,) = pending_publications(db, limit=1)
        save_processing_result(
            db,
            item,
            Story("old", "", "", 0, 1),
            contribution="original",
            record_update=True,
        )
        save_publication(db, Publication("news", "1", "Telescope found", _NOW))
        assert _process(db).processed == 1
        assert select_stories(db, _CONFIG, client=None, limit=1) == 1
        (entry,) = build_digest_entries(db, _CONFIG, client=None)
        assert entry.description == "Telescope found"
