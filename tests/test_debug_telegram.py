from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

from gleanerd.config import ConfigError, load_config
from gleanerd.digest import DigestEntry, SourceLink
from gleanerd.export.telegram import render_topic_parts


def _entry(story_id: str = "story1") -> DigestEntry:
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


def test_debug_renders_each_version_separately_with_numbered_links_and_trailing_id():
    parts = render_topic_parts(
        [_entry("story1"), _entry("story2")],
        {"news": -100123},
        group_articles=True,
        debug=True,
    )

    assert [part.updates for part in parts] == [(("story1", 2),), (("story2", 2),)]
    assert parts[0].html == (
        "New &lt;story&gt;\n\n"
        '<a href="https://example.org/1?x=3&amp;y=4">1. wire</a> · time unknown\n'
        '<a href="https://example.org/2">2. wire-2 (copy)</a> · time unknown\n\n'
        "ID: story1 / v2"
    )
    assert parts[1].html.endswith("ID: story2 / v2")


def test_debug_uses_compact_links_when_needed_without_losing_links():
    [part] = render_topic_parts(
        [_entry("s")], {"news": -100123}, max_units=65, debug=True
    )

    assert ">1</a>" in part.html
    assert ">2</a>" in part.html
    assert part.html.endswith("ID: s / v2")
    assert part.text_units <= 65


def test_debug_shows_each_sources_actual_publication_time_in_utc():
    entry = _entry()
    first = replace(
        entry.source_links[0],
        published_at=datetime(
            2026, 12, 8, 18, 28, 19, tzinfo=timezone(timedelta(hours=1))
        ),
    )
    second = replace(
        entry.source_links[1], published_at=datetime(2026, 12, 8, 17, 9, 33, tzinfo=UTC)
    )
    [part] = render_topic_parts(
        [replace(entry, source_links=(first, second))], {"news": -100123}, debug=True
    )
    assert "1. wire</a> · 2026-12-08 17:28:19 UTC" in part.html
    assert "2. wire-2 (copy)</a> · 2026-12-08 17:09:33 UTC" in part.html


def test_ordinary_export_does_not_add_review_timestamps():
    entry = _entry()
    link = replace(
        entry.source_links[0], published_at=datetime(2026, 12, 8, tzinfo=UTC)
    )
    [part] = render_topic_parts(
        [replace(entry, source_links=(link,))], {"news": -100123}
    )
    assert "2026-12-08" not in part.html


def test_debug_rejects_an_article_when_even_compact_links_cannot_fit():
    with pytest.raises(ConfigError, match="Debug export cannot fit"):
        render_topic_parts([_entry()], {"news": -100123}, max_units=16, debug=True)
