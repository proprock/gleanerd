from contextlib import closing
from datetime import UTC, datetime

import pytest

from gleanerd.publications import Publication
from gleanerd.storage import (
    CriterionEvaluation,
    Source,
    Story,
    StorySelection,
    finish_blank,
    open_database,
    pending_publications,
    save_criterion_evaluation,
    save_processing_result,
    save_publication,
    save_source,
    save_story_selection,
    suppress_ignored_publications,
)

_NOW = datetime(2026, 12, 12, 8, tzinfo=UTC)


@pytest.fixture
def db(tmp_path):
    with closing(open_database(tmp_path / "pilot.db")) as db:
        save_source(db, Source("inbox", "telegram", "1234"))
        yield db


def _pending(db, number=1, text="Private news body"):
    save_publication(
        db,
        Publication("inbox", str(number), text, _NOW, f"https://t.me/c/1234/{number}"),
    )
    (item,) = pending_publications(db, limit=1)
    return item


def _events(db):
    return [dict(row) for row in db.execute("SELECT * FROM decision_log ORDER BY id")]


def test_applied_ignore_is_durable_and_an_observation_is_not_rejection(db):
    item = _pending(db)
    save_criterion_evaluation(db, item, "rules", CriterionEvaluation("ignore", ("ad",)))
    assert not _events(db)
    assert suppress_ignored_publications(db, [item])
    assert not suppress_ignored_publications(db, [item])
    (row,) = _events(db)
    assert (row["outcome"], row["reason"], row["matched"], row["rules_key"]) == (
        "rejected",
        "criteria_ignore",
        '["ad"]',
        "rules",
    )
    assert row["recorded_at"] and row["origin"] == "live"
    assert (
        db.execute("select outcome from current_decisions").fetchone()[0] == "rejected"
    )
    assert "Private news body" not in repr(row)


def test_old_decisions_keep_revision_and_reason_across_edits(db):
    item = _pending(db)
    story = Story("story", "Preview", "", 0, 1)
    assert save_processing_result(
        db, item, story, contribution="original", record_update=True
    )
    assert not _events(db)
    select = StorySelection("story", "tech", (), 1.0, "Matched tech")
    assert save_story_selection(db, select, number=1, profile_key="v1")
    assert not save_story_selection(db, select, number=2, profile_key="stale")
    edited = _pending(db, text="New text")
    assert not finish_blank(db, item)
    assert (
        db.execute("SELECT outcome FROM current_decisions").fetchone()[0] == "pending"
    )
    assert save_processing_result(
        db,
        edited,
        Story("story", "New text", "", 0, 2),
        contribution="correction",
        record_update=True,
    )
    assert save_story_selection(
        db,
        StorySelection("story", None, (), 0, "Excluded by rule"),
        number=2,
        profile_key="v2",
    )
    first, last = _events(db)
    assert (
        first["revision"],
        first["story_version"],
        first["outcome"],
        first["profile_key"],
    ) == (1, 1, "accepted", "v1")
    assert (
        last["revision"],
        last["story_version"],
        last["outcome"],
        last["reason"],
    ) == (2, 2, "rejected", "Excluded by rule")
    assert first["text_hash"] != last["text_hash"]


def test_repeats_and_blanks_do_not_become_selected_articles(db):
    story = Story("story", "Preview", "", 0, 1)
    save_processing_result(
        db, _pending(db), story, contribution="original", record_update=True
    )
    save_processing_result(db, _pending(db, 2), story, contribution="repeat")
    assert finish_blank(db, _pending(db, 3, ""))
    save_story_selection(
        db,
        StorySelection("story", "science", (), 2, "Highlight"),
        number=1,
        profile_key="v",
    )
    assert [(r["publication_id"], r["outcome"]) for r in _events(db)] == [
        (2, "duplicate"),
        (3, "skipped"),
        (1, "accepted"),
    ]


def test_failed_audit_insert_rolls_back_selection(db):
    import sqlite3

    save_processing_result(
        db,
        _pending(db),
        Story("story", "Preview", "", 0, 1),
        contribution="original",
        record_update=True,
    )
    db.execute(
        "CREATE TRIGGER stop_log BEFORE INSERT ON decision_log BEGIN SELECT RAISE(ABORT,'disk error'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="disk error"):
        save_story_selection(
            db,
            StorySelection("story", "science", (), 1, "Local rule"),
            number=1,
            profile_key="v",
        )
    assert db.execute("SELECT topic FROM stories").fetchone()[0] == ""
    assert not db.execute("SELECT * FROM story_selections").fetchall()


def test_upgrade_seeds_only_known_outcomes_and_existing_writer_keeps_logging(
    tmp_path, downgrade_to_v12
):
    path = tmp_path / "older.db"
    with closing(open_database(path)) as writer:
        save_source(writer, Source("inbox", "telegram", "1234"))
        save_processing_result(
            writer,
            _pending(writer),
            Story("story", "Preview", "", 0, 1),
            contribution="original",
            record_update=True,
        )
        save_story_selection(
            writer,
            StorySelection("story", "tech", (), 1, "Local rule"),
            number=1,
            profile_key="v1",
        )
        item = _pending(writer, 2, "")
        downgrade_to_v12(writer)
        with closing(open_database(path)) as reader:
            (snapshot,) = _events(reader)
            assert snapshot["origin"] == "snapshot"
            assert snapshot["outcome"] == "accepted"
            assert finish_blank(writer, item)
        with closing(open_database(path)) as reopened:
            assert [r["origin"] for r in _events(reopened)] == ["snapshot", "live"]
            assert not reopened.execute("PRAGMA foreign_key_check").fetchall()


def test_separate_correction_preserves_previous_rejection_in_review(db):
    for n, topic in [(1, None), (2, "tech")]:
        assert save_processing_result(
            db,
            _pending(db, n, f"Report {n}"),
            Story("story", f"Report {n}", "", 0, n),
            contribution="original" if n == 1 else "correction",
            record_update=True,
        )
        assert save_story_selection(
            db,
            StorySelection("story", topic, (), float(n - 1), f"Reason {n}"),
            number=n,
            profile_key=f"v{n}",
        )
    assert [
        tuple(row)
        for row in db.execute(
            "SELECT story_version, outcome, topic, profile_key, reason FROM current_decisions ORDER BY publication_id"
        )
    ] == [
        (1, "rejected", None, "v1", "Reason 1"),
        (2, "accepted", "tech", "v2", "Reason 2"),
    ]
    assert len(_events(db)) == 2


def test_versions_first_selected_together_keep_their_route_after_upgrade(tmp_path):
    from gleanerd.storage import selected_story_updates

    path = tmp_path / "pilot.db"
    with closing(open_database(path)) as db:
        save_source(db, Source("inbox", "telegram", "1234"))
        for n in (1, 2):
            assert save_processing_result(
                db,
                _pending(db, n, f"Report {n}"),
                Story("story", f"Report {n}", "", 0, n),
                contribution="original" if n == 1 else "update",
                record_update=True,
            )
        assert save_story_selection(
            db,
            StorySelection("story", "tech", (), 1, "Tech"),
            number=2,
            profile_key="v1",
        )
        events = _events(db)
        db.execute("ALTER TABLE publications DROP COLUMN has_media")
        db.execute("ALTER TABLE sources DROP COLUMN title")
        db.execute("ALTER TABLE telegram_test_parts DROP COLUMN transport")
        db.execute("ALTER TABLE story_updates DROP COLUMN announcement")
        db.execute("PRAGMA user_version=15")
    with closing(open_database(path)) as db:
        assert _events(db) == events
        assert save_processing_result(
            db,
            _pending(db, 3, "New topic"),
            Story("story", "New topic", "", 0, 3),
            contribution="correction",
            record_update=True,
        )
        assert save_story_selection(
            db,
            StorySelection("story", "space", (), 1, "Space"),
            number=3,
            profile_key="v2",
        )
        assert [
            (topic, u.number)
            for topic, u in selected_story_updates(db, limit=5, topics=("tech",))
        ] == [("tech", 1), ("tech", 2)]
        assert [
            (topic, u.number)
            for topic, u in selected_story_updates(db, limit=5, topics=("space",))
        ] == [("space", 3)]
        assert len(_events(db)) == 3
