import sqlite3
import time
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

from gleanerd.config import Config, ConfigError, load_config
from gleanerd.digest import DigestEntry, SourceLink
from gleanerd.export.delivery import with_attachments
from gleanerd.export.telegram import render_topic_parts


def _entry(story, topic, text, *, language=None, url="https://news.example.org/item"):
    return DigestEntry(
        story,
        1,
        topic,
        text,
        language,
        "original",
        "example",
        (SourceLink(1, "example", url, "original"),),
    )


def test_routes_only_to_primary_topic_and_preserves_languages(tmp_path):
    from contextlib import closing
    from datetime import UTC, datetime

    from gleanerd.digest import build_digest_entries
    from gleanerd.export.telegram import render_topic_parts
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

    config = Config(
        destinations={"technology": -1001234567890, "science": -1001234567891},
        topics={
            "technology": {"keywords": ["операционной системы", "software"]},
            "science": {"keywords": ["телескопа", "telescope"]},
        },
    )
    contents = [
        ("ru", "Обновление операционной системы."),
        ("en", "New software release."),
        ("en", "The telescope collected more data."),
    ]
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("example", "rss", "https://news.example.org/feed"))
        for index, (language, text) in enumerate(contents, 1):
            native_id = str(index)
            save_publication(
                db,
                Publication(
                    "example",
                    native_id,
                    text,
                    datetime(2026, 12, 10, tzinfo=UTC),
                    original_url=f"https://news.example.org/{index}",
                    language=language,
                ),
            )
            (item,) = pending_publications(db, limit=1)
            assert save_processing_result(
                db,
                item,
                Story(native_id, text, "", 0, 1),
                contribution="original",
                record_update=True,
            )
        assert select_stories(db, config, client=None, limit=10) == 3
        entries = build_digest_entries(db, config, client=None)

    class FakeSender:
        def __init__(self):
            self.messages = []

        def send(self, destination, html):
            self.messages.append((destination, html))
            return len(self.messages)

    sender = FakeSender()
    for part in render_topic_parts(entries, config.destinations):
        sender.send(part.destination, part.html)

    assert [destination for destination, _ in sender.messages] == [
        -1001234567890,
        -1001234567891,
    ]
    assert contents[0][1] in sender.messages[0][1]
    assert "New software release." in sender.messages[0][1]
    assert "Обновление" not in sender.messages[1][1]


def test_escapes_text_and_href_without_changing_original_url():
    from gleanerd.export.telegram import render_topic_parts

    entry = _entry(
        "story",
        "science",
        "<b>A & B</b>",
        url="https://news.example.org/item?x=1&name=two",
    )
    (part,) = render_topic_parts([entry], {"science": -1001234567890})

    assert "&lt;b&gt;A &amp; B&lt;/b&gt;" in part.html
    assert 'href="https://news.example.org/item?x=1&amp;name=two"' in part.html


def test_topics_sharing_a_channel_add_their_hashtag_to_the_source_line():
    from gleanerd.export.telegram import shared_topic_tags

    config = Config(
        destinations={"news.ai": -100, "news.robots": -100, "news.space": -200},
        topics={"news.ai": {"title": "AI models"}, "news.robots": {}},
    )
    link = SourceLink(1, "blog", "https://blog.example/1", "original", "Блог", tag="Блог")
    entries = [
        replace(_entry(topic, topic, "News."), source_links=(link,))
        for topic in config.destinations
    ]

    tags = shared_topic_tags(config)
    parts = render_topic_parts(entries, config.destinations, topic_tags=tags)

    source = '<a href="https://blog.example/">Блог</a>\u2003#Блог'
    assert [part.html.split("\n")[0] for part in parts] == [
        f"{source}\u2003#AIModels",
        f"{source}\u2003#Robots",
        source,
    ]


def test_splits_at_entry_boundaries_and_shortens_single_oversized_entry():
    from gleanerd.export.telegram import render_topic_parts

    entries = [
        _entry("first", "science", "A short observation."),
        _entry("second", "science", "🔭" * 100, url="https://news.example.org/long"),
        _entry("third", "science", "Последняя запись."),
    ]

    parts = render_topic_parts(entries, {"science": -1001234567890}, max_units=45)

    assert [part.updates for part in parts] == [
        (("first", 1),),
        (("second", 1),),
        (("third", 1),),
    ]
    assert "…" in parts[1].html
    assert 'href="https://news.example.org/long"' in parts[1].html
    assert parts[1].text_units <= 45


def test_splits_when_escaped_link_markup_exceeds_telegram_byte_limit():
    from gleanerd.export.telegram import render_topic_parts

    entries = [
        _entry(
            str(index),
            "science",
            "Telescope",
            url=f"https://news.example.org/{index}?q=" + "a" * 1700,
        )
        for index in range(30)
    ]

    parts = render_topic_parts(entries, {"science": -1001234567890})

    assert len(parts) == 2
    assert sum(len(part.updates) for part in parts) == len(entries)
    assert all(len(part.html.encode()) <= 32768 for part in parts)


def _entry_debug_telegram(story_id: str = "story1") -> DigestEntry:
    return DigestEntry(
        story_id,
        2,
        "news",
        "New <story>",
        "en",
        "original",
        "wire",
        (
            SourceLink(1, "wire", "https://example.org/1?x=3&y=4", "original"),
            SourceLink(2, "wire-2", "https://example.org/2", "repeat"),
        ),
    )


def test_telegram_debug_defaults_to_off(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text("")

    assert load_config(config).telegram_debug is False


def test_telegram_debug_accepts_explicit_true(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text("[export.telegram]\ndebug = true\n")

    assert load_config(config).telegram_debug is True


def test_telegram_debug_rejects_non_boolean(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text('[export.telegram]\ndebug = "true"\n')

    with pytest.raises(ConfigError, match=r"export\.telegram\.debug must be a boolean"):
        load_config(config)


def test_debug_adds_numbered_links_and_trailing_id_per_version():
    entries = [_entry_debug_telegram("story1"), _entry_debug_telegram("story2")]
    normal = render_topic_parts(entries, {"news": -100123})
    parts = render_topic_parts(
        entries,
        {"news": -100123},
        debug=True,
    )

    assert parts[:1] == normal
    assert parts[1].html == (
        '<a href="https://example.org/1?x=3&amp;y=4">1. wire</a> · ?\n'
        '<a href="https://example.org/2">2. wire-2</a> · ?\n\n'
        "ID: story1 / v2"
    )
    assert parts[2].html.endswith("ID: story2 / v2")
    assert len(parts) == 3


def test_debug_uses_compact_links_when_needed_without_losing_links():
    entry = _entry_debug_telegram("s")
    first, second = entry.source_links
    entry = replace(
        entry, source_links=(first, replace(second, source_id="wire-2 agency"))
    )
    _, part = render_topic_parts([entry], {"news": -100123}, max_units=30, debug=True)
    assert ">1. wire</a>" in part.html
    assert ">2</a>" in part.html
    assert part.html.endswith("ID: s / v2")
    assert part.text_units <= 30


def test_debug_shows_each_sources_actual_publication_time():
    entry = _entry_debug_telegram()
    first = replace(
        entry.source_links[0],
        published_at=datetime(
            2026, 12, 8, 18, 28, 19, tzinfo=timezone(timedelta(hours=1))
        ),
    )
    second = replace(
        entry.source_links[1], published_at=datetime(2026, 12, 8, 17, 9, 33, tzinfo=UTC)
    )
    _, part = render_topic_parts(
        [replace(entry, source_links=(first, second))], {"news": -100123}, debug=True
    )
    assert first.published_at is not None and second.published_at is not None
    assert (
        f"1. wire-2</a> · {second.published_at.astimezone():%d.%m.%y %H:%M}"
        in part.html
    )
    assert (
        f"2. wire</a> · {first.published_at.astimezone():%d.%m.%y %H:%M}" in part.html
    )
    assert "UTC" not in part.html


def test_ordinary_export_does_not_add_review_timestamps():
    entry = _entry_debug_telegram()
    link = replace(
        entry.source_links[0], published_at=datetime(2026, 12, 8, tzinfo=UTC)
    )
    [part] = render_topic_parts(
        [replace(entry, source_links=(link,))], {"news": -100123}
    )
    assert "2026-12-08" not in part.html


def test_debug_keeps_normal_article_even_when_metadata_must_be_split():
    normal = render_topic_parts(
        [_entry_debug_telegram()], {"news": -100123}, max_units=16
    )
    parts = render_topic_parts(
        [_entry_debug_telegram()], {"news": -100123}, max_units=16, debug=True
    )
    assert parts[0] == normal[0]
    assert len(parts) > 2
    assert all(part.text_units <= 16 for part in parts)


def _entry_debug_parity():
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
    entry = _entry_debug_parity()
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
    entry = replace(_entry_debug_parity(), description="Substantive text " * 30)
    version = (entry.story_id, entry.number)

    def render(debug):
        return render_topic_parts(
            [entry],
            {"news": -100123},
            album_versions=frozenset({version}),
            code_blocks={version: "print('hello')"},
            debug=debug,
        )

    normal = render(False)
    debug = render(True)
    assert debug[0] == normal[0]
    assert "<pre>" in debug[0].html
    attached = with_attachments({version: (-100777, (5,))}, debug)
    assert sum(part.album is not None for part in attached) == 1
    assert attached[0].album == (-100777, (5,))
    assert all(part.album is None for part in attached[1:])


def test_debug_splits_metadata_without_removing_normal_output():
    entry = _entry_debug_parity()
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
    entry = _entry_debug_parity()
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
    entry = _entry_debug_parity()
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
        topics={"tech": {"keywords": ["telescope"]}},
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


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "\n  ⚡️ OpenAI   выпустили модель\nВторая строка",
            "⚡️ OpenAI выпустили модель",
        ),
        ("   \n\t", None),
        (
            "Вышел ty 1.0: Astral рекомендует чекер. Авторы uv выпустили релиз.",
            "Вышел ty 1.0: Astral рекомендует чекер.",
        ),
        (
            "Aurora сегодня радует — вышла Lumen Grove 3 с превосходным качеством текста",
            "Aurora сегодня радует — вышла Lumen Grove 3 с превосходным…",
        ),
    ],
)
def test_source_headline_keeps_the_first_sentence_in_original_wording(text, expected):
    from gleanerd.digest import headline

    assert headline(text, 60) == expected
    assert expected is None or len(expected) <= 60


def test_long_link_labels_fall_back_instead_of_dropping_links():
    from gleanerd.export.telegram import _render_entry

    links = tuple(
        SourceLink(
            index,
            f"channel{index}",
            f"https://example.org/{index}",
            "original",
            f"Channel {index}",
            headline=f"Post {index} " + "word " * 10,
        )
        for index in range(1, 9)
    )
    entry = DigestEntry("s", 1, "tech", "Story.", None, "original", "channel1", links)
    html, _ = _render_entry(entry, max_units=230)
    for index in range(1, 9):
        assert f'<a href="https://example.org/{index}">Channel {index}' in html
    assert "Channel 1: Post 1" in html
    assert "Channel 8: Post 8" not in html


def _sourced(story, source, url, *, more=()):
    """An entry from ``source``, with optional later links ``(source, url)``."""
    first = SourceLink(1, source, url, "original", source.title(), headline=story)
    links = [
        SourceLink(
            2 + n, other, link, "repeat", other.title(), headline=f"{story} again"
        )
        for n, (other, link) in enumerate(more)
    ]
    return DigestEntry(
        story, 1, "tech", f"{story}.", None, "original", source, (first, *links)
    )


def test_a_message_holds_one_sources_news_under_a_link_to_it():
    entries = [
        _sourced("One", "satire", "https://t.me/example_satire/1"),
        _sourced("Two", "wire", "https://news.example.org/a/2"),
        _sourced("Three", "satire", "https://t.me/example_satire/3"),
    ]

    first, second = render_topic_parts(entries, {"tech": -100})

    assert first.updates == (("One", 1), ("Three", 1))
    assert first.html == (
        '<a href="https://t.me/example_satire">Satire</a>\n'
        'One.\n\n<a href="https://t.me/example_satire/1">One</a>\n\n'
        'Three.\n\n<a href="https://t.me/example_satire/3">Three</a>'
    )
    assert second.html.startswith(
        '<a href="https://news.example.org/">Wire</a>\nTwo.\n\n'
    )


def test_links_from_other_sources_keep_their_names_and_no_numbers():
    entry = _sourced(
        "One",
        "satire",
        "https://t.me/example_satire/1",
        more=[("wire", "https://news.example.org/a/9")],
    )

    (part,) = render_topic_parts([entry], {"tech": -100})

    assert part.html.endswith(
        '<a href="https://t.me/example_satire/1">One</a>\n'
        '<a href="https://news.example.org/a/9">Wire: One again</a>'
    )
    assert "1. " not in part.html


def test_a_private_channel_is_named_without_a_link():
    (part,) = render_topic_parts(
        [_sourced("One", "closed", "https://t.me/c/123/1")], {"tech": -100}
    )

    assert part.html.startswith("Closed\nOne.")


def test_the_source_line_fits_inside_an_album_caption():
    entry = replace(
        _sourced("One", "satire", "https://t.me/example_satire/1"),
        description="word " * 400,
    )

    (part,) = render_topic_parts(
        [entry], {"tech": -100}, album_versions=frozenset({("One", 1)})
    )

    assert part.html.startswith('<a href="https://t.me/example_satire">Satire</a>\n')
    assert part.text_units <= 1024
