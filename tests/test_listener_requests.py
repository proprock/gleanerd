import asyncio
import threading
from contextlib import closing
from typing import cast

import pytest
from telethon import TelegramClient

from gleanerd.export.mtproto import open_mtproto_sender, share_listener_client
from gleanerd.listener_requests import (
    ListenerBusyError,
    RequestOutcome,
    fail_stale_requests,
    listener_lock,
    listener_running,
    run_pending_request,
    submit_request,
    wait_for_request,
)
from gleanerd.storage import open_database


def test_the_lock_marks_a_running_listener_and_refuses_a_second(tmp_path):
    assert not listener_running(tmp_path)
    with listener_lock(tmp_path):
        assert listener_running(tmp_path)
        with pytest.raises(ListenerBusyError), listener_lock(tmp_path):
            pass
    assert not listener_running(tmp_path)


def test_the_listener_runs_a_handed_request_and_the_command_gets_its_outcome(
    tmp_path,
):
    database = tmp_path / "gleanerd.sqlite3"
    with closing(open_database(database)) as db:
        request = submit_request(db, "send_digest", {"part": 1})
    seen = []

    def handler(command, arguments):
        seen.append((command, arguments))
        return RequestOutcome(0, "Telegram parts sent 3.")

    assert run_pending_request(database, handler)
    assert not run_pending_request(database, handler)
    assert seen == [("send_digest", {"part": 1})]
    assert wait_for_request(database, request, alive=lambda: True) == RequestOutcome(
        0, "Telegram parts sent 3."
    )


def test_a_failing_request_is_reported_and_the_next_one_still_runs(tmp_path):
    database = tmp_path / "gleanerd.sqlite3"
    with closing(open_database(database)) as db:
        first = submit_request(db, "send_digest", {})
        second = submit_request(db, "sync_reactions", {})

    def handler(command, arguments):
        if command == "send_digest":
            raise OSError("network down")
        return RequestOutcome(0, "ok")

    assert run_pending_request(database, handler)
    assert run_pending_request(database, handler)
    failed = wait_for_request(database, first, alive=lambda: True)
    assert failed.exit_code == 1 and "network down" in failed.output
    assert wait_for_request(database, second, alive=lambda: True).exit_code == 0


def test_a_command_stops_waiting_when_the_listener_stops(tmp_path):
    database = tmp_path / "gleanerd.sqlite3"
    with closing(open_database(database)) as db:
        request = submit_request(db, "send_digest", {})

    outcome = wait_for_request(database, request, alive=lambda: False, poll=0)

    assert outcome.exit_code == 1 and "stopped" in outcome.output
    assert not run_pending_request(database, lambda *_: RequestOutcome(0, ""))


def test_a_request_left_running_by_a_stopped_listener_fails(tmp_path):
    database = tmp_path / "gleanerd.sqlite3"
    with closing(open_database(database)) as db:
        request = submit_request(db, "send_digest", {})
        db.execute("UPDATE telegram_requests SET status = 'running'")
        fail_stale_requests(db)

    assert wait_for_request(database, request, alive=lambda: True).exit_code == 1


def test_an_export_thread_sends_through_the_listeners_own_client(tmp_path):
    from telethon.tl.types import Message, PeerChannel

    calls = []

    class Client:
        async def get_entity(self, peer):
            calls.append(("entity", threading.current_thread().name))
            from datetime import UTC, datetime

            from telethon.tl.types import Channel, ChatPhotoEmpty

            return Channel(
                5, "Out", ChatPhotoEmpty(), datetime.now(UTC), broadcast=True
            )

        async def send_message(self, channel, html, **kwargs):
            calls.append(("send", threading.current_thread().name))
            return Message(42, PeerChannel(5), None, html)

    async def listener():
        loop = asyncio.get_running_loop()
        with share_listener_client(cast(TelegramClient, Client()), loop):

            def export():
                # No session file exists: only the shared client can serve this.
                with open_mtproto_sender(tmp_path, (-1000000000005,)) as sender:
                    return sender.send(-1000000000005, "News")

            return await asyncio.to_thread(export)

    assert asyncio.run(listener()) == 42
    assert [kind for kind, _ in calls] == ["entity", "send"]
    assert {thread for _, thread in calls} == {threading.main_thread().name}


def test_send_digest_hands_over_to_a_running_listener(tmp_path, monkeypatch, capsys):
    from gleanerd import app

    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / ".local"
    data_dir.mkdir()
    database = data_dir / "gleanerd.sqlite3"
    open_database(database).close()
    config = tmp_path / "config.toml"
    config.write_text("")
    monkeypatch.setattr(
        app, "export_digest", lambda *a, **k: pytest.fail("ran outside the listener")
    )
    done = threading.Event()

    def listener():
        while not done.is_set():
            run_pending_request(
                database,
                lambda command, arguments: RequestOutcome(0, f"{command} by listener"),
            )

    with listener_lock(data_dir):
        worker = threading.Thread(target=listener)
        worker.start()
        try:
            assert app.main(["--config", str(config), "--send-digest"]) == 0
        finally:
            done.set()
            worker.join()

    assert capsys.readouterr().out.strip() == "send_digest by listener"
