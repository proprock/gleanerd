"""The reaction review script counts each story once and keeps tests apart."""

import json
import runpy
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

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

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts/evaluate-reactions.py"
_NOW = datetime(2026, 12, 16, 12, tzinfo=UTC)


def _story(db, name, topic, reason):
    url = f"https://news.example.org/{name}"
    save_publication(db, Publication("news", name, f"Text {name}", _NOW, url))
    item = next(
        p for p in pending_publications(db, limit=10) if p.publication.native_id == name
    )
    save_processing_result(
        db,
        item,
        Story(name, f"Text {name}", "", 0, 1),
        contribution="original",
        record_update=True,
    )
    save_story_selection(
        db, StorySelection(name, topic, (), 1.0, reason), number=1, profile_key="k"
    )


def _post(db, message, reaction, *, story=None, publication=None, test=False):
    db.execute(
        """INSERT INTO telegram_reaction_targets
        (destination, message_id, story_id, number, publication_id, revision, is_test)
        VALUES ('-100', ?, ?, ?, ?, ?, ?)""",
        (
            message,
            story,
            1 if story else None,
            publication,
            1 if publication else None,
            int(test),
        ),
    )
    db.execute(
        """INSERT INTO telegram_reaction_observations
        (destination, message_id, observed_at, reaction) VALUES ('-100', ?, 'now', ?)""",
        (message, reaction),
    )


def test_reactions_count_each_story_once_by_the_latest_and_keep_tests_apart(tmp_path):
    report = runpy.run_path(str(_SCRIPT))
    path = tmp_path / "pilot.sqlite3"
    with closing(open_database(path)) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed"))
        _story(db, "a", "news.ai", "Closest topic 'news.ai' by 0.10.")
        _story(db, "b", "news.games", "The model chose games.")
        _post(db, 1, "👎", story="a")
        _post(db, 2, "👍", story="a")
        _post(db, 3, "👎", story="b")
        _post(db, 4, "👍", story="b", test=True)
        db.commit()

    with closing(sqlite3.connect(path)) as db:
        items = report["collect"](db)

    by_topic = report["slices"](items, "topic")
    assert by_topic == {"news.ai": {"👍": 1}, "news.games": {"👎": 1}}
    assert report["slices"](items, "rule") == {
        "embedding": {"👍": 1},
        "chat_model": {"👎": 1},
    }
    assert [item.reaction for item in items if item.test] == ["👍"]

    labels = {
        "https://news.example.org/a": "news.ai",
        "https://news.example.org/b": "news.ai",
    }
    urls = {item.key: item.url for item in items}
    labels = {urls["story:a"]: "news.games", urls["story:b"]: "news.ai"}
    found = report["disagreements"](items, labels)
    assert sorted((item.key, expected) for item, expected in found) == [
        ("story:a", "news.games")
    ]


def test_routine_report_counts_marks_the_criterion_matched(tmp_path):
    report = runpy.run_path(str(_SCRIPT))
    path = tmp_path / "pilot.sqlite3"
    with closing(open_database(path)) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed"))
        for name in ("a", "b", "c"):
            _story(db, name, "news.front", "Closest topic 'news.front' by 0.10.")
        publications = {
            row[0]: row[1]
            for row in db.execute("SELECT native_id, id FROM publications")
        }
        for name, matched in (("a", ["routine_front"]), ("b", [])):
            db.execute(
                "INSERT INTO publication_criteria VALUES (?, 1, 'k', 'normal', ?)",
                (publications[name], json.dumps(matched)),
            )
        _post(db, 1, "🥱", story="a")
        _post(db, 2, "🥱", story="b")
        _post(db, 3, "🥱", story="c")
        db.commit()

    with closing(sqlite3.connect(path)) as db:
        items = report["collect"](db)
        counts = report["routine_report"](db, items)

    assert counts == {
        "marked": 3,
        "evaluated": 2,
        "matched": 1,
        "false_rejections": 0,
    }
