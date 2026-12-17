import sqlite3
import time
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from gleanerd.digest import DigestEntry, SourceLink
from gleanerd.export.delivery import with_attachments
from gleanerd.export.telegram import render_topic_parts


def _entry():
    return DigestEntry(
        "story",
        1,
        "news",
        "A complete article",
        "en",
        "original",
        "one",
        (
            SourceLink(
                1,
                "one",
                "https://example.org/1",
                "original",
                published_at=datetime(2026, 12, 8, 17, 28, tzinfo=UTC),
            ),
            SourceLink(
                2,
                "two",
                "https://example.org/2",
                "repeat",
                published_at=datetime(2026, 12, 8, 16, 46, tzinfo=UTC),
            ),
            SourceLink(3, "unknown", "https://example.org/3", "repeat"),
        ),
    )


def test_normal_and_debug_sort_sources_by_published_time():
    entry = _entry()
    [normal] = render_topic_parts([entry], {"news": -100123})
    assert (
        normal.html.index("example.org/2")
        < normal.html.index("example.org/1")
        < normal.html.index("example.org/3")
    )
    parts = render_topic_parts([entry], {"news": -100123}, debug=True)
    assert parts[0] == normal
    assert (
        parts[1].html.index("example.org/2")
        < parts[1].html.index("example.org/1")
        < parts[1].html.index("example.org/3")
    )
    assert "UTC" not in parts[1].html
    assert parts[1].updates == ()


def test_debug_keeps_normal_caption_code_and_media_once():
    entry = replace(_entry(), description="Substantive text " * 30)
    version = (entry.story_id, entry.number)

    def render(debug):
        return render_topic_parts(
            [entry],
            {"news": -100123},
            album_versions=frozenset({version}),
            caption_media=True,
            code_blocks={version: "print('hello')"},
            debug=debug,
        )

    normal = render(False)
    debug = render(True)
    assert debug[0] == normal[0]
    assert "<pre>" in debug[0].html
    attached = with_attachments({version: (-100777, (5,))}, debug, captions=True)
    assert sum(part.album is not None for part in attached) == 1
    assert attached[0].album == (-100777, (5,))
    assert all(part.album is None for part in attached[1:])


def test_debug_splits_metadata_without_removing_normal_output():
    entry = _entry()
    links = tuple(
        SourceLink(i, f"source-{i}", f"https://example.org/{i}", "repeat")
        for i in range(1, 21)
    )
    entry = replace(entry, source_links=links)
    normal = render_topic_parts([entry], {"news": -100123}, max_units=120)
    debug = render_topic_parts([entry], {"news": -100123}, max_units=120, debug=True)
    assert debug[0] == normal[0]
    assert len(debug) > 2
    assert all(part.text_units <= 120 for part in debug)
    assert all(
        any(f'https://example.org/{i}"' in part.html for part in debug[1:])
        for i in range(1, 21)
    )


def test_debug_uses_current_system_timezone(monkeypatch):
    entry = _entry()
    if not hasattr(time, "tzset"):
        return
    try:
        with monkeypatch.context() as context:
            context.setenv("TZ", "UTC")
            time.tzset()
            utc = render_topic_parts([entry], {"news": -100123}, debug=True)
            context.setenv("TZ", "Europe/Warsaw")
            time.tzset()
            local = render_topic_parts([entry], {"news": -100123}, debug=True)
            assert "08.12.26 16:46" in utc[1].html
            assert "08.12.26 17:46" in local[1].html
    finally:
        time.tzset()


def test_sort_keeps_equal_and_unknown_dates_stable():
    entry = _entry()
    same = datetime(2026, 12, 8, 16, 46, tzinfo=UTC)
    links = (
        replace(entry.source_links[0], published_at=None),
        replace(entry.source_links[1], published_at=same),
        replace(entry.source_links[2], published_at=None),
        SourceLink(
            4,
            "equal",
            "https://example.org/4",
            "repeat",
            published_at=same + timedelta(0),
        ),
    )
    [part] = render_topic_parts([replace(entry, source_links=links)], {"news": -100123})
    assert [part.html.index(f"example.org/{i}") for i in (2, 4, 1, 3)] == sorted(
        part.html.index(f"example.org/{i}") for i in (2, 4, 1, 3)
    )


def test_cached_debug_preview_tracks_system_timezone(tmp_path, monkeypatch):
    from gleanerd.app import preview_telegram
    from gleanerd.config import Config
    from gleanerd.preferences import select_stories
    from gleanerd.publications import Publication
    from gleanerd.storage import (
        Source,
        Story,
        open_database,
        pending_publications,
        save_processing_result,
        save_publication,
        save_source,
    )

    if not hasattr(time, "tzset"):
        return
    config = Config(
        sources={"news": {}},
        topics={"tech": {"terms": ["telescope"]}},
        destinations={"tech": -100123},
        telegram_debug=True,
    )
    now = datetime(2026, 12, 8, 16, 46, tzinfo=UTC)
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://example.org"))
        save_publication(
            db,
            Publication(
                "news",
                "1",
                "Telescope discovery",
                now,
                original_url="https://example.org/1",
                published_at=now,
            ),
        )
        (pending,) = pending_publications(db, limit=1)
        assert save_processing_result(
            db,
            pending,
            Story("story", "Telescope discovery", "", 0, 1),
            contribution="original",
            record_update=True,
        )
        assert select_stories(db, config, client=None, limit=1) == 1
    try:
        with monkeypatch.context() as context:
            context.setenv("TZ", "UTC")
            time.tzset()
            normal = preview_telegram(
                replace(config, telegram_debug=False), data_dir=tmp_path
            )

            def database_snapshot():
                with closing(sqlite3.connect(tmp_path / "gleanerd.sqlite3")) as db:
                    return tuple(db.iterdump())

            snapshot = database_snapshot()
            first = preview_telegram(config, data_dir=tmp_path)
            assert database_snapshot() == snapshot
            context.setenv("TZ", "Europe/Warsaw")
            time.tzset()
            second = preview_telegram(config, data_dir=tmp_path)
            assert database_snapshot() == snapshot
            assert first[0] == second[0] == normal[0]
            assert "08.12.26 16:46" in first[-1].html
            assert "08.12.26 17:46" in second[-1].html
    finally:
        time.tzset()
