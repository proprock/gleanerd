"""Hourly scheduling does not enable automatic delivery by itself."""

from contextlib import closing
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from gleanerd.app import export_due_digest
from gleanerd.config import ConfigError, load_config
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

NOW = datetime(2026, 12, 1, 12, 10, tzinfo=UTC)
BASE_CONFIG = """
[sources.news]
processing = "local"
[topics.science]
terms = ["telescope"]
[export.telegram.channels]
science = -1001234567890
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
