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

        def add_event_handler(self, handler, builder):
            raise AssertionError("Cannot register handlers for an unresolved channel")

        async def get_messages(self, channel, *, limit, min_id, reverse, offset_id=0):
            raise AssertionError("Cannot read history for an unresolved channel")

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


def test_locked_telegram_fetch_status_retries_without_stopping_other_channels(
    tmp_path, monkeypatch, capsys, caplog
):
    import asyncio

    from telethon.tl.types import Channel, ChatPhotoEmpty

    from gleanerd.config import TelegramHistory
    from gleanerd.sources.telegram import watch_channel
    from gleanerd.storage import source_health

    async def simulate(db, writer):
        retry_started = asyncio.Event()
        allow_retry = asyncio.Event()
        date = datetime(2026, 12, 10, tzinfo=UTC)
        requests = []
        handlers = []
        reconciliations = []

        class FakeClient:
            async def get_entity(self, reference):
                requests.append(reference)
                channel_id, title = (
                    (1234, "Flaky fixture")
                    if reference == "@flaky_channel"
                    else (5678, "Healthy fixture")
                )
                return Channel(
                    channel_id, title, ChatPhotoEmpty(), date, broadcast=True
                )

            def add_event_handler(self, handler, builder):
                handlers.append(handler)

            async def get_messages(
                self, channel, *, limit, min_id, reverse, offset_id=0
            ):
                raise AssertionError(
                    "The history reconciliation is replaced by the fixture"
                )

        async def reconcile(client, db, source_id, channel, **kwargs):
            reconciliations.append(source_id)
            if source_id == "flaky" and reconciliations.count(source_id) == 1:
                # The history import succeeded but a concurrent writer acquired
                # the database before record_fetch_success began its transaction.
                writer.execute("BEGIN IMMEDIATE")
            return 0

        async def hold_retry(seconds):
            assert 0 < seconds <= 5
            writer.execute("ROLLBACK")
            retry_started.set()
            await allow_retry.wait()

        monkeypatch.setattr("gleanerd.sources.telegram.reconcile_history", reconcile)
        monkeypatch.setattr("gleanerd.sources.telegram.sleep", hold_retry)
        client = FakeClient()
        claimed = set()
        delay = timedelta(minutes=5)
        async with asyncio.TaskGroup() as group:
            flaky = group.create_task(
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
            await retry_started.wait()
            await group.create_task(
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
            assert not flaky.done()
            statuses = {source.id: source for source in source_health(db)}
            assert statuses["flaky"].last_successful_fetch is None
            assert statuses["healthy"].last_successful_fetch is not None
            allow_retry.set()

        statuses = {source.id: source for source in source_health(db)}
        assert statuses["flaky"].error is None
        assert statuses["flaky"].last_successful_fetch is not None
        assert requests == ["@flaky_channel", "@healthy_channel"]
        assert len(handlers) == 4  # One new-message and one edit handler per channel.
        assert claimed == {1234, 5678}

    database_path = tmp_path / "test.sqlite3"
    with (
        closing(open_database(database_path)) as db,
        closing(open_database(database_path)) as writer,
    ):
        db.execute("PRAGMA busy_timeout = 0")
        asyncio.run(asyncio.wait_for(simulate(db, writer), timeout=5))

    diagnostics = capsys.readouterr().err + caplog.text
    assert "Flaky fixture" in diagnostics
    assert "1234" in diagnostics
    assert "database is locked" in diagnostics


def test_telegram_wait_survives_locked_failure_status(tmp_path, monkeypatch):
    import asyncio

    from telethon.errors import FloodWaitError
    from telethon.tl.types import Channel, ChatPhotoEmpty

    from gleanerd.config import TelegramHistory
    from gleanerd.sources.telegram import watch_channel
    from gleanerd.storage import source_health

    start = datetime(2026, 12, 10, tzinfo=UTC)
    current = start
    requests = []
    waits = []

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz == UTC
            return current

    database_path = tmp_path / "test.sqlite3"
    with (
        closing(open_database(database_path)) as db,
        closing(open_database(database_path)) as writer,
    ):
        db.execute("PRAGMA busy_timeout = 0")

        class FakeClient:
            async def get_entity(self, reference):
                requests.append(current)
                if len(requests) == 1:
                    writer.execute("BEGIN IMMEDIATE")
                    raise FloodWaitError(request=None, capture=17)
                return Channel(1234, "Fixture", ChatPhotoEmpty(), start, broadcast=True)

            def add_event_handler(self, handler, builder):
                pass

            async def get_messages(
                self, channel, *, limit, min_id, reverse, offset_id=0
            ):
                return []

        async def advance(seconds):
            nonlocal current
            waits.append(seconds)
            if writer.in_transaction:
                writer.execute("ROLLBACK")
            else:
                (status,) = source_health(db)
                assert status.id == "busy"
                assert status.retry_at == start + timedelta(seconds=17)
                assert status.error and "17 s" in status.error
            current += timedelta(seconds=seconds)

        monkeypatch.setattr("gleanerd.sources.telegram.datetime", Clock)
        monkeypatch.setattr("gleanerd.sources.telegram.sleep", advance)
        asyncio.run(
            asyncio.wait_for(
                watch_channel(
                    FakeClient(),
                    db,
                    "busy",
                    "@busy_channel",
                    set(),
                    set(),
                    timedelta(minutes=5),
                    TelegramHistory(),
                ),
                timeout=5,
            )
        )
        (status,) = source_health(db)
        assert status.last_successful_fetch == start + timedelta(seconds=17)
        assert status.error is None
        assert status.retry_at is None

    assert waits == [5, 12]
    assert requests == [start, start + timedelta(seconds=17)]
