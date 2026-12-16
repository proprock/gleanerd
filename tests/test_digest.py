import io
import json
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from gleanerd.config import Config
from gleanerd.model import ModelClient, ModelSettings
from gleanerd.preferences import select_stories
from gleanerd.publications import Publication
from gleanerd.storage import (
    Source,
    Story,
    StoryUpdate,
    latest_story_update,
    mark_story_update_shown,
    open_database,
    pending_publications,
    save_processing_result,
    save_publication,
    save_source,
)

_NOW = datetime(2026, 12, 10, 10, tzinfo=UTC)


_RUSSIAN = "Телескоп обнаружил 25 новых объектов."


_ENGLISH = "The telescope detected 25 new objects."


_CORRECTION = "Correction: the telescope detected 52 new objects."


_CONFIG = Config(
    sources={key: {"processing": "local"} for key in ("ru", "en", "fix")},
    topics={"science": {"keywords": ["телескоп", "telescope"]}},
    destinations={"science": -1001234567890},
)


class _SummaryEndpoint:
    def __init__(self, *, reply=None):
        self.reply = reply
        self.requests = []

    def open(self, request, *, timeout):
        data = json.loads(json.loads(request.data)["messages"][1]["content"])
        self.requests.append(data)
        source = data.get("publication", {})
        if "topics" in data:
            choice = {"topic": next(iter(data["topics"])), "reason": "Fixture."}
            body = {"choices": [{"message": {"content": json.dumps(choice)}}]}
            return io.BytesIO(json.dumps(body).encode())
        reply = self.reply or {
            "text": source["text"].split(".")[0] + ".",
            "publication_ids": [source["publication_id"]],
        }
        body = {"choices": [{"message": {"content": json.dumps(reply)}}]}
        return io.BytesIO(json.dumps(body).encode())


def _prepare(item, story, config, client, contribution):
    from gleanerd.digest import prepare_announcement

    update = StoryUpdate(
        story.id,
        story.update_number,
        item.id,
        story.description,
        contribution,
        item.publication.source_id,
    )
    return prepare_announcement(config, client, update)


def _store(db, publications, *, config=None, client=None):
    for source, text, language, contribution in publications:
        save_source(db, Source(source, "rss", f"https://{source}.example.org/feed"))
        save_publication(
            db,
            Publication(
                source,
                source,
                text,
                _NOW,
                original_url=f"https://{source}.example.org/story",
                language=language,
            ),
        )
        (item,) = pending_publications(db, limit=1)
        number = 2 if contribution == "correction" else 1
        story = Story("story", text, "", 0, number)
        assert save_processing_result(
            db,
            item,
            story,
            contribution=contribution,
            record_update=contribution != "repeat",
            announcement=(
                _prepare(item, story, config, client, contribution)
                if config is not None and contribution != "repeat"
                else None
            ),
        )


def test_cross_language_digest_preserves_representative_and_correction_sources(
    tmp_path,
):
    from gleanerd.digest import build_digest_entries

    endpoint = _SummaryEndpoint()
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        _store(
            db, [("ru", _RUSSIAN, "ru", "original"), ("en", _ENGLISH, "en", "repeat")]
        )
        assert select_stories(db, _CONFIG, client=client, limit=10) == 1

        (original,) = build_digest_entries(db, _CONFIG, client=client)
        assert original.description == _RUSSIAN
        assert original.language == "ru"
        assert [link.url for link in original.source_links] == [
            "https://ru.example.org/story",
            "https://en.example.org/story",
        ]

        mark_story_update_shown(db, original.story_id, original.number, shown_at=_NOW)
        _store(db, [("fix", _CORRECTION, "en", "correction")])
        assert select_stories(db, _CONFIG, client=client, limit=10) == 1

        (correction,) = build_digest_entries(db, _CONFIG, client=client)
        assert correction.language == "en"
        assert correction.contribution == "correction"
        assert correction.description == _CORRECTION
        assert (
            correction.source_links[0].channel_label,
            correction.source_links[0].url,
        ) == (
            "fix",
            "https://fix.example.org/story",
        )


@pytest.mark.parametrize(
    "reply",
    [
        {"text": _RUSSIAN, "publication_ids": [999]},
        {
            "text": "The telescope detected 99 new objects. https://invented.example/",
            "publication_ids": [1],
        },
        {"text": _RUSSIAN, "publication_ids": [True]},
    ],
)
def test_invalid_summary_falls_back_to_attributed_source_excerpt(tmp_path, reply):
    from gleanerd.digest import build_digest_entries

    config = replace(_CONFIG, announcement_mode="summary")
    endpoint = _SummaryEndpoint(reply=reply)
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"),
        opener=endpoint,
    )
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        _store(db, [("ru", _RUSSIAN, "ru", "original")], config=config, client=client)
        select_stories(db, config, client=client, limit=10)

        (entry,) = build_digest_entries(db, config, client=client)
        assert entry.description == _RUSSIAN
        assert [(link.channel_label, link.url) for link in entry.source_links] == [
            ("ru", "https://ru.example.org/story")
        ]
        assert entry.source_links[0].publication_id == 1
        summaries = [data for data in endpoint.requests if "topics" not in data]
        assert len(summaries) == 1


def test_digest_leads_with_the_telegram_original_even_when_copy_is_ingested_first(
    tmp_path,
):
    from gleanerd.digest import build_digest_entries
    from gleanerd.export.telegram import render_topic_parts

    config = Config(
        topics={"science": {"keywords": ["телескоп"]}},
        destinations={"science": -1001234567890},
    )
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        source_rows = [
            ("copy", "200", "9", "https://t.me/copy_channel/9", "https://t.me/c/100/3"),
            ("origin", "100", "3", "https://t.me/original_channel/3", None),
        ]
        for source, channel, native_id, link, ref in source_rows:
            save_source(db, Source(source, "telegram", channel))
            save_publication(
                db,
                Publication(
                    source,
                    native_id,
                    _RUSSIAN,
                    _NOW,
                    original_url=link,
                    forward_reference=ref,
                    published_at=_NOW if ref else _NOW - timedelta(days=1),
                ),
            )
            (item,) = pending_publications(db, limit=1)
            assert save_processing_result(
                db,
                item,
                Story("forwarded-story", _RUSSIAN, "", 0, 1),
                contribution="original" if ref else "repeat",
                record_update=bool(ref),
            )
        select_stories(db, config, client=None, limit=10)
        (entry,) = build_digest_entries(db, config, client=None)
        assert [(link.url, link.contribution) for link in entry.source_links] == [
            ("https://t.me/original_channel/3", "original"),
            ("https://t.me/copy_channel/9", "repeat"),
        ]
        assert [link.published_at for link in entry.source_links] == [
            _NOW - timedelta(days=1),
            _NOW,
        ]
        (part,) = render_topic_parts([entry], config.destinations)
        assert ">@copy_channel" in part.html
        assert "(copy)" not in part.html


@pytest.mark.parametrize(
    ("forward_title", "label"),
    [(None, "Telegram original"), ("Иван Петров", "Иван Петров")],
)
def test_digest_keeps_telegram_reference_when_original_is_not_ingested(
    tmp_path, forward_title, label
):
    from gleanerd.digest import build_digest_entries
    from gleanerd.export.telegram import render_topic_parts

    config = Config(topics={"science": {"keywords": ["телескоп"]}})
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("news", "telegram", "200"))
        save_publication(
            db,
            Publication(
                "news",
                "9",
                _RUSSIAN,
                _NOW,
                original_url="https://t.me/news_channel/9",
                forward_reference="https://t.me/c/100/3",
                forward_title=forward_title,
                published_at=_NOW,
            ),
        )
        (item,) = pending_publications(db, limit=1)
        assert save_processing_result(
            db,
            item,
            Story("forwarded-story", _RUSSIAN, "", 0, 1),
            contribution="original",
            record_update=True,
        )
        select_stories(db, config, client=None, limit=10)
        (entry,) = build_digest_entries(db, config, client=None)
        assert [(link.url, link.contribution) for link in entry.source_links] == [
            ("https://t.me/c/100/3", "original"),
            ("https://t.me/news_channel/9", "forward"),
        ]
        # Without its own time the original takes its earliest forward's time,
        # so time ordering cannot move it below the forwards.
        assert [link.published_at for link in entry.source_links] == [_NOW, _NOW]
        (part,) = render_topic_parts([entry], {"science": -100123})
        assert part.html.index("https://t.me/c/100/3") < part.html.index(
            "https://t.me/news_channel/9"
        )
        # The origin is named by the title its forward carried, if any.
        assert part.html.startswith(f"{label}\n")
        assert ">@news_channel (forward): " in part.html


def test_permission_change_preserves_settled_semantic_answer(tmp_path):
    from dataclasses import replace

    class Model(ModelClient):
        calls = 0

        def choose_topic(self, source, topics):
            self.calls += 1
            return next(iter(topics)), "Relevant."

    client = Model(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
    config = replace(_CONFIG, topics={"science": {"keywords": ["astronomy"]}})
    with closing(open_database(tmp_path / "cache.db")) as db:
        _store(db, [("ru", _RUSSIAN, "ru", "original")])
        select_stories(db, config, client=client, limit=1)
        assert client.calls == 1
        config = replace(
            config, sources={**config.sources, "en": {"processing": "disabled"}}
        )
        select_stories(db, config, client=client, limit=1)
        assert client.calls == 1
        config = replace(
            config, sources={**config.sources, "ru": {"processing": "external"}}
        )
        select_stories(db, config, client=client, limit=1)
        assert client.calls == 1


@pytest.mark.parametrize(
    ("start", "end", "want"),
    [(2, 2, "A corrected count of 73 was confirmed."), (99, 99, None)],
)
def test_indexed_excerpt_uses_one_request_and_safe_fallback(tmp_path, start, end, want):
    from dataclasses import replace

    from gleanerd.digest import build_digest_entries

    body = (
        "Telescope survey. A corrected count of 73 was confirmed. "
        + "More data from the observatory. " * 12
        + "A truncated ending"
    )
    endpoint = _SummaryEndpoint(reply={"publication_id": 1, "start": start, "end": end})
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    cfg = replace(_CONFIG, announcement_mode="excerpt", announcement_max_chars=256)
    with closing(open_database(tmp_path / "db")) as db:
        save_source(db, Source("en", "rss", "https://example.org"))
        save_publication(db, Publication("en", "1", body, _NOW))
        (item,) = pending_publications(db, limit=1)
        story = Story("id", body, "", 0, 1)
        save_processing_result(
            db,
            item,
            story,
            contribution="original",
            record_update=True,
            announcement=_prepare(item, story, cfg, client, "original"),
        )
        select_stories(db, cfg, client=None, limit=1)
        (entry,) = build_digest_entries(db, cfg, client=client)
    (request,) = endpoint.requests
    assert "A truncated ending" not in request["sentences"].values()
    if want:
        assert entry.description == want
    else:
        assert (
            entry.description.startswith("Telescope survey.")
            and len(entry.description) <= 280
        )


@pytest.mark.parametrize(
    "sentence",
    [
        "Reedvault Inc. denied the claim.",
        "Скорость составила 12 тыс. файлов в секунду.",
        "Встреча прошла в г. Казани.",
        "The change affects recordings, e.g. browser traces.",
    ],
)
def test_indexed_excerpt_keeps_abbreviations_with_context(sentence):
    from gleanerd.digest import _excerpt_sentences

    assert _excerpt_sentences(f"Report. {sentence} More details! Partial") == [
        "Report.",
        sentence,
        "More details!",
    ]


def test_default_announcement_stops_at_first_paragraph(tmp_path):
    from gleanerd.digest import build_digest_entries

    body = "Телескоп обнаружил новый объект.\nНаблюдения продолжаются.\n\nПодробности."
    endpoint = _SummaryEndpoint()
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    with closing(open_database(tmp_path / "db")) as db:
        _store(db, [("ru", body, "ru", "original")])
        select_stories(db, _CONFIG, client=None, limit=1)
        (entry,) = build_digest_entries(db, _CONFIG, client=client)
    assert (
        entry.description == "Телескоп обнаружил новый объект. Наблюдения продолжаются."
    )
    assert not endpoint.requests


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            "ТЕЛЕСКОП 2\n\nТелескоп снял комету.\n\nПодробности.",
            "Телескоп снял комету.",
        ),
        ("ТЕЛЕСКОП 2", "ТЕЛЕСКОП 2"),
        ("Телескоп снял. Смотрите.\n\nПодробности.", "Телескоп снял. Смотрите."),
    ],
)
def test_title_line_already_shown_as_link_label_is_not_the_announcement(
    tmp_path, body, expected
):
    from gleanerd.digest import build_digest_entries

    with closing(open_database(tmp_path / "db")) as db:
        _store(db, [("ru", body, "ru", "original")], config=_CONFIG)
        select_stories(db, _CONFIG, client=None, limit=1)
        (entry,) = build_digest_entries(db, _CONFIG, client=None)
    assert entry.description == expected


@pytest.mark.parametrize(
    ("mode", "reply", "expected"),
    [
        ("lead", None, "A telescope found a…"),
        (
            "summary",
            {"publication_ids": [1], "text": "Observatory discovery."},
            "Observatory discove…",
        ),
        ("excerpt", {"publication_id": 1, "start": 3, "end": 3}, "Data followed."),
        (
            "summary",
            {"publication_ids": [2], "text": "Unattributed."},
            "A telescope found a…",
        ),
        (
            "excerpt",
            {"publication_id": 1, "start": 99, "end": 99},
            "A telescope found a…",
        ),
    ],
)
def test_announcement_modes_respect_limit_and_fall_back(
    tmp_path, mode, reply, expected
):
    from dataclasses import replace

    from gleanerd.config import load_config
    from gleanerd.digest import build_digest_entries

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        f'[processing]\nannouncement_mode="{mode}"\nannouncement_max_chars=20\n'
    )
    config = replace(
        load_config(config_path), topics=_CONFIG.topics, sources=_CONFIG.sources
    )
    endpoint = _SummaryEndpoint(reply=reply)
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    with closing(open_database(tmp_path / "db")) as db:
        _store(
            db,
            [
                (
                    "en",
                    "A telescope found a planet. It is large.\n\nData followed.",
                    "en",
                    "original",
                )
            ],
            config=config,
            client=client,
        )
        select_stories(db, config, client=None, limit=1)
        (entry,) = build_digest_entries(db, config, client=client)
    assert entry.description == expected
    assert len(entry.description) <= 20
    assert len(endpoint.requests) == (0 if mode == "lead" else 1)


@pytest.mark.parametrize(
    "setting",
    [
        'announcement_mode="automatic"',
        "announcement_mode=false",
        "announcement_max_chars=0",
        "announcement_max_chars=1201",
        "announcement_max_chars=true",
    ],
)
def test_rejects_invalid_announcement_settings(tmp_path, setting):
    from gleanerd.config import ConfigError, load_config

    config = tmp_path / "config.toml"
    config.write_text(f"[processing]\n{setting}\n")
    with pytest.raises(ConfigError, match=setting.split("=")[0]):
        load_config(config)


@pytest.mark.parametrize(
    ("title", "url", "label", "tag"),
    [
        ("Новости <Linux>", "https://t.me/c/123/1", "Новости <Linux>", "НовостиLinux"),
        (None, "https://t.me/example_linux/1", "@example_linux", "Telegram123"),
        (None, "https://t.me/c/123/1", "Telegram", "Telegram123"),
    ],
)
def test_telegram_links_use_channel_title_or_public_name(
    tmp_path, title, url, label, tag
):
    from html import escape

    from gleanerd.digest import build_digest_entries
    from gleanerd.export.telegram import render_topic_parts

    with closing(open_database(tmp_path / "db")) as db:
        save_source(db, Source("telegram-123", "telegram", "123", title=title))
        save_publication(
            db, Publication("telegram-123", "1", _RUSSIAN, _NOW, original_url=url)
        )
        (item,) = pending_publications(db, limit=1)
        save_processing_result(
            db,
            item,
            Story("id", _RUSSIAN, "", 0, 1),
            contribution="original",
            record_update=True,
        )
        select_stories(db, _CONFIG, client=None, limit=1)
        (entry,) = build_digest_entries(db, _CONFIG, client=None)
    (link,) = entry.source_links
    assert (link.channel_label, link.url) == (label, url)
    (part,) = render_topic_parts([entry], _CONFIG.destinations)
    # The source heads the message; the post link needs no name of its own.
    public = url.startswith("https://t.me/example_linux/")
    header = (
        f'<a href="https://t.me/example_linux">{escape(label)}</a>'
        if public
        else escape(label)
    )
    # Its hashtag follows: from the title, else from the source key.
    assert part.html.startswith(f"{header}\u2003#{tag}\n")
    shown = _RUSSIAN.splitlines()[0].strip()
    assert f'<a href="{url}">{escape(shown)}</a>' in part.html


def test_preview_preserves_saved_announcement_when_config_changes(tmp_path):
    from gleanerd.app import preview_telegram

    config = replace(_CONFIG, announcement_mode="lead", announcement_max_chars=18)
    database = tmp_path / "gleanerd.sqlite3"
    with closing(open_database(database)) as db:
        save_source(db, Source("news", "telegram", "123", title="Old channel title"))
        save_publication(
            db,
            Publication(
                "news", "1", _RUSSIAN, _NOW, original_url="https://t.me/c/123/1"
            ),
        )
        (item,) = pending_publications(db, limit=1)
        story = Story("id", _RUSSIAN, "", 0, 1)
        save_processing_result(
            db,
            item,
            story,
            contribution="original",
            record_update=True,
            announcement=_prepare(item, story, config, None, "original"),
        )
        select_stories(db, config, client=None, limit=1)
    (first,) = preview_telegram(config, data_dir=tmp_path)
    header = "Old channel title\u2003#OldChannelTitle\n"
    assert first.html.startswith(header + _RUSSIAN[:17].rstrip() + "…")

    longer = replace(config, announcement_max_chars=256)
    (second,) = preview_telegram(longer, data_dir=tmp_path)
    assert second.html.startswith(header + _RUSSIAN[:17].rstrip() + "…")

    with closing(open_database(database)) as db:
        save_source(db, Source("news", "telegram", "123", title="New channel title"))
    (third,) = preview_telegram(longer, data_dir=tmp_path)
    assert "New channel title" in third.html
    assert "Old channel title" not in third.html
    # A renamed channel keeps its saved hashtag.
    assert "New channel title\u2003#OldChannelTitle\n" in third.html


def test_announcement_is_saved_with_original_excerpt(tmp_path):
    with closing(open_database(tmp_path / "db.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://example.org/feed"))
        save_publication(
            db, Publication("news", "1", "Original long text.", datetime.now(UTC))
        )
        (item,) = pending_publications(db, limit=1)
        assert save_processing_result(
            db,
            item,
            Story("s", "Original long text.", "", 0, 1),
            contribution="original",
            record_update=True,
            announcement="A short announcement.",
        )
        update = latest_story_update(db, "s")
        assert update is not None
        assert update.excerpt == "Original long text."
        assert update.announcement == "A short announcement."


def test_new_database_omits_obsolete_draft_cache(tmp_path):
    with closing(open_database(tmp_path / "db.sqlite3")) as db:
        assert (
            db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='edition_drafts'"
            ).fetchone()
            is None
        )
