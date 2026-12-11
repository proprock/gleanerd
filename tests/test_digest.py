import io
import json
from contextlib import closing
from datetime import UTC, datetime

import pytest

from gleanerd.config import Config
from gleanerd.model import ModelClient, ModelSettings
from gleanerd.preferences import select_stories
from gleanerd.publications import Publication
from gleanerd.storage import (
    Source,
    Story,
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
        source = data["publication"]
        reply = self.reply or {
            "text": source["text"].split(".")[0] + ".",
            "publication_ids": [source["publication_id"]],
        }
        body = {"choices": [{"message": {"content": json.dumps(reply)}}]}
        return io.BytesIO(json.dumps(body).encode())


def _store(db, publications):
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
        story = Story("story", _CORRECTION if number == 2 else _RUSSIAN, "", 0, number)
        assert save_processing_result(
            db,
            item,
            story,
            contribution=contribution,
            record_update=contribution != "repeat",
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

    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"),
        opener=_SummaryEndpoint(reply=reply),
    )
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        _store(db, [("ru", _RUSSIAN, "ru", "original")])
        select_stories(db, _CONFIG, client=client, limit=10)

        (entry,) = build_digest_entries(db, _CONFIG, client=client)
        assert entry.render_text() == f"{_RUSSIAN}\n\nru https://ru.example.org/story"
        assert entry.source_links[0].publication_id == 1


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
        (part,) = render_topic_parts([entry], config.destinations)
        assert "copy (copy)" in part.html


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
