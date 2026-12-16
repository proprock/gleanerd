from contextlib import closing
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from gleanerd.app import export_due_digest
from gleanerd.config import ConfigError, load_config
from gleanerd.export.telegram import RetryDelivery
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


def test_preview_does_not_consume_edition_and_export_includes_new_sources(
    tmp_path, monkeypatch
):
    from gleanerd.app import export_due_digest, preview_telegram
    from gleanerd.export.delivery import delivery_status, edition_exists

    config_file = tmp_path / "config.toml"
    config_file.write_text("""
        [sources.news]
        folder = "news"
        processing = "local"
        [telegram.folders.news]
        title = "News"
        [sources.late]
        kind = "rss"
        url = "https://example.test/late"
        enabled = false
        processing = "disabled"
        folder = "news"
        [telegram.folders.news.topics.science]
        keywords = ["telescope"]
        [processing]
        announcement_mode = "summary"
        [telegram.folders.news.topics.science.telegram]
        channel = -1001234567890
        [export.schedule]
        interval_hours = 1
    """)
    config = load_config(config_file)

    class Endpoint:
        def open(self, request, *, timeout):
            raise AssertionError("Existing updates must not invoke the model at export")

    class Client(ModelClient):
        def choose_topic(self, source, topics):
            return next(iter(topics)), "Fixture topic."

    client = Client(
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

    (preview,) = preview_telegram(config, data_dir=tmp_path, now=_DUE)
    assert preview.destination == _CHANNEL
    assert sent == []
    with closing(open_database(path)) as db:
        assert config.export_schedule is not None
        assert not edition_exists(db, config.export_schedule.edition_key(_DUE))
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
            Story("first", "The telescope detected a comet.", "news.science", 1, 1),
            contribution="repeat",
        )

    (updated_preview,) = preview_telegram(config, data_dir=tmp_path, now=_DUE)
    assert "https://late.example.org/repeat" not in preview.html
    assert "https://late.example.org/repeat" in updated_preview.html
    assert (
        export_due_digest(
            config, data_dir=tmp_path, clock=lambda: _DUE, sender=FakeSender()
        ).sent
        == 1
    )
    assert sent == [(_CHANNEL, updated_preview.html)]

    with closing(open_database(path)) as db:
        add_story(db, "second")
    same_window = _DUE + timedelta(minutes=10)
    assert (
        export_due_digest(
            config, data_dir=tmp_path, clock=lambda: same_window, sender=FakeSender()
        ).sent
        == 0
    )
    (old,) = preview_telegram(config, data_dir=tmp_path, now=same_window)
    assert old.html == updated_preview.html and old.status == "sent"
    assert (
        export_due_digest(
            config,
            data_dir=tmp_path,
            clock=lambda: _DUE + timedelta(hours=1),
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


def test_hourly_window_previews_a_ready_retry_from_a_prior_day(tmp_path):
    from gleanerd.app import export_due_digest, preview_telegram
    from gleanerd.export.delivery import dispatch_pending, stage_edition
    from gleanerd.export.telegram import DigestPart, RetryDelivery

    config_file = tmp_path / "config.toml"
    config_file.write_text("""
        [telegram.folders.news]
        title = "News"
        [sources.news]
        kind = "rss"
        url = "https://example.test/news"
        enabled = false
        processing = "disabled"
        folder = "news"
        [sources.late]
        kind = "rss"
        url = "https://example.test/late"
        enabled = false
        processing = "disabled"
        folder = "news"
        [telegram.folders.news.topics.science]
        [telegram.folders.news.topics.science.telegram]
        channel = -1001234567890
        [export.schedule]
        interval_hours = 1
    """)
    config = load_config(config_file)
    prior = _DUE - timedelta(days=1)
    part = DigestPart("news.science", _CHANNEL, "Persisted <b>HTML</b>", 14, ())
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
        [telegram.folders.news]
        title = "News"
        [sources.news]
        kind = "rss"
        url = "https://example.test/news"
        enabled = false
        processing = "disabled"
        folder = "news"
        [sources.late]
        kind = "rss"
        url = "https://example.test/late"
        enabled = false
        processing = "disabled"
        folder = "news"
        [telegram.folders.news.topics.science]
        [telegram.folders.news.topics.science.telegram]
        channel = -1001234567891
        [export.schedule]
        interval_hours = 1
    """)
    config = load_config(config_file)
    path = tmp_path / "gleanerd.sqlite3"

    class Sender:
        def send(self, destination, html):
            pytest.fail("An obsolete destination must never be contacted.")

    with closing(open_database(path)) as db:
        part = DigestPart("news.science", _CHANNEL, "Persisted part", 14, ())
        assert stage_edition(db, "daily/2026-12-10", [part], now=_DUE)

    report = export_due_digest(
        config, data_dir=tmp_path, clock=lambda: _DUE, sender=Sender()
    )
    assert report.rejected == 1
    with closing(open_database(path)) as db:
        assert edition_deliveries(db, "daily/2026-12-10")[0].status == "rejected"


# Hourly scheduling does not enable automatic delivery by itself.
NOW = datetime(2026, 12, 1, 12, 10, tzinfo=UTC)


BASE_CONFIG = """
[sources.news]
folder = "news"
processing = "local"
[telegram.folders.news]
title = "News"
[sources.late]
kind = "rss"
url = "https://example.test/late"
enabled = false
processing = "disabled"
folder = "news"
[telegram.folders.news.topics.science]
keywords = ["telescope"]
[telegram.folders.news.topics.science.telegram]
channel = -1001234567890
"""


def load(tmp_path, schedule):
    path = tmp_path / "config.toml"
    path.write_text(BASE_CONFIG + schedule)
    return load_config(path)


def add_story(db, config, key):
    text = f"The telescope discovered {key}."
    save_publication(
        db, Publication("news", key, text, NOW, f"https://example.org/{key}")
    )
    (pending,) = pending_publications(db, limit=1)
    assert save_processing_result(
        db,
        pending,
        Story(key, text, "", 0, 1),
        contribution="original",
        record_update=True,
        announcement=text,
    )
    assert select_stories(db, config, client=None, limit=10) == 1


class Sender:
    def __init__(self):
        self.messages = []

    def send(self, destination, html):
        self.messages.append((destination, html))
        return len(self.messages)


@pytest.mark.parametrize(
    "schedule", ["\n[export.schedule]\n", "\n[export.schedule]\ninterval_hours = 1\n"]
)
def test_explicit_schedule_defaults_to_one_hour(tmp_path, schedule):
    config = load(tmp_path, schedule)
    assert config.export_schedule is not None
    assert config.export_schedule.edition_key(
        NOW
    ) == config.export_schedule.edition_key(NOW + timedelta(minutes=45))
    assert config.export_schedule.edition_key(
        NOW
    ) != config.export_schedule.edition_key(NOW + timedelta(hours=1))


def test_hourly_periods_do_not_repeat_when_local_clock_changes(tmp_path):
    config = load(tmp_path, "\n[export.schedule]\ninterval_hours = 1\n")
    schedule = config.export_schedule
    assert schedule is not None
    before = datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    after = before + timedelta(hours=1)
    assert (
        before.astimezone(ZoneInfo("Europe/Warsaw")).hour
        == after.astimezone(ZoneInfo("Europe/Warsaw")).hour
    )
    assert schedule.edition_key(before) != schedule.edition_key(after)
    assert schedule.edition_key(before) == schedule.edition_key(
        before.astimezone(ZoneInfo("Europe/Warsaw"))
    )


def test_once_per_hour_and_next_news_sent_next_hour(tmp_path):
    config = load(tmp_path, "\n[export.schedule]\ninterval_hours = 1\n")
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://example.org/feed"))
        add_story(db, config, "first")
    sender = Sender()
    assert (
        export_due_digest(
            config, data_dir=tmp_path, clock=lambda: NOW, sender=sender
        ).sent
        == 1
    )
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        add_story(db, config, "second")
    assert (
        export_due_digest(
            config,
            data_dir=tmp_path,
            clock=lambda: NOW + timedelta(minutes=45),
            sender=sender,
        ).sent
        == 0
    )
    assert (
        export_due_digest(
            config,
            data_dir=tmp_path,
            clock=lambda: NOW + timedelta(hours=1),
            sender=sender,
        ).sent
        == 1
    )
    assert len(sender.messages) == 2
    assert "example.org/first" in sender.messages[0][1]
    assert "example.org/second" in sender.messages[1][1]


def test_no_schedule_never_enables_automatic_export(tmp_path):
    config = load(tmp_path, "")
    assert config.export_schedule is None
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://example.org/feed"))
        add_story(db, config, "first")
    sender = Sender()
    assert (
        export_due_digest(
            config, data_dir=tmp_path, clock=lambda: NOW, sender=sender
        ).sent
        == 0
    )
    assert sender.messages == []


@pytest.mark.parametrize("invalid", ["0", "-1", "true", '"1"', "1.5"])
def test_invalid_interval_is_rejected(tmp_path, invalid):
    with pytest.raises(ConfigError, match="export.schedule"):
        load(tmp_path, f"\n[export.schedule]\ninterval_hours = {invalid}\n")


@pytest.mark.parametrize(
    "settings",
    [
        'time = "08:30"',
        'timezone = "Europe/Warsaw"',
        'time = "08:30"\ntimezone = "Europe/Warsaw"',
    ],
)
def test_legacy_daily_settings_are_rejected(tmp_path, settings):
    with pytest.raises(ConfigError, match="export.schedule"):
        load(tmp_path, "\n[export.schedule]\n" + settings + "\n")


@pytest.mark.parametrize("value", ['"unknown"', '"daily"', "true", "1"])
def test_invalid_telegram_mode_is_rejected(tmp_path, value):
    path = tmp_path / "config.toml"
    path.write_text(f"[export.telegram]\nmode = {value}\n")
    with pytest.raises(ConfigError):
        load_config(path)


def test_stream_and_hourly_schedule_are_mutually_exclusive(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("""
        [export.telegram]
        mode = "stream"
        [export.schedule]
        interval_hours = 1
    """)
    with pytest.raises(ConfigError):
        load_config(path)


def test_stream_routes_two_batches_once_across_retry_and_empty_cycle(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("""
        [telegram.folders.news]
        title = "News"
        [sources.news]
        kind = "rss"
        url = "https://example.test/news"
        enabled = false
        processing = "disabled"
        folder = "news"
        [sources.late]
        kind = "rss"
        url = "https://example.test/late"
        enabled = false
        processing = "disabled"
        folder = "news"
        [telegram.folders.news.topics.science]
        keywords = ["telescope"]
        [telegram.folders.news.topics.travel]
        keywords = ["airline"]
        [telegram.folders.news.topics.sport]
        keywords = ["football"]
        [export.telegram]
        mode = "stream"
        [telegram.folders.news.topics.science.telegram]
        channel = -1001234567890
        [telegram.folders.news.topics.travel.telegram]
        channel = -1001234567891
        [telegram.folders.news.topics.sport.telegram]
        channel = -1001234567892
    """)
    config = load_config(path)
    now = datetime(2026, 12, 12, 10, tzinfo=UTC)
    sent = []
    attempts = []

    class Sender:
        def send(self, destination, html):
            attempts.append((destination, html))
            if len(attempts) == 1:
                raise RetryDelivery("Rate limit.", retry_after=90)
            sent.append((destination, html))
            return len(sent)

    def wait(seconds):
        nonlocal now
        now += timedelta(seconds=seconds)

    def cycle():
        return export_due_digest(
            config, data_dir=tmp_path, clock=lambda: now, sender=Sender(), sleep=wait
        )

    def batch(*terms):
        with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
            save_source(db, Source("news", "rss", "https://news.example.org/feed"))
            for key, text in terms:
                save_publication(
                    db,
                    Publication(
                        "news", key, text, now, f"https://news.example.org/{key}"
                    ),
                )
                (item,) = pending_publications(db, limit=1)
                assert save_processing_result(
                    db,
                    item,
                    Story(key, text, "", 0, 1),
                    contribution="original",
                    record_update=True,
                )
            assert select_stories(db, config, client=None, limit=10) == len(terms)

    batch(("first", "The telescope detected a comet."))
    # The export waits as Telegram asks, then sends the same part.
    first = cycle()
    assert (first.sent, first.retried, first.wait) == (1, 0, 90)
    assert attempts[0] in sent
    now += timedelta(minutes=2)
    batch(
        ("second", "A new airline launched."), ("third", "The football season opens.")
    )
    assert cycle().sent == 2
    now += timedelta(minutes=2)
    assert cycle().sent == 0
    assert len(attempts) == 4
    assert len(sent) == 3
    for channel, key in (
        (-1001234567890, "first"),
        (-1001234567891, "second"),
        (-1001234567892, "third"),
    ):
        assert [
            destination
            for destination, html in sent
            if f"https://news.example.org/{key}" in html
        ] == [channel]


def test_stream_export_routes_each_article_once_after_retry(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("""
        [telegram.folders.news]
        title = "News"
        [sources.news]
        kind = "rss"
        url = "https://example.test/news"
        enabled = false
        processing = "disabled"
        folder = "news"
        [sources.late]
        kind = "rss"
        url = "https://example.test/late"
        enabled = false
        processing = "disabled"
        folder = "news"
        [telegram.folders.news.topics.tech]
        keywords = ["engine"]
        [telegram.folders.news.topics.games]
        keywords = ["console"]
        [export.telegram]
        mode = "stream"
        [telegram.folders.news.topics.tech.telegram]
        channel = -1001234567890
        [telegram.folders.news.topics.games.telegram]
        channel = -1001234567891
    """)
    config = load_config(path)
    now = datetime(2026, 12, 12, tzinfo=UTC)
    texts = [
        "Unreal Engine received new tools.",
        "The search engine supports more languages.",
        "В Unreal Engine добавили редактор.",
        "Unreal Engine targets another console.",
    ]
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed"))
        for index, text in enumerate(texts):
            key = str(index)
            save_publication(
                db,
                Publication("news", key, text, now, f"https://news.example.org/{key}"),
            )
            (item,) = pending_publications(db, limit=1)
            assert save_processing_result(
                db,
                item,
                Story(key, text, "", 0, 1),
                contribution="original",
                record_update=True,
            )
        assert select_stories(db, config, client=None, limit=10) == 4

    attempts = []

    class Sender:
        def send(self, destination, html):
            attempts.append((destination, html))
            if len(attempts) == 1:
                raise RetryDelivery("Retry", retry_after=60)
            return len(attempts)

    for _ in range(3):
        # The clock stands still while waiting, so the part goes next run.
        export_due_digest(
            config,
            data_dir=tmp_path,
            clock=lambda now=now: now,
            sender=Sender(),
            sleep=lambda seconds: None,
        )
        now += timedelta(minutes=2)
    sent = attempts[1:]
    assert attempts[0] in sent
    for index, text in enumerate(texts):
        assert [d for d, html in sent if text in html] == [
            -1001234567891 if index == 3 else -1001234567890
        ]
        assert (
            sum(html.count(f"https://news.example.org/{index}") for _, html in sent)
            == 1
        )
    assert len(sent) == 2
