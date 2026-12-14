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
    topics={"science": {"terms": ["телескоп", "telescope"]}},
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
    return prepare_announcement(config, client, update, item)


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
        assert original.render_text().startswith(_RUSSIAN)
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
        assert correction.render_text().splitlines()[:3] == [
            _CORRECTION,
            "",
            "fix https://fix.example.org/story",
        ]


@pytest.mark.parametrize(
    "reply",
    [
        {"text": _RUSSIAN, "publication_ids": [999]},
        {
            "text": "The telescope detected 99 new objects. https://invented.example/",
            "publication_ids": [1],
        },
        {"text": _RUSSIAN, "publication_ids": [True]},
        {"text": "новых объектов.", "publication_ids": [1]},
        {"text": _ENGLISH, "publication_ids": [1]},
    ],
)
def test_invalid_summary_falls_back_to_attributed_source_excerpt(tmp_path, reply):
    from gleanerd.digest import build_digest_entries

    config = replace(_CONFIG, direct_excerpt_max_chars=0)
    endpoint = _SummaryEndpoint(reply=reply)
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"),
        opener=endpoint,
    )
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        _store(db, [("ru", _RUSSIAN, "ru", "original")], config=config, client=client)
        select_stories(db, config, client=client, limit=10)

        (entry,) = build_digest_entries(db, config, client=client)
        assert entry.render_text() == f"{_RUSSIAN}\n\nru https://ru.example.org/story"
        assert entry.source_links[0].publication_id == 1
        assert len(endpoint.requests) == 1


def test_digest_leads_with_the_telegram_original_even_when_copy_is_ingested_first(
    tmp_path,
):
    from gleanerd.digest import build_digest_entries
    from gleanerd.export.telegram import render_topic_parts

    config = Config(
        topics={"science": {"terms": ["телескоп"]}},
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
        assert "@copy_channel (copy)" in part.html


def test_digest_keeps_telegram_reference_when_original_is_not_ingested(tmp_path):
    from gleanerd.digest import build_digest_entries

    config = Config(topics={"science": {"terms": ["телескоп"]}})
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
        assert [link.published_at for link in entry.source_links] == [None, _NOW]


def test_direct_excerpt_reuses_complete_original_and_links(tmp_path):
    from dataclasses import replace

    from gleanerd.config import load_config
    from gleanerd.digest import build_digest_entries

    config_path = tmp_path / "test.toml"
    config_path.write_text("[processing]\ndirect_excerpts=true\n")
    config = replace(_CONFIG, direct_excerpts=load_config(config_path).direct_excerpts)
    endpoint = _SummaryEndpoint()
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    with closing(open_database(tmp_path / "digest.db")) as db:
        _store(db, [("ru", _RUSSIAN, "ru", "original")], config=config, client=client)
        select_stories(db, config, client=client, limit=1)
        (entry,) = build_digest_entries(db, config, client=client)
        assert not endpoint.requests
        assert entry.description == _RUSSIAN
        assert entry.source_links[0].url == "https://ru.example.org/story"


def test_permission_change_preserves_settled_semantic_answer(tmp_path):
    from dataclasses import replace

    from gleanerd.model import ModelSelection

    class Model(ModelClient):
        calls = 0

        def select(self, source, profile, topics, *, binary=False):
            self.calls += 1
            return ModelSelection("science", (), 1, "Relevant.")

    client = Model(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
    config = replace(_CONFIG, topics={"science": {"terms": ["astronomy"]}})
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
    ("revision", "tail"),
    [
        (2, "Correction. The revised count is 13."),
        (1, "Correction. See https://example.org/details for the new value."),
        (1, "Correction. " + "Long quote. " * 40),
        (1, "Some unrelated conclusion."),
        (1, "Correction: incomplete"),
    ],
)
def test_unverified_closing_text_cannot_replace_version_excerpt(revision, tail):
    from gleanerd.digest import _late_correction
    from gleanerd.storage import PendingPublication, StoryUpdate

    first = "An initial report. " * 80
    item = PendingPublication(1, revision, Publication("en", "1", first + tail, _NOW))
    update = StoryUpdate("story", 2, 1, first[:1200], "correction", "en")
    assert _late_correction(update, item) is None


@pytest.mark.parametrize(
    ("size", "threshold", "calls"),
    [(255, 256, 0), (256, 256, 0), (257, 256, 1), (255, 0, 1), (300, 320, 0)],
)
def test_configured_direct_limit_uses_display_text_and_keeps_source(
    tmp_path, size, threshold, calls
):
    from dataclasses import replace

    from gleanerd.config import load_config
    from gleanerd.digest import build_digest_entries

    path = tmp_path / "test.toml"
    path.write_text(
        f"[processing]\ndirect_excerpts=true\ndirect_excerpt_max_chars={threshold}\n"
    )
    config = replace(load_config(path), topics=_CONFIG.topics, sources=_CONFIG.sources)
    endpoint = _SummaryEndpoint()
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    expected = "Телескоп. " + "я" * (size - len("Телескоп. "))
    text = expected.replace(". ", ".\n\n") + " https://news.example.org/more"
    with closing(open_database(tmp_path / "db")) as db:
        save_source(db, Source("ru", "rss", "https://example.org/rss"))
        save_publication(
            db, Publication("ru", "1", text, _NOW, original_url="https://example.org/1")
        )
        (item,) = pending_publications(db, limit=1)
        story = Story("id", text, "", 0, 1)
        save_processing_result(
            db,
            item,
            story,
            contribution="original",
            record_update=True,
            announcement=_prepare(item, story, config, client, "original"),
        )
        select_stories(db, config, client=None, limit=1)
        (entry,) = build_digest_entries(db, config, client=client)
    assert len(endpoint.requests) == calls
    assert entry.description == ("Телескоп." if calls else expected)
    assert entry.source_links[0].url == "https://example.org/1"


@pytest.mark.parametrize("value", ["true", "-1", "1201", "256.5", '"256"'])
def test_invalid_direct_limit_is_rejected(tmp_path, value):
    from gleanerd.config import ConfigError, load_config

    path = tmp_path / "test.toml"
    path.write_text(f"[processing]\ndirect_excerpt_max_chars={value}\n")
    with pytest.raises(ConfigError, match="direct_excerpt_max_chars"):
        load_config(path)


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
    cfg = replace(_CONFIG, indexed_excerpts=True, direct_excerpt_max_chars=256)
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
    ("mode", "reply", "expected"),
    [
        ("lead", None, "A telescope found a…"),
        (
            "summary",
            {"publication_ids": [1], "text": "Observatory discovery."},
            "Observatory discove…",
        ),
        ("excerpt", {"publication_id": 1, "start": 2, "end": 2}, "Data followed."),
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
        "indexed_excerpts=true\n"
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
            [("en", "A telescope found a planet.\n\nData followed.", "en", "original")],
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
    ("title", "url", "label"),
    [
        ("Новости <Linux>", "https://t.me/c/123/1", "Новости <Linux>"),
        (None, "https://t.me/example_linux/1", "@example_linux"),
        (None, "https://t.me/c/123/1", "Telegram"),
    ],
)
def test_telegram_links_use_channel_title_or_public_name(tmp_path, title, url, label):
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
    assert (link.label, link.url) == (label, url)
    (part,) = render_topic_parts([entry], _CONFIG.destinations)
    assert f'<a href="{url}">{escape(label)}</a>' in part.html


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
    assert first.html.startswith(_RUSSIAN[:17].rstrip() + "…")
    assert "Old channel title" in first.html

    longer = replace(config, announcement_max_chars=256)
    (second,) = preview_telegram(longer, data_dir=tmp_path)
    assert second.html.startswith(_RUSSIAN[:17].rstrip() + "…")
    assert "Old channel title" in second.html

    with closing(open_database(database)) as db:
        save_source(db, Source("news", "telegram", "123", title="New channel title"))
    (third,) = preview_telegram(longer, data_dir=tmp_path)
    assert "New channel title" in third.html
    assert "Old channel title" not in third.html
