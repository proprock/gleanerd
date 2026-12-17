import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from telethon.errors import FloodWaitError
from telethon.tl.types import Channel, ChatPhotoEmpty, Message, PeerChannel

from gleanerd.storage import (
    Source,
    open_database,
    pending_publications,
    save_publication,
    save_source,
)

_DATE = datetime(2026, 12, 1, tzinfo=UTC)
_CHANNEL = Channel(1234, "Fixture", ChatPhotoEmpty(), _DATE, broadcast=True)


def _post(number, text=None, *, edited_at=None):
    return Message(
        number, PeerChannel(1234), _DATE, text or f"Post {number}", edit_date=edited_at
    )


def test_recovery_reopens_between_pages_and_ignores_live_id_as_cursor(tmp_path):
    from gleanerd.sources.telegram import publication_from_message, reconcile_history
    from gleanerd.storage import read_history_cursor

    path = tmp_path / "test.sqlite3"
    with closing(open_database(path)) as db:
        save_source(db, Source("news", "telegram", "1234", cursor="10"))
        save_source(db, Source("other", "telegram", "9876", cursor="7"))

        class InterruptedClient:
            async def get_messages(self, channel, *, limit, min_id, reverse):
                assert channel is _CHANNEL
                assert limit == 2 and reverse
                if min_id == 10:
                    return [_post(11), _post(12)]
                assert min_id == 12
                live = publication_from_message("news", _CHANNEL, _post(15), _DATE)
                assert live is not None
                save_publication(db, live)
                raise InterruptedError("Stopped between pages")

        with pytest.raises(InterruptedError):
            asyncio.run(
                reconcile_history(
                    InterruptedClient(), db, "news", _CHANNEL, page_size=2
                )
            )
        assert read_history_cursor(db, "news") == 12

    with closing(open_database(path)) as db:
        save_source(db, Source("news", "telegram", "1234"))

        class RecoveredClient:
            async def get_messages(self, channel, *, limit, min_id, reverse):
                assert limit == 2 and reverse
                return [
                    _post(number) for number in range(min_id + 1, min(min_id + 3, 16))
                ]

        assert (
            asyncio.run(
                reconcile_history(RecoveredClient(), db, "news", _CHANNEL, page_size=2)
            )
            == 2
        )
        assert read_history_cursor(db, "news") == 15
        assert read_history_cursor(db, "other") == 7
        rows = pending_publications(db, limit=10)
        assert sorted(int(row.publication.native_id) for row in rows) == [
            11,
            12,
            13,
            14,
            15,
        ]


def test_first_history_import_only_requests_latest_page(tmp_path):
    from gleanerd.sources.telegram import reconcile_history
    from gleanerd.storage import read_history_cursor

    class FixtureClient:
        async def get_messages(self, channel, *, limit, min_id, reverse):
            assert min_id == 0 and not reverse
            assert channel is _CHANNEL
            assert limit == 2
            return [_post(20), _post(19)]

    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("news", "telegram", "1234"))
        assert (
            asyncio.run(
                reconcile_history(FixtureClient(), db, "news", _CHANNEL, page_size=2)
            )
            == 2
        )
        assert read_history_cursor(db, "news") == 20
        assert len(pending_publications(db, limit=10)) == 2


def test_recovery_waits_before_retrying_same_page(tmp_path, monkeypatch):
    from gleanerd.sources.telegram import reconcile_history

    attempts = []

    async def record_wait(seconds):
        attempts.append(("wait", seconds))

    class FixtureClient:
        async def get_messages(self, channel, *, limit, min_id, reverse):
            attempts.append(("page", min_id))
            if len(attempts) == 1:
                raise FloodWaitError(request=None, capture=17)
            return [_post(11)]

    monkeypatch.setattr("gleanerd.sources.telegram.sleep", record_wait)
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("news", "telegram", "1234", cursor="10"))
        assert (
            asyncio.run(
                reconcile_history(FixtureClient(), db, "news", _CHANNEL, page_size=2)
            )
            == 1
        )
        assert attempts == [("page", 10), ("wait", 17), ("page", 10)]


def test_history_does_not_replace_a_newer_live_edit(tmp_path):
    from gleanerd.sources.telegram import publication_from_message, reconcile_history

    class FixtureClient:
        async def get_messages(self, channel, *, limit, min_id, reverse):
            assert min_id == 0 and not reverse
            return [_post(11, "Earlier caption")]

    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("news", "telegram", "1234"))
        edit = _post(11, "Live edit", edited_at=_DATE + timedelta(minutes=5))
        publication = publication_from_message("news", _CHANNEL, edit, _DATE)
        assert publication is not None
        save_publication(db, publication)

        assert (
            asyncio.run(reconcile_history(FixtureClient(), db, "news", _CHANNEL)) == 0
        )
        (stored,) = pending_publications(db, limit=5)
        assert stored.publication.text == "Live edit"


def test_failed_history_page_leaves_saved_cursor_and_rows_unchanged(tmp_path):
    import sqlite3

    from gleanerd.sources.telegram import reconcile_history
    from gleanerd.storage import read_history_cursor

    class FixtureClient:
        async def get_messages(self, channel, *, limit, min_id, reverse):
            return [_post(11), _post(12)]

    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("news", "telegram", "1234", cursor="10"))
        db.execute("""
            CREATE TEMP TRIGGER fail_second_post BEFORE INSERT ON publications
            WHEN NEW.native_id = '12'
            BEGIN SELECT RAISE(ABORT, 'fixture interrupted page'); END
        """)
        with pytest.raises(sqlite3.IntegrityError, match="fixture interrupted page"):
            asyncio.run(reconcile_history(FixtureClient(), db, "news", _CHANNEL))

        assert read_history_cursor(db, "news") == 10
        assert pending_publications(db, limit=10) == []
