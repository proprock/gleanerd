from contextlib import closing
from datetime import UTC, datetime, timedelta

from gleanerd.export.telegram import DigestPart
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

_NOW = datetime(2026, 12, 11, 10, tzinfo=UTC)
_CHANNEL = -1001234567890


def _seed(db, count):
    save_source(db, Source("news", "rss", "https://news.example.org/feed"))
    for number in range(1, count + 1):
        save_publication(db, Publication("news", str(number), f"Story {number}", _NOW))
        (item,) = pending_publications(db, limit=1)
        story = Story(str(number), f"Story {number}", "science", 1, 1)
        assert save_processing_result(
            db, item, story, contribution="original", record_update=True
        )


def _parts(count):
    return [
        DigestPart("science", _CHANNEL, f"Part {number}", 6, ((str(number), 1),))
        for number in range(1, count + 1)
    ]


def test_captioned_album_is_staged_with_its_article_and_confirms_once(tmp_path):
    from gleanerd.export.delivery import (
        dispatch_pending,
        edition_deliveries,
        stage_edition,
        with_attachments,
    )

    media = {("1", 1): (-1000000001234, (11, 12))}
    calls = []

    class FakeSender:
        def send(self, destination, html):
            raise AssertionError("A captioned album must not send separate text.")

        def send_captioned_media(self, destination, peer, ids, html):
            calls.append((destination, peer, ids, html))
            return (801, 802)

    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        _seed(db, 2)
        parts = with_attachments(media, _parts(2)[:1], captions=True)
        assert len(parts) == 1
        assert parts[0].updates == (("1", 1),)
        assert stage_edition(db, "fixture", parts, now=_NOW)
        assert tuple(
            db.execute(
                "SELECT delivery_key, parent_key FROM delivery_albums"
            ).fetchone()
        ) == ("fixture/1", "fixture/1")
        outcome = dispatch_pending(db, FakeSender(), clock=lambda: _NOW)
        assert outcome.sent == 1
        assert outcome.rejected == outcome.uncertain == 0
        assert edition_deliveries(db, "fixture")[0].message_id == 801
        assert db.execute(
            "SELECT shown_at FROM story_updates WHERE story_id='1'"
        ).fetchone()[0]
        assert calls == [(_CHANNEL, -1000000001234, (11, 12), "Part 1")]


def test_rejected_captioned_media_falls_back_to_confirmed_text(tmp_path):
    from gleanerd.export.delivery import (
        dispatch_pending,
        edition_deliveries,
        stage_edition,
        with_attachments,
    )
    from gleanerd.export.telegram import RejectDelivery

    calls = []

    class FakeSender:
        def send(self, destination, html):
            calls.append((destination, html))
            return 801

        def send_captioned_media(self, destination, peer, ids, html):
            raise RejectDelivery("Private filename")

    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        _seed(db, 1)
        parts = with_attachments(
            {("1", 1): (-1000000001234, (11,))}, _parts(1), captions=True
        )
        assert stage_edition(db, "fixture", parts, now=_NOW)
        outcome = dispatch_pending(db, FakeSender(), clock=lambda: _NOW)
        assert outcome.sent == outcome.rejected == 1
        assert calls == [(_CHANNEL, "Part 1")]
        (delivery,) = edition_deliveries(db, "fixture")
        assert delivery.status == "sent"
        assert delivery.message_id == 801
        assert delivery.error and "Private filename" not in delivery.error


def test_partial_captioned_album_confirmation_does_not_send_text(tmp_path):
    from gleanerd.export.delivery import (
        dispatch_pending,
        edition_deliveries,
        stage_edition,
        with_attachments,
    )

    class FakeSender:
        def send(self, destination, html):
            raise AssertionError("Partial confirmation must not cause another send.")

        def send_captioned_media(self, destination, peer, ids, html):
            return (801,)

    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        _seed(db, 1)
        parts = with_attachments(
            {("1", 1): (-1000000001234, (11, 12))}, _parts(1), captions=True
        )
        assert stage_edition(db, "fixture", parts, now=_NOW)
        outcome = dispatch_pending(db, FakeSender(), clock=lambda: _NOW)
        assert outcome.uncertain == 1
        assert outcome.sent == outcome.rejected == 0
        assert edition_deliveries(db, "fixture")[0].status == "uncertain"
        assert db.execute("SELECT shown_at FROM story_updates").fetchone()[0] is None


def test_restart_persists_parts_and_never_resends_sent_or_uncertain(tmp_path):
    from gleanerd.export.delivery import (
        dispatch_pending,
        edition_deliveries,
        stage_edition,
    )
    from gleanerd.export.telegram import RetryDelivery, UncertainDelivery

    path = tmp_path / "test.sqlite3"
    attempts = []
    failed = True

    class FakeSender:
        def send(self, destination, html):
            assert destination == _CHANNEL
            attempts.append(html)
            if html == "Part 2" and failed:
                raise RetryDelivery("Telegram rate limit.", retry_after=90)
            if html == "Part 3":
                raise UncertainDelivery("The response was lost.")
            return 500 + len(attempts)

    with closing(open_database(path)) as db:
        _seed(db, 3)
        assert stage_edition(db, "fixture", _parts(3), now=_NOW)
        assert dispatch_pending(db, FakeSender(), clock=lambda: _NOW, limit=1).sent == 1

    with closing(open_database(path)) as db:
        outcome = dispatch_pending(db, FakeSender(), clock=lambda: _NOW)
        assert outcome.retried == 1
        assert attempts == ["Part 1", "Part 2"]
        assert (
            dispatch_pending(
                db, FakeSender(), clock=lambda: _NOW + timedelta(seconds=89)
            ).sent
            == 0
        )

    failed = False
    with closing(open_database(path)) as db:
        outcome = dispatch_pending(
            db, FakeSender(), clock=lambda: _NOW + timedelta(seconds=90)
        )
        assert outcome.sent == outcome.uncertain == 1
        assert [part.status for part in edition_deliveries(db, "fixture")] == [
            "sent",
            "sent",
            "uncertain",
        ]
        assert [part.message_id for part in edition_deliveries(db, "fixture")] == [
            501,
            503,
            None,
        ]
        assert not stage_edition(db, "fixture", _parts(3), now=_NOW)
        assert (
            dispatch_pending(
                db, FakeSender(), clock=lambda: _NOW + timedelta(days=1)
            ).sent
            == 0
        )
    assert attempts == ["Part 1", "Part 2", "Part 2", "Part 3"]


def test_in_flight_part_recovered_as_uncertain_without_sending_again(tmp_path):
    import pytest

    from gleanerd.export.delivery import (
        dispatch_pending,
        edition_deliveries,
        recover_inflight,
        stage_edition,
    )

    class InterruptedSender:
        def send(self, destination, html):
            raise KeyboardInterrupt

    path = tmp_path / "test.sqlite3"
    with closing(open_database(path)) as db:
        _seed(db, 1)
        stage_edition(db, "fixture", _parts(1), now=_NOW)
        with pytest.raises(KeyboardInterrupt):
            dispatch_pending(db, InterruptedSender(), clock=lambda: _NOW)

    with closing(open_database(path)) as db:
        assert recover_inflight(db) == 1
        assert dispatch_pending(db, InterruptedSender(), clock=lambda: _NOW).sent == 0
        assert edition_deliveries(db, "fixture")[0].status == "uncertain"


def test_bot_api_send_uses_fixed_https_endpoint_and_validates_rejections(monkeypatch):
    import json
    from types import SimpleNamespace

    import pytest

    from gleanerd.export.bot import BotSender
    from gleanerd.export.telegram import (
        RejectDelivery,
        RetryDelivery,
        UncertainDelivery,
    )

    token = "123:synthetic"
    sender = BotSender(token)
    status = 200
    reply = {"ok": True, "result": {"message_id": 41}}
    events = []

    class Connection:
        def __init__(self, host, *, timeout):
            assert host == "api.telegram.org" and timeout > 0

        def connect(self):
            events.append("connect")

        def request(self, method, path, *, body, headers):
            assert method == "POST"
            assert path == f"/bot{token}/sendMessage"
            assert json.loads(body) == {
                "chat_id": _CHANNEL,
                "text": "Test &amp;",
                "parse_mode": "HTML",
                "link_preview_options": {"is_disabled": True},
            }
            events.append("request")

        def getresponse(self):
            if status == 0:
                raise TimeoutError(token)
            return SimpleNamespace(
                status=status, read=lambda _limit: json.dumps(reply).encode()
            )

        def close(self):
            events.append("close")

    monkeypatch.setattr("gleanerd.export.bot.HTTPSConnection", Connection)
    assert sender.send(_CHANNEL, "Test &amp;") == 41

    status, reply = (
        429,
        {"ok": False, "error_code": 429, "parameters": {"retry_after": 73}},
    )
    with pytest.raises(RetryDelivery) as errored:
        sender.send(_CHANNEL, "Test &amp;")
    assert errored.value.retry_after == 73

    status, reply = 403, {"ok": False, "error_code": 403, "description": token}
    with pytest.raises(RejectDelivery) as errored:
        sender.send(_CHANNEL, "Test &amp;")
    assert token not in str(errored.value)

    status = 0
    with pytest.raises(UncertainDelivery) as errored:
        sender.send(_CHANNEL, "Test &amp;")
    assert token not in str(errored.value)
    assert events == ["connect", "request", "close"] * 4


def test_permanent_rejection_is_terminal_and_does_not_mark_story_shown(tmp_path):
    from gleanerd.export.delivery import (
        dispatch_pending,
        edition_deliveries,
        stage_edition,
    )
    from gleanerd.export.telegram import RejectDelivery
    from gleanerd.storage import eligible_story_updates

    attempts = []

    class RejectingSender:
        def send(self, destination, html):
            attempts.append(html)
            raise RejectDelivery("Telegram rejected the message (HTTP 403).")

    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        _seed(db, 1)
        stage_edition(db, "fixture", _parts(1), now=_NOW)
        assert dispatch_pending(db, RejectingSender(), clock=lambda: _NOW).rejected == 1
        assert (
            dispatch_pending(
                db, RejectingSender(), clock=lambda: _NOW + timedelta(days=1)
            ).rejected
            == 0
        )
        assert edition_deliveries(db, "fixture")[0].status == "rejected"
        assert len(eligible_story_updates(db)) == 1
    assert attempts == ["Part 1"]


def test_bot_authentication_error_keeps_parts_pending_for_corrected_token(tmp_path):
    import pytest

    from gleanerd.config import ConfigError
    from gleanerd.export.delivery import (
        dispatch_pending,
        edition_deliveries,
        stage_edition,
    )
    from gleanerd.export.telegram import BotAuthenticationError

    attempts = []

    class Sender:
        def send(self, destination, html):
            attempts.append(html)
            if len(attempts) == 1:
                raise BotAuthenticationError("Check the bot credentials.")
            return len(attempts)

    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        _seed(db, 2)
        stage_edition(db, "fixture", _parts(2), now=_NOW)
        with pytest.raises(ConfigError, match="credentials"):
            dispatch_pending(db, Sender(), clock=lambda: _NOW)
        assert [item.status for item in edition_deliveries(db, "fixture")] == [
            "pending",
            "pending",
        ]
        assert dispatch_pending(db, Sender(), clock=lambda: _NOW).sent == 2
    assert attempts == ["Part 1", "Part 1", "Part 2"]


def test_stale_edition_cannot_reserve_an_already_shown_version(tmp_path):
    from gleanerd.export.delivery import stage_edition
    from gleanerd.storage import mark_story_update_shown

    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        _seed(db, 1)
        mark_story_update_shown(db, "1", 1, shown_at=_NOW)
        assert not stage_edition(db, "stale", _parts(1), now=_NOW)
        assert db.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0] == 0
