import json
import socket
from contextlib import closing
from datetime import UTC, datetime

import pytest

from gleanerd import app
from gleanerd.decisions import IGNORE_REASON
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


def test_an_ignore_is_rejected_by_selection_not_by_its_observation(db):
    item = _pending(db)
    save_criterion_evaluation(db, item, "rules", CriterionEvaluation("ignore", ("ad",)))
    save_processing_result(
        db, item, Story("story", "Preview", "", 0, 1), contribution="original"
    )
    assert not _events(db)
    save_story_selection(
        db,
        StorySelection("story", "", (), 0.0, IGNORE_REASON),
        number=1,
        profile_key="v1",
    )
    (row,) = _events(db)
    assert (row["outcome"], row["reason"], row["matched"], row["rules_key"]) == (
        "rejected",
        IGNORE_REASON,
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


_NOW_decisions_cli = datetime(2026, 12, 12, tzinfo=UTC)


_BODY = "Private synthetic article body"


@pytest.fixture
def decisions(tmp_path, monkeypatch, capsys):
    def forbid(*args, **kwargs):
        pytest.fail("Reviewing decisions must not start processing or use a network")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(socket, "socket", forbid)
    monkeypatch.setattr(app, "run_cycle", forbid)
    data = tmp_path / ".local"
    data.mkdir()
    config = data / "config.toml"
    config.touch()
    database = data / "gleanerd.sqlite3"

    with closing(open_database(database)) as db:
        save_source(db, Source("synthetic", "rss", "https://example.org/rss"))
        for number in range(1, 3):
            story_id = f"story-{number}"
            text = f"{_BODY} {number}"
            article = Publication(
                "synthetic",
                str(number),
                text,
                _NOW_decisions_cli,
                f"https://example.org/{number}",
            )
            save_publication(db, article)
            (item,) = pending_publications(db, limit=1)
            assert save_processing_result(
                db,
                item,
                Story(story_id, text, "", 0, 1),
                contribution="original",
                record_update=True,
            )
            assert save_story_selection(
                db,
                StorySelection(story_id, None, (), 0, "Outside profile"),
                number=1,
                profile_key="fixture",
            )
        assert save_story_selection(
            db,
            StorySelection("story-1", "science", (), 1, "Matched exception"),
            number=1,
            profile_key="updated",
        )

    def review(*args):
        assert app.main(["--config", str(config), *args]) == 0
        captured = capsys.readouterr()
        assert _BODY not in captured.out
        assert captured.err == ""
        return [json.loads(line) for line in captured.out.splitlines()]

    return review, database


def test_outcome_filter_uses_latest_decision_per_publication(decisions):
    review, _ = decisions
    (row,) = review("--decisions", "10", "--outcome", "rejected")
    assert row["publication_id"] == 2
    assert row["revision"] == 1
    assert row["source_id"] == "synthetic"
    assert row["original_url"] == "https://example.org/2"
    assert row["story_id"] == "story-2"
    assert row["outcome"] == "rejected"
    assert row["reason"] == "Outside profile"


def test_publication_history_retains_prior_selection_after_reopening(decisions):
    review, _ = decisions
    rows = review("--decisions", "10", "--publication-id", "1", "--history")
    assert all(row["publication_id"] == 1 and row["revision"] == 1 for row in rows)
    assert [
        (row["outcome"], row["reason"]) for row in rows if row["outcome"] != "pending"
    ] == [
        ("accepted", "Matched exception"),
        ("rejected", "Outside profile"),
    ]
    assert rows[0]["topic"] == "science"


def test_default_review_limits_results_and_leaves_pending_work_intact(decisions):
    review, database = decisions
    with closing(open_database(database)) as db:
        for number in range(3, 24):
            save_publication(
                db, Publication("synthetic", str(number), _BODY, _NOW_decisions_cli)
            )
    assert len(review("--decisions")) == 20
    pending = review("--decisions", "21", "--outcome", "pending")
    assert {row["publication_id"] for row in pending} == set(range(3, 24))
    with closing(open_database(database)) as db:
        assert len(pending_publications(db, limit=100)) == 21


@pytest.mark.parametrize(
    "args", [("--decisions", "0"), ("--decisions", "-1"), ("--outcome", "rejected")]
)
def test_decision_review_rejects_invalid_arguments(decisions, args, capsys):
    review, _ = decisions
    with pytest.raises(SystemExit) as exc:
        review(*args)
    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert "unrecognized arguments" not in error
    assert "--decisions" in error
