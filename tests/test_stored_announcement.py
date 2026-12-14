from contextlib import closing
from datetime import UTC, datetime

from gleanerd.publications import Publication
from gleanerd.storage import (
    Source,
    Story,
    latest_story_update,
    open_database,
    pending_publications,
    save_processing_result,
    save_publication,
    save_source,
)


def test_announcement_is_saved_with_original_excerpt(tmp_path):
    with closing(open_database(tmp_path / "db.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://example.org/feed"))
        save_publication(
            db, Publication("news", "1", "Original long text.", datetime.now(UTC))
        )
        (item,) = pending_publications(db, limit=1)
        assert save_processing_result(
            db,
            item,
            Story("s", "Original long text.", "", 0, 1),
            contribution="original",
            record_update=True,
            announcement="A short announcement.",
        )
        update = latest_story_update(db, "s")
        assert update is not None
        assert update.excerpt == "Original long text."
        assert update.announcement == "A short announcement."


def test_migration_preserves_existing_update_without_generating_announcement(tmp_path):
    path = tmp_path / "db.sqlite3"
    with closing(open_database(path)) as db:
        save_source(db, Source("news", "rss", "https://example.org/feed"))
        save_publication(
            db, Publication("news", "1", "Existing text.", datetime.now(UTC))
        )
        (item,) = pending_publications(db, limit=1)
        assert save_processing_result(
            db,
            item,
            Story("s", "Existing text.", "", 0, 1),
            contribution="original",
            record_update=True,
        )
        db.execute("ALTER TABLE story_updates DROP COLUMN announcement")
        db.execute("PRAGMA user_version=21")
    with closing(open_database(path)) as db:
        update = latest_story_update(db, "s")
        assert update is not None
        assert update.excerpt == "Existing text."
        assert update.announcement is None
        assert db.execute("PRAGMA user_version").fetchone()[0] == 22


def test_new_database_omits_obsolete_draft_cache(tmp_path):
    with closing(open_database(tmp_path / "db.sqlite3")) as db:
        assert (
            db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='edition_drafts'"
            ).fetchone()
            is None
        )
