import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

_FETCHED = datetime(2026, 12, 10, 8, 30, tzinfo=timezone(timedelta(hours=1)))


def _publication(text):
    from gleanerd.storage import Publication

    return Publication(
        source_id="example",
        native_id="42",
        text=text,
        retrieved_at=_FETCHED,
        original_url="https://news.example.org/articles/42",
    )


def _story(description="A study was published.", update_number=1):
    from gleanerd.storage import Story

    return Story("study", description, "science", 0.9, update_number)


@pytest.fixture
def database_path(tmp_path):
    from gleanerd.storage import Source, open_database, save_source

    path = tmp_path / "gleanerd.sqlite3"
    with closing(open_database(path)) as db:
        save_source(db, Source("example", "rss", "https://news.example.org/feed.xml"))
    return path


def test_identical_replay_preserves_processing_state(database_path):
    from gleanerd.storage import (
        open_database,
        pending_publications,
        save_processing_result,
        save_publication,
    )

    with closing(open_database(database_path)) as db:
        publication = _publication("A study was published.")
        save_publication(db, publication)
        (item,) = pending_publications(db, limit=1)
        assert item.publication.original_url == publication.original_url
        assert item.publication.retrieved_at.tzinfo is UTC
        assert save_processing_result(db, item, _story(), contribution="original")

        save_publication(db, publication)

        assert pending_publications(db, limit=1) == []
        assert db.execute("SELECT COUNT(*) FROM publications").fetchone()[0] == 1


def test_a_re_read_of_the_same_text_fills_hidden_links_without_a_new_revision(
    database_path,
):
    from gleanerd.storage import (
        open_database,
        pending_publications,
        save_processing_result,
        save_publication,
    )

    link = "https://github.com/example/repo"
    with closing(open_database(database_path)) as db:
        save_publication(db, _publication("A study was published."))
        (item,) = pending_publications(db, limit=1)
        assert item.publication.links == ()
        assert save_processing_result(db, item, _story(), contribution="original")

        assert not save_publication(
            db, replace(_publication("A study was published."), links=(link,))
        )

        assert pending_publications(db, limit=1) == []
        row = db.execute("SELECT revision, links FROM publications").fetchone()
        assert row[0] == 1
        assert row[1] == f'["{link}"]'


def test_edit_reopens_item_and_rejects_result_from_older_revision(database_path):
    from gleanerd.storage import (
        open_database,
        pending_publications,
        save_processing_result,
        save_publication,
    )

    with closing(open_database(database_path)) as db:
        save_publication(db, _publication("25 participants"))
        (original,) = pending_publications(db, limit=1)
        assert save_processing_result(db, original, _story(), contribution="original")

        save_publication(db, _publication("52 participants"))
        (edited,) = pending_publications(db, limit=1)

        assert edited.id == original.id
        assert edited.revision > original.revision
        assert edited.publication.text == "52 participants"
        assert not save_processing_result(db, original, _story(), contribution="repeat")
        assert pending_publications(db, limit=1) == [edited]


def test_result_updates_story_and_publication_together(database_path):
    from gleanerd.storage import (
        open_database,
        pending_publications,
        save_processing_result,
        save_publication,
    )

    with closing(open_database(database_path)) as db:
        save_publication(db, _publication("25 participants"))
        (original,) = pending_publications(db, limit=1)
        assert save_processing_result(db, original, _story(), contribution="original")
        save_publication(db, _publication("52 participants"))
        (edited,) = pending_publications(db, limit=1)
        result = _story("The study had 52 participants.", update_number=2)

        assert save_processing_result(db, edited, result, contribution="correction")

    with closing(open_database(database_path)) as db:
        assert pending_publications(db, limit=1) == []
        story = db.execute("SELECT description, update_number FROM stories").fetchone()
        contribution = db.execute("SELECT contribution FROM story_sources").fetchone()
        assert tuple(story) == (result.description, 2)
        assert tuple(contribution) == ("correction",)


def test_interrupted_result_leaves_item_pending_after_reopen(database_path):
    from gleanerd.storage import open_database, pending_publications, save_publication

    with closing(open_database(database_path)) as db:
        save_publication(db, _publication("A study was published."))

    child = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os
import sys
from pathlib import Path
from gleanerd.storage import Story, open_database, pending_publications, save_processing_result

db = open_database(Path(sys.argv[1]))
db.create_function("interrupt_write", 0, lambda: os._exit(47))
db.execute('''
    CREATE TEMP TRIGGER interrupt_story_write BEFORE INSERT ON story_sources
    BEGIN SELECT interrupt_write(); END
''')
(item,) = pending_publications(db, limit=1)
story = Story("study", "A study was published.", "science", 0.9, 1)
save_processing_result(db, item, story, contribution="original")
""",
            str(database_path),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert child.returncode == 47, child.stderr

    with closing(open_database(database_path)) as db:
        (item,) = pending_publications(db, limit=1)
        assert item.publication.text == "A study was published."
        assert db.execute("SELECT COUNT(*) FROM stories").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM story_sources").fetchone()[0] == 0


def test_failed_result_write_rolls_back(database_path):
    from gleanerd.storage import (
        open_database,
        pending_publications,
        save_processing_result,
        save_publication,
    )

    with closing(open_database(database_path)) as db:
        save_publication(db, _publication("A study was published."))
        (item,) = pending_publications(db, limit=1)
        db.execute("""
            CREATE TEMP TRIGGER reject_story_write BEFORE INSERT ON story_sources
            BEGIN SELECT RAISE(ABORT, 'rejected contribution'); END
        """)

        with pytest.raises(sqlite3.IntegrityError, match="rejected contribution"):
            save_processing_result(db, item, _story(), contribution="original")

        assert pending_publications(db, limit=1) == [item]
        assert db.execute("SELECT COUNT(*) FROM stories").fetchone()[0] == 0


def test_source_key_cannot_be_reassigned_to_another_feed(database_path):
    from gleanerd.storage import Source, open_database, save_source

    with closing(open_database(database_path)) as db:
        with pytest.raises(ValueError, match="use a new source key"):
            save_source(
                db, Source("example", "rss", "https://other.example.org/feed.xml")
            )

        identity = db.execute("SELECT native_identity FROM sources").fetchone()[0]
        assert identity == "https://news.example.org/feed.xml"


def test_media_only_edit_is_ordered_without_reprocessing(database_path):
    from gleanerd.storage import (
        get_publication,
        open_database,
        pending_publications,
        save_processing_result,
        save_publication,
    )

    initial = replace(
        _publication("Caption."), source_updated_at=_FETCHED, has_media=True
    )
    edited = replace(
        initial, source_updated_at=_FETCHED + timedelta(minutes=5), has_media=False
    )
    with closing(open_database(database_path)) as db:
        save_publication(db, initial)
        (item,) = pending_publications(db, limit=1)
        assert item.publication.has_media is True
        assert save_processing_result(db, item, _story(), contribution="original")
        assert not save_publication(db, edited)
        assert not save_publication(db, initial)
        current = get_publication(db, item.id)
        assert current and current.revision == item.revision
        assert current.publication.has_media is False
        assert current.publication.source_updated_at == edited.source_updated_at
        assert pending_publications(db, limit=1) == []


def test_archived_media_flag_is_immutable(database_path):
    from gleanerd.storage import (
        get_publication,
        mark_story_update_shown,
        open_database,
        pending_publications,
        save_processing_result,
        save_publication,
    )

    initial = replace(
        _publication("Caption."), source_updated_at=_FETCHED, has_media=True
    )
    with closing(open_database(database_path)) as db:
        save_publication(db, initial)
        (item,) = pending_publications(db, limit=1)
        assert save_processing_result(
            db, item, _story(), contribution="original", record_update=True
        )
        mark_story_update_shown(db, "study", 1, shown_at=_FETCHED)
        assert not save_publication(
            db,
            replace(
                initial,
                source_updated_at=_FETCHED + timedelta(minutes=5),
                has_media=False,
            ),
        )
        assert item.publication.has_media is True
        assert get_publication(db, item.id) == item


@pytest.mark.parametrize(
    (
        "source_kind",
        "native_identity",
        "native_id",
        "has_media",
        "is_album",
        "candidate",
    ),
    [
        ("telegram", "1234", "42", True, False, (-1000000001234, 42)),
        ("telegram", "1234", "42", None, False, (-1000000001234, 42)),
        ("telegram", "1234", "42", False, False, None),
        ("telegram", "1234", "42", True, True, None),
        ("telegram", "12x", "42", True, False, None),
        ("telegram", "1234", "42x", True, False, None),
        ("rss", "1234", "42", True, False, None),
    ],
)
def test_standalone_media_candidate(
    database_path,
    source_kind,
    native_identity,
    native_id,
    has_media,
    is_album,
    candidate,
):
    from gleanerd import storage

    with closing(storage.open_database(database_path)) as db:
        storage.save_source(db, storage.Source("media", source_kind, native_identity))
        storage.save_publication(
            db,
            replace(
                _publication("Caption."),
                source_id="media",
                native_id=native_id,
                has_media=has_media,
            ),
        )
        (item,) = storage.pending_publications(db, limit=1)
        assert storage.save_processing_result(
            db, item, _story(), contribution="original", record_update=True
        )
        if is_album:
            db.execute(
                """
                INSERT INTO telegram_album_members (
                    source_id, group_id, message_id, peer_id, caption, original_url,
                    published_at, updated_at, retrieved_at, blocked_reason
                )
                SELECT source_id, 9, native_id, -1000000001234, text, original_url,
                    retrieved_at, retrieved_at, retrieved_at, 'protected'
                FROM publications WHERE id=?
            """,
                (item.id,),
            )
        assert storage.standalone_media_candidate(db, "study", 1) == candidate
        if (
            source_kind == "telegram"
            and native_identity == "1234"
            and native_id == "42"
        ):
            assert storage.telegram_story_message(db, "study", 1) == (
                -1000000001234,
                42,
            )
        else:
            assert storage.telegram_story_message(db, "study", 1) is None


def test_database_from_another_schema_version_is_rejected(tmp_path):
    import sqlite3

    import pytest

    from gleanerd.storage import open_database

    path = tmp_path / "old.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA user_version = 22")
    with pytest.raises(sqlite3.DatabaseError, match="Move .* aside"):
        open_database(path)


def test_recent_story_lookup_uses_the_retrieval_time_index(database_path):
    from gleanerd.storage import open_database, recent_story_roots

    with closing(open_database(database_path)) as db:
        statements = []
        db.set_trace_callback(statements.append)
        list(recent_story_roots(db, since=_FETCHED))
        db.set_trace_callback(None)
        (query,) = statements
        plan = " ".join(row[3] for row in db.execute("EXPLAIN QUERY PLAN " + query))

    assert "INDEX publications_retrieved" in plan


def test_migration_adds_the_links_column_to_a_schema_45_database(tmp_path):
    import runpy
    from pathlib import Path

    from gleanerd.storage import open_database

    path = tmp_path / "pilot.sqlite3"
    with closing(open_database(path)) as db:
        db.execute("ALTER TABLE publications DROP COLUMN links")
        db.execute("PRAGMA user_version = 45")
    script = Path(__file__).resolve().parents[1] / "scripts/migrate-45-46.py"

    runpy.run_path(str(script))["main"](path)

    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 46
        assert "links" in [r[1] for r in db.execute("PRAGMA table_info(publications)")]
