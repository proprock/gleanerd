import json
import socket
from contextlib import closing
from datetime import UTC, datetime

import pytest

from gleanerd import app
from gleanerd.publications import Publication
from gleanerd.storage import (
    Source,
    Story,
    StorySelection,
    open_database,
    pending_publications,
    save_processing_result,
    save_publication,
    save_source,
    save_story_selection,
)

_NOW = datetime(2026, 12, 12, tzinfo=UTC)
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
                "synthetic", str(number), text, _NOW, f"https://example.org/{number}"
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
            save_publication(db, Publication("synthetic", str(number), _BODY, _NOW))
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
