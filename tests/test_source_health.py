import io
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from requests import ConnectionError, Response
from requests.adapters import HTTPAdapter

from gleanerd.app import main, run_cycle
from gleanerd.config import Config
from gleanerd.storage import open_database, pending_publications

_FEED = (Path(__file__).parent / "fixtures" / "example.rss").read_bytes()
_FLAKY = "https://flaky.example.org/feed.xml?token=synthetic-secret"
_HEALTHY = "https://healthy.example.org/feed.xml"


def test_failed_feed_preserves_health_and_does_not_stop_healthy_feed_or_queue(
    tmp_path, monkeypatch, capsys
):
    from gleanerd.app import operator_status

    current = datetime(2026, 12, 10, 10, tzinfo=UTC)
    failed = False
    version = b"1"
    attempted = []
    queued = []

    def send(adapter, request, **kwargs):
        attempted.append(request.url)
        if request.url == _FLAKY and failed:
            raise ConnectionError("Synthetic outage")
        response = Response()
        response.status_code = 200
        response.url = request.url
        response.headers["Content-Type"] = "application/rss+xml"
        response.raw = io.BytesIO(_FEED.replace(b"rss-42", b"rss-" + version))
        return response

    def process_pending(db):
        queued.append(len(pending_publications(db, limit=100)))

    monkeypatch.setattr(HTTPAdapter, "send", send)
    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / ".local"
    config = Config(
        sources={
            "flaky": {"kind": "rss", "url": _FLAKY},
            "healthy": {"kind": "rss", "url": _HEALTHY},
        }
    )

    def run():
        return run_cycle(
            config,
            data_dir=data_dir,
            clock=lambda: current,
            process_pending=process_pending,
        )

    assert run().received == 2
    first_success = current
    current += timedelta(minutes=1)
    version = b"2"
    failed = True

    assert run().received == 1
    status = {source.id: source for source in operator_status(data_dir)}
    assert status["flaky"].last_successful_fetch == first_success
    assert status["flaky"].error
    assert status["flaky"].retry_at == current + timedelta(minutes=5)
    assert status["healthy"].last_successful_fetch == current
    assert status["healthy"].error is None
    assert queued == [2, 3]

    config_path = tmp_path / "empty.toml"
    config_path.touch()
    assert main(["--config", str(config_path), "--status"]) == 0
    report = capsys.readouterr().out
    assert "Pending publications: 3" in report
    assert "flaky" in report and "retry" in report
    assert "synthetic-secret" not in report

    attempted.clear()
    failed = False
    current += timedelta(minutes=4)
    assert run().received == 0
    assert attempted == [_HEALTHY]

    current += timedelta(minutes=1)
    assert run().received == 1
    recovered = {source.id: source for source in operator_status(data_dir)}["flaky"]
    assert recovered.last_successful_fetch == current
    assert recovered.error is None
    assert recovered.retry_at is None
    with closing(open_database(data_dir / "gleanerd.sqlite3")) as db:
        assert len(pending_publications(db, limit=100)) == 4


def test_unavailable_telegram_channel_retries_without_blocking_healthy_channel(
    tmp_path, monkeypatch
):
    import asyncio

    from telethon.tl.types import Channel, ChatPhotoEmpty

    from gleanerd.config import TelegramHistory
    from gleanerd.sources.telegram import watch_channel
    from gleanerd.storage import source_health

    async def simulate(db):
        healthy = asyncio.Event()
        allowed_retry = asyncio.Event()
        first_failure = asyncio.Event()
        date = datetime(2026, 12, 10, tzinfo=UTC)
        requests = []

        class FakeClient:
            async def get_entity(self, reference):
                requests.append(reference)
                if reference == "@flaky_channel" and requests.count(reference) == 1:
                    raise ValueError("Synthetic resolution failure")
                channel_id = 1234 if reference == "@flaky_channel" else 5678
                return Channel(
                    channel_id, "Fixture", ChatPhotoEmpty(), date, broadcast=True
                )

            def add_event_handler(self, handler, builder):
                pass

            async def get_messages(
                self, channel, *, limit, min_id, reverse, offset_id=0
            ):
                if channel.id == 5678:
                    healthy.set()
                return []

        async def hold_retry(seconds):
            assert 0 < seconds <= 300
            first_failure.set()
            await allowed_retry.wait()

        monkeypatch.setattr("gleanerd.sources.telegram.sleep", hold_retry)
        client = FakeClient()
        claimed = set()
        delay = timedelta(minutes=5)
        async with asyncio.TaskGroup() as group:
            group.create_task(
                watch_channel(
                    client,
                    db,
                    "flaky",
                    "@flaky_channel",
                    set(),
                    claimed,
                    delay,
                    TelegramHistory(),
                )
            )
            group.create_task(
                watch_channel(
                    client,
                    db,
                    "healthy",
                    "@healthy_channel",
                    set(),
                    claimed,
                    delay,
                    TelegramHistory(),
                )
            )
            await first_failure.wait()
            await healthy.wait()
            statuses = {source.id: source for source in source_health(db)}
            assert statuses["flaky"].error
            assert statuses["flaky"].last_successful_fetch is None
            assert statuses["healthy"].last_successful_fetch
            allowed_retry.set()

        statuses = {source.id: source for source in source_health(db)}
        assert statuses["flaky"].error is None
        assert statuses["flaky"].last_successful_fetch
        assert requests.count("@flaky_channel") == 2

    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        asyncio.run(asyncio.wait_for(simulate(db), timeout=5))


def test_a_telegram_wait_on_a_source_is_honored_exactly(tmp_path, monkeypatch):
    import asyncio

    from telethon.errors import FloodWaitError

    from gleanerd.config import TelegramHistory
    from gleanerd.sources.telegram import watch_channel

    waits = []

    class FakeClient:
        async def get_entity(self, reference):
            raise FloodWaitError(request=None, capture=17)

    async def record_wait(seconds):
        waits.append(seconds)
        raise asyncio.CancelledError

    monkeypatch.setattr("gleanerd.sources.telegram.sleep", record_wait)
    with (
        closing(open_database(tmp_path / "test.sqlite3")) as db,
        pytest.raises(asyncio.CancelledError),
    ):
        asyncio.run(
            watch_channel(
                FakeClient(),
                db,
                "busy",
                "@busy_channel",
                set(),
                set(),
                timedelta(minutes=5),
                TelegramHistory(),
            )
        )

    (seconds,) = waits
    assert 16 < seconds <= 17
