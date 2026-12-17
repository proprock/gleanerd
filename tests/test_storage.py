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


def test_criteria_migration_keeps_pending_publications(downgrade_to_v12, database_path):
    from gleanerd.storage import (
        CriterionEvaluation,
        open_database,
        pending_publications,
        read_criterion_evaluation,
        save_criterion_evaluation,
        save_publication,
    )

    with closing(open_database(database_path)) as db:
        save_publication(db, _publication("A synthetic item ready for evaluation."))
        downgrade_to_v12(db)
        db.execute("DROP TABLE publication_criteria")
        db.execute("ALTER TABLE publications DROP COLUMN skip_reason")
        db.execute("PRAGMA user_version = 9")

    with closing(open_database(database_path)) as db:
        (item,) = pending_publications(db, limit=1)
        evaluation = CriterionEvaluation("highlight", ("fixture",))
        save_criterion_evaluation(db, item, "versioned-rules", evaluation)
        assert read_criterion_evaluation(db, item, "versioned-rules") == evaluation
        assert db.execute("PRAGMA user_version").fetchone()[0] == 22
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_suppression_migration_keeps_cached_criteria(downgrade_to_v12, database_path):
    from gleanerd.storage import (
        CriterionEvaluation,
        open_database,
        pending_publications,
        read_criterion_evaluation,
        save_criterion_evaluation,
        save_publication,
    )

    evaluation = CriterionEvaluation("ignore", ("fixture",))
    with closing(open_database(database_path)) as db:
        save_publication(db, _publication("A synthetic item ready for evaluation."))
        (item,) = pending_publications(db, limit=1)
        save_criterion_evaluation(db, item, "versioned-rules", evaluation)
        downgrade_to_v12(db)
        db.execute("ALTER TABLE publication_criteria DROP COLUMN suppressed")
        db.execute("ALTER TABLE publications DROP COLUMN skip_reason")
        db.execute("PRAGMA user_version = 10")

    with closing(open_database(database_path)) as db:
        assert read_criterion_evaluation(db, item, "versioned-rules") == evaluation
        assert (
            db.execute("SELECT suppressed FROM publication_criteria").fetchone()[0] == 0
        )
        assert db.execute("PRAGMA user_version").fetchone()[0] == 22


def test_v16_media_migration_keeps_unknown_and_does_not_requeue(database_path):
    from gleanerd.storage import (
        get_publication,
        open_database,
        pending_publications,
        save_processing_result,
        save_publication,
    )

    with closing(open_database(database_path)) as db:
        save_publication(db, _publication("Old caption."))
        (item,) = pending_publications(db, limit=1)
        assert save_processing_result(db, item, _story(), contribution="original")
        db.execute("ALTER TABLE publications DROP COLUMN has_media")
        db.execute("ALTER TABLE sources DROP COLUMN title")
        db.execute("ALTER TABLE telegram_test_parts DROP COLUMN transport")
        db.execute("ALTER TABLE story_updates DROP COLUMN announcement")
        db.execute("PRAGMA user_version=16")

    with closing(open_database(database_path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 22
        assert get_publication(db, item.id) == item
        assert item.publication.has_media is None
        assert pending_publications(db, limit=1) == []
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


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


def test_v17_upgrade_adds_test_export_journal(database_path):
    from gleanerd.storage import open_database, save_publication

    with closing(open_database(database_path)) as db:
        save_publication(db, _publication("A synthetic pilot article."))
        db.execute("DROP TABLE telegram_test_parts")
        db.execute("ALTER TABLE sources DROP COLUMN title")
        db.execute("ALTER TABLE story_updates DROP COLUMN announcement")
        db.execute("PRAGMA user_version=17")

    with closing(open_database(database_path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 22
        assert db.execute("SELECT COUNT(*) FROM telegram_test_parts").fetchone()[0] == 0
        assert db.execute("SELECT text FROM publications").fetchone()[0] == (
            "A synthetic pilot article."
        )


def test_v18_upgrade_keeps_channel_cursor_when_title_is_refreshed(tmp_path):
    from gleanerd.storage import Source, open_database, save_source

    path = tmp_path / "v18.sqlite3"
    with closing(open_database(path)) as db:
        db.executescript("""
            DROP TABLE telegram_reaction_observations;
            DROP TABLE telegram_reaction_targets;
            DROP TABLE telegram_test_parts;
            CREATE TABLE telegram_test_parts (
                part_number INTEGER PRIMARY KEY,
                destination INTEGER NOT NULL,
                message_ids TEXT
            );
            ALTER TABLE sources DROP COLUMN title;
            INSERT INTO sources (id, kind, native_identity, enabled, cursor)
            VALUES ('news', 'telegram', '1234', 1, '42');
            ALTER TABLE story_updates DROP COLUMN announcement;
            PRAGMA user_version=18;
        """)

    with closing(open_database(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 22
        from gleanerd.storage import telegram_channel_titles

        assert telegram_channel_titles(db) == {}
        save_source(db, Source("news", "telegram", "1234", title="First title"))
        save_source(db, Source("news", "telegram", "1234", title="Новое название"))
        save_source(db, Source("news", "telegram", "1234"))
        save_source(db, Source("news", "telegram", "1234", title=" "))
        save_source(db, Source("feed", "rss", "https://example.org", title="RSS Site"))
        assert telegram_channel_titles(db) == {"news": "Новое название"}
        assert (
            db.execute("SELECT cursor FROM sources WHERE id='news'").fetchone()[0]
            == "42"
        )


def test_v19_upgrade_preserves_test_messages_and_assigns_bot_transport(tmp_path):
    from gleanerd.storage import open_database

    path = tmp_path / "v19.sqlite3"
    with closing(open_database(path)) as db:
        db.executescript("""
            DROP TABLE telegram_reaction_observations;
            DROP TABLE telegram_reaction_targets;
            DROP TABLE telegram_test_parts;
            CREATE TABLE telegram_test_parts (
                part_number INTEGER PRIMARY KEY,
                destination INTEGER NOT NULL,
                message_ids TEXT
            );
            INSERT INTO telegram_test_parts VALUES (1, -1000000001234, '[39,43]');
            ALTER TABLE story_updates DROP COLUMN announcement;
            PRAGMA user_version=19;
        """)

    with closing(open_database(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 22
        from gleanerd.export.test_run import test_run_transport

        assert test_run_transport(db) == "bot"
        assert tuple(db.execute("SELECT * FROM telegram_test_parts").fetchone()) == (
            1,
            -1000000001234,
            "[39,43]",
            "bot",
        )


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
