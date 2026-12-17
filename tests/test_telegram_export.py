from gleanerd.config import Config
from gleanerd.digest import DigestEntry, SourceLink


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
        story_selections,
    )

    config = Config(
        destinations={"technology": -1001234567890, "science": -1001234567891},
        topics={
            "technology": {
                "priority": 2,
                "terms": ["операционной системы", "software"],
            },
            "science": {"priority": 1, "terms": ["телескопа", "telescope"]},
        },
    )
    contents = [
        ("ru", "Обновление операционной системы для телескопа."),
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
        assert story_selections(db)[0].secondary_tags == ("science",)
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


def test_group_spanning_topics_rechecks_each_route_before_retry(tmp_path):
    from contextlib import closing
    from datetime import UTC, datetime

    from gleanerd.export.delivery import (
        preview_pending_deliveries,
        reject_changed_routes,
    )
    from gleanerd.export.telegram import render_topic_parts
    from gleanerd.storage import open_database

    routes = {"games": -1001234567890, "software": -1001234567890}
    entries = [
        _entry("a", "games", "Unreal Engine for games."),
        _entry("b", "software", "New Unreal Engine features."),
    ]
    (part,) = render_topic_parts(entries, routes, group_articles=True)
    assert part.updates == (("a", 1), ("b", 1))
    now = datetime(2026, 12, 12, tzinfo=UTC)
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        db.execute(
            "INSERT INTO delivery_editions VALUES ('edition', ?)", (now.isoformat(),)
        )
        db.execute(
            "INSERT INTO deliveries (destination, delivery_key, payload, edition_key, part_number, topic) VALUES (?, 'part', ?, 'edition', 1, ?)",
            (str(part.destination), part.html, part.topic),
        )
        db.commit()
        assert len(preview_pending_deliveries(db, now, routes)) == 1
        routes["software"] = -1001234567891
        assert not preview_pending_deliveries(db, now, routes)
        assert reject_changed_routes(db, routes) == 1


def test_group_splits_without_dropping_links_or_exceeding_limit():
    from gleanerd.export.telegram import render_topic_parts

    entries = [
        _entry(
            str(i), "tech", "Unreal Engine 🚀 editor.", url=f"https://example.org/{i}"
        )
        for i in range(3)
    ]
    parts = render_topic_parts(
        entries, {"tech": -1001234567890}, group_articles=True, max_units=40
    )
    assert len(parts) == 3
    for i, part in enumerate(parts):
        assert part.text_units <= 40
        assert f"https://example.org/{i}" in part.html
        assert part.updates == ((str(i), 1),)


def test_grouped_album_has_its_own_text_immediately_before_media():
    from gleanerd.export.telegram import render_topic_parts

    entries = [
        _entry(str(i), "space", f"Atlas Observatory report {i}") for i in range(3)
    ]
    parts = render_topic_parts(
        entries,
        {"space": -1001234567890},
        group_articles=True,
        album_versions=frozenset({("1", 1)}),
    )
    assert [part.updates for part in parts] == [((str(i), 1),) for i in range(3)]
    assert all(part.html.startswith("• ") for part in parts)
