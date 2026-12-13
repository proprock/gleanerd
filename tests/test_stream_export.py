from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest

from gleanerd.app import export_due_digest
from gleanerd.config import ConfigError, load_config
from gleanerd.export.telegram import RetryDelivery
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


@pytest.mark.parametrize("value", ['"unknown"', "true", "1"])
def test_invalid_telegram_mode_is_rejected(tmp_path, value):
    path = tmp_path / "config.toml"
    path.write_text(f"[export.telegram]\nmode = {value}\n")
    with pytest.raises(ConfigError):
        load_config(path)


def test_stream_and_daily_schedule_are_mutually_exclusive(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("""
        [export.telegram]
        mode = "stream"
        [export.schedule]
        time = "08:30"
        timezone = "Europe/Warsaw"
    """)
    with pytest.raises(ConfigError):
        load_config(path)


def test_stream_routes_two_batches_once_across_retry_and_empty_cycle(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("""
        [topics.science]
        terms = ["telescope"]
        [topics.travel]
        terms = ["airline"]
        [topics.sport]
        terms = ["football"]
        [export.telegram]
        mode = "stream"
        [export.telegram.channels]
        science = -1001234567890
        travel = -1001234567891
        sport = -1001234567892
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

    def cycle():
        return export_due_digest(
            config, data_dir=tmp_path, clock=lambda: now, sender=Sender()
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
    assert cycle().retried == 1
    now += timedelta(minutes=2)
    batch(
        ("second", "A new airline launched."), ("third", "The football season opens.")
    )
    assert cycle().sent == 3
    assert attempts[0] in sent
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


@pytest.mark.parametrize(
    "setting", ["", "group_articles = false", "group_articles = true"]
)
def test_grouping_preserves_articles_and_retry(tmp_path, setting):
    path = tmp_path / "config.toml"
    path.write_text(f"""
        [topics.tech]
        terms = ["engine"]
        [topics.games]
        terms = ["console"]
        priority = 10
        [export.telegram]
        mode = "stream"
        {setting}
        [export.telegram.channels]
        tech = -1001234567890
        games = -1001234567891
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
        export_due_digest(
            config, data_dir=tmp_path, clock=lambda now=now: now, sender=Sender()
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
    groups = [html for _, html in sent if "• " in html]
    if setting.endswith("true"):
        (pair,) = groups
        assert (
            pair.count("• ") == 2
            and texts[0] in pair
            and texts[2] in pair
            and texts[1] not in pair
        )
    else:
        assert not groups
        assert len(sent) == 2


def test_invalid_group_articles_is_rejected(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[export.telegram]\ngroup_articles = "false"\n')
    with pytest.raises(ConfigError):
        load_config(path)
