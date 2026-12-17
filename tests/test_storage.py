import sqlite3
import subprocess
import sys
from contextlib import closing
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


def test_criteria_migration_keeps_pending_publications(database_path):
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
        db.execute("DROP TABLE publication_criteria")
        db.execute("PRAGMA user_version = 9")

    with closing(open_database(database_path)) as db:
        (item,) = pending_publications(db, limit=1)
        evaluation = CriterionEvaluation("highlight", ("fixture",))
        save_criterion_evaluation(db, item, "versioned-rules", evaluation)
        assert read_criterion_evaluation(db, item, "versioned-rules") == evaluation
        assert db.execute("PRAGMA user_version").fetchone()[0] == 11
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_suppression_migration_keeps_cached_criteria(database_path):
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
        db.execute("ALTER TABLE publication_criteria DROP COLUMN suppressed")
        db.execute("PRAGMA user_version = 10")

    with closing(open_database(database_path)) as db:
        assert read_criterion_evaluation(db, item, "versioned-rules") == evaluation
        assert (
            db.execute("SELECT suppressed FROM publication_criteria").fetchone()[0] == 0
        )
        assert db.execute("PRAGMA user_version").fetchone()[0] == 11
