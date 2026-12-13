import io
import json
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest

from gleanerd.config import ConfigError, load_config
from gleanerd.model import ModelClient, ModelSettings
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

_DUE = datetime(2026, 12, 11, 7, 30, tzinfo=UTC)
_CHANNEL = -1001234567890


def test_preview_matches_scheduled_parts_and_does_not_consume_edition(
    tmp_path, monkeypatch
):
    from gleanerd.app import export_due_digest, preview_telegram
    from gleanerd.export.delivery import delivery_status, edition_exists

    config_file = tmp_path / "config.toml"
    config_file.write_text("""
        [sources.news]
        processing = "local"
        [topics.science]
        terms = ["telescope"]
        [processing]
        announcement_mode = "summary"
        [export.telegram.channels]
        science = -1001234567890
        [export.schedule]
        time = "08:30"
        timezone = "Europe/Warsaw"
    """)
    config = load_config(config_file)
    summaries = []

    class Endpoint:
        def open(self, request, *, timeout):
            data = json.loads(json.loads(request.data)["messages"][1]["content"])
            publication = data["publication"]
            pieces = publication["text"].split(". ")
            text = pieces[0] + "." if not summaries else pieces[-1]
            summaries.append(text)
            reply = {"text": text, "publication_ids": [publication["publication_id"]]}
            return io.BytesIO(
                json.dumps(
                    {"choices": [{"message": {"content": json.dumps(reply)}}]}
                ).encode()
            )

    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=Endpoint()
    )
    monkeypatch.setattr("gleanerd.app.configured_model", lambda config: client)
    path = tmp_path / "gleanerd.sqlite3"

    def add_story(db, key):
        text = "The telescope detected a comet. The exposure lasted 10 seconds."
        save_publication(
            db, Publication("news", key, text, _DUE, f"https://news.example.org/{key}")
        )
        (item,) = pending_publications(db, limit=1)
        assert save_processing_result(
            db,
            item,
            Story(key, text, "", 0, 1),
            contribution="original",
            record_update=True,
        )
        assert select_stories(db, config, client=client, limit=10) == 1

    with closing(open_database(path)) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed"))
        add_story(db, "first")

    sent = []

    class FakeSender:
        def send(self, destination, html):
            sent.append((destination, html))
            return len(sent)

    before = _DUE - timedelta(minutes=1)
    assert preview_telegram(config, data_dir=tmp_path, now=before) == []
    assert (
        export_due_digest(
            config, data_dir=tmp_path, clock=lambda: before, sender=FakeSender()
        ).sent
        == 0
    )
    (preview,) = preview_telegram(config, data_dir=tmp_path, now=_DUE)
    assert preview.destination == _CHANNEL
    assert sent == []
    with closing(open_database(path)) as db:
        assert not edition_exists(db, "daily/2026-12-11")
        assert delivery_status(db) == ({}, [])
        save_source(db, Source("late", "rss", "https://late.example.org/feed"))
        save_publication(
            db,
            Publication(
                "late",
                "repeat",
                "The telescope detected a comet.",
                _DUE,
                "https://late.example.org/repeat",
            ),
        )
        (item,) = pending_publications(db, limit=1)
        assert save_processing_result(
            db,
            item,
            Story("first", "The telescope detected a comet.", "science", 1, 1),
            contribution="repeat",
        )

    assert (
        export_due_digest(
            config, data_dir=tmp_path, clock=lambda: _DUE, sender=FakeSender()
        ).sent
        == 1
    )
    assert sent == [(_CHANNEL, preview.html)]
    assert summaries == ["The telescope detected a comet."]

    with closing(open_database(path)) as db:
        add_story(db, "second")
    same_window = _DUE + timedelta(hours=4)
    assert (
        export_due_digest(
            config, data_dir=tmp_path, clock=lambda: same_window, sender=FakeSender()
        ).sent
        == 0
    )
    (old,) = preview_telegram(config, data_dir=tmp_path, now=same_window)
    assert old.html == preview.html and old.status == "sent"
    assert (
        export_due_digest(
            config,
            data_dir=tmp_path,
            clock=lambda: _DUE + timedelta(days=1),
            sender=FakeSender(),
        ).sent
        == 1
    )


@pytest.mark.parametrize("time, zone", [("25:10", "UTC"), ("08:00", "Invalid/Zone")])
def test_invalid_schedule_is_rejected_at_config_load(tmp_path, time, zone):
    filename = tmp_path / "config.toml"
    filename.write_text(f'[export.schedule]\ntime = "{time}"\ntimezone = "{zone}"\n')
    with pytest.raises(ConfigError, match="export.schedule"):
        load_config(filename)


def test_daily_window_previews_a_ready_retry_from_a_prior_day(tmp_path):
    from gleanerd.app import export_due_digest, preview_telegram
    from gleanerd.export.delivery import dispatch_pending, stage_edition
    from gleanerd.export.telegram import DigestPart, RetryDelivery

    config_file = tmp_path / "config.toml"
    config_file.write_text("""
        [topics.science]
        [export.telegram.channels]
        science = -1001234567890
        [export.schedule]
        time = "08:30"
        timezone = "Europe/Warsaw"
    """)
    config = load_config(config_file)
    prior = _DUE - timedelta(days=1)
    part = DigestPart("science", _CHANNEL, "Persisted <b>HTML</b>", 14, ())
    sent = []

    class Sender:
        def send(self, destination, html):
            if not sent:
                sent.append("delayed")
                raise RetryDelivery("Rate limit.", retry_after=60)
            sent.append(html)
            return 42

    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        assert stage_edition(db, "daily/2026-12-10", [part], now=prior)
        assert dispatch_pending(db, Sender(), clock=lambda: prior).retried == 1

    before_today = _DUE - timedelta(minutes=5)
    (preview,) = preview_telegram(config, data_dir=tmp_path, now=before_today)
    assert (preview.destination, preview.html, preview.status) == (
        _CHANNEL,
        part.html,
        "pending",
    )
    assert sent == ["delayed"]
    assert (
        export_due_digest(
            config, data_dir=tmp_path, clock=lambda: before_today, sender=Sender()
        ).sent
        == 1
    )
    assert sent == ["delayed", part.html]


def test_saved_part_is_not_sent_after_destination_changes(tmp_path):
    from gleanerd.app import export_due_digest
    from gleanerd.export.delivery import edition_deliveries, stage_edition
    from gleanerd.export.telegram import DigestPart

    config_file = tmp_path / "config.toml"
    config_file.write_text("""
        [topics.science]
        [export.telegram.channels]
        science = -1001234567891
        [export.schedule]
        time = "08:30"
        timezone = "Europe/Warsaw"
    """)
    config = load_config(config_file)
    path = tmp_path / "gleanerd.sqlite3"

    class Sender:
        def send(self, destination, html):
            pytest.fail("An obsolete destination must never be contacted.")

    with closing(open_database(path)) as db:
        part = DigestPart("science", _CHANNEL, "Persisted part", 14, ())
        assert stage_edition(db, "daily/2026-12-10", [part], now=_DUE)

    report = export_due_digest(
        config, data_dir=tmp_path, clock=lambda: _DUE, sender=Sender()
    )
    assert report.rejected == 1
    with closing(open_database(path)) as db:
        assert edition_deliveries(db, "daily/2026-12-10")[0].status == "rejected"
