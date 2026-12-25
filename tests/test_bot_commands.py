import asyncio
import json
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from sqlite3 import Connection
from types import SimpleNamespace
from typing import cast

import pytest
from telethon import TelegramClient
from telethon.errors import FloodWaitError

from gleanerd.config import Config
from gleanerd.export.bot import BotCommand, BotSender, ButtonPress
from gleanerd.export.commands import (
    HELP_TEXT,
    MENU,
    OwnerCommands,
    channel_stocks,
    count_in_telegram,
    read_logs,
    render_info,
    render_reactions,
    render_status,
)
from gleanerd.export.telegram import RejectDelivery
from gleanerd.publications import Publication
from gleanerd.reactions import last_reaction_check, reaction_counts
from gleanerd.sources.telegram_read import serve_read_button
from gleanerd.storage import (
    Source,
    Story,
    open_database,
    pending_publications,
    save_processing_result,
    save_publication,
    save_source,
)

_NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
_TOKEN = "123:fixture"
_POLITICS, _SOCIETY, _SPAM = -1001, -1002, -1003
_CONFIG = Config(
    destinations={
        "politics.politics": _POLITICS,
        "politics.society": _SOCIETY,
        "trash": _SPAM,
    },
    managed_topics={
        "politics.politics": "Политота.Политика",
        "politics.society": "Политота.Общество",
        "trash": "SPAM",
    },
)


@pytest.fixture
def db(tmp_path):
    with closing(open_database(tmp_path / "commands.db")) as db:
        yield db


def _send(db, destination, edition, ids, *, read=False, deleted=False, summary=None):
    db.execute(
        "INSERT OR IGNORE INTO delivery_editions VALUES (?, ?)",
        (edition, _NOW.isoformat()),
    )
    part = db.execute(
        "SELECT count(*) FROM deliveries WHERE edition_key = ?", (edition,)
    ).fetchone()[0]
    db.execute(
        """INSERT INTO deliveries (destination, delivery_key, payload, status,
            message_id, message_ids, edition_key, part_number)
        VALUES (?, ?, '', 'sent', ?, ?, ?, ?)""",
        (
            str(destination),
            f"{edition}-{destination}-{part}",
            ids[0],
            json.dumps(ids),
            edition,
            part,
        ),
    )
    if read or deleted or summary:
        db.execute(
            """INSERT INTO channel_exports (destination, export_key, finished_at,
                summary_status, summary_message_id, read_at, deleted_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                str(destination),
                edition,
                _NOW.isoformat(),
                "sent" if summary else "disabled",
                summary,
                _NOW.isoformat() if read else None,
                _NOW.isoformat() if deleted else None,
            ),
        )


def test_stock_counts_unread_messages_and_batches_per_channel(db):
    _send(db, _POLITICS, "e1", [1, 2, 3])
    _send(db, _POLITICS, "e1", [4, 5])
    _send(db, _POLITICS, "e2", [6, 7], summary=8)
    _send(db, _POLITICS, "old-read", [90, 91], read=True)
    _send(db, _POLITICS, "old-deleted", [92], deleted=True)
    _send(db, _SOCIETY, "e1", [10])

    stocks = channel_stocks(db, [_POLITICS, _SOCIETY, _SPAM])

    assert stocks[_POLITICS].message_ids == (1, 2, 3, 4, 5, 6, 7, 8)
    assert stocks[_POLITICS].batches == 2
    assert (stocks[_SOCIETY].message_ids, stocks[_SOCIETY].batches) == ((10,), 1)
    assert stocks[_SPAM].message_ids == () and stocks[_SPAM].batches == 0


def test_info_lists_channels_by_messages_with_trash_last_in_columns(db):
    _send(db, _SOCIETY, "e1", list(range(100, 112)))
    _send(db, _POLITICS, "e1", list(range(1, 4)))
    _send(db, _POLITICS, "e2", [4])
    _send(db, _SPAM, "e1", list(range(200, 230)))

    stocks = channel_stocks(db, [_POLITICS, _SOCIETY, _SPAM])
    live = {destination: len(item.message_ids) for destination, item in stocks.items()}

    text = render_info(_CONFIG, stocks, live)

    lines = text.removeprefix("<pre>").split("</pre>")[0].splitlines()
    assert lines == [
        "Политота.Общество  12 (1)",
        "Политота.Политика   4 (2)",
        "SPAM               30 (1)",
        "",
        "Total              46 (4)",
    ]


def test_info_marks_a_channel_whose_telegram_count_differs(db):
    _send(db, _POLITICS, "e1", [1, 2, 3])
    _send(db, _SOCIETY, "e1", [10])
    stocks = channel_stocks(db, [_POLITICS, _SOCIETY])

    text = render_info(_CONFIG, stocks, {_POLITICS: 2, _SOCIETY: 1})

    assert "Политота.Политика  3 (1)  ⚠ Telegram: 2" in text
    assert "Политота.Общество  1 (1)\n" in text
    assert "DB only" not in text


class _Reader:
    """The dialog list reports ``unread`` per channel; ``held`` is each channel's total."""

    def __init__(
        self, unread=None, held=None, flood_on=None, flood_seconds=30, read=None
    ):
        self.unread = unread or {}
        self.read = read or {}
        self.held = held or {}
        self.flood_on = flood_on
        self.flood_seconds = flood_seconds
        self.floods = None
        self.dialog_requests = 0
        self.held_requests = []

    async def iter_dialogs(self):
        self.dialog_requests += 1
        yield SimpleNamespace(id=-1009, unread_count=77)
        for destination, count in self.unread.items():
            yield SimpleNamespace(
                id=destination,
                unread_count=count,
                dialog=SimpleNamespace(read_inbox_max_id=self.read.get(destination)),
            )

    async def get_input_entity(self, destination):
        return destination

    async def get_messages(self, channel, *, limit):
        assert limit == 0
        if channel == self.flood_on and self.floods != 0:
            if self.floods is not None:
                self.floods -= 1
            raise FloodWaitError(None, self.flood_seconds)
        self.held_requests.append(channel)
        return SimpleNamespace(total=self.held[channel])


async def _no_sleep(_):
    return None


def test_unread_counts_come_from_the_dialog_list_without_asking_each_channel(db):
    _send(db, _POLITICS, "e1", list(range(1, 251)))
    _send(db, _SOCIETY, "e1", [1000, 1001])
    stocks = channel_stocks(db, [_POLITICS, _SOCIETY, _SPAM])
    reader = _Reader(unread={_POLITICS: 248, _SOCIETY: 2, _SPAM: 0})

    live = asyncio.run(count_in_telegram(reader, stocks, sleep=_no_sleep))

    assert live == {_POLITICS: 248, _SOCIETY: 2, _SPAM: 0}
    assert reader.dialog_requests == 1 and reader.held_requests == []


def test_a_zero_or_missing_dialog_count_falls_back_to_the_messages_a_channel_holds(
    db,
):
    _send(db, _POLITICS, "e1", [1, 2, 3])
    _send(db, _SOCIETY, "e1", [10, 11])
    stocks = channel_stocks(db, [_POLITICS, _SOCIETY, _SPAM])
    reader = _Reader(unread={_POLITICS: 0, _SPAM: 0}, held={_POLITICS: 4, _SOCIETY: 2})

    live = asyncio.run(count_in_telegram(reader, stocks, sleep=_no_sleep))

    # The empty trash channel needs no second question.
    assert live == {_POLITICS: 3, _SOCIETY: 1, _SPAM: 0}
    assert reader.held_requests == [_POLITICS, _SOCIETY]


def test_an_unreadable_dialog_list_leaves_every_channel_unchecked(db):
    _send(db, _POLITICS, "e1", [1])
    stocks = channel_stocks(db, [_POLITICS])
    reader = _Reader()

    async def failing():
        raise FloodWaitError(None, 30)
        yield

    reader.iter_dialogs = failing

    live = asyncio.run(count_in_telegram(reader, stocks, sleep=_no_sleep))

    assert live == {_POLITICS: None}


def _log(directory, name, lines):
    (directory / name).write_text("\n".join(lines) + "\n", encoding="utf-8")


def _line(age, level, stage, message="x"):
    stamp = (_NOW - age).astimezone().isoformat(timespec="seconds")
    return f"{stamp} {level} {stage} [-] {message}"


def test_log_digest_counts_warnings_and_errors_of_the_last_day_by_stage(tmp_path):
    _log(
        tmp_path,
        "a.log",
        [
            _line(timedelta(hours=30), "ERROR", "model_comparison"),
            _line(timedelta(hours=23), "ERROR", "model_comparison", "secret text"),
            _line(timedelta(hours=2), "ERROR", "model_comparison"),
            _line(timedelta(hours=1), "WARN", "telegram_history"),
            _line(timedelta(hours=1), "INFO", "cycle"),
            "a continuation without a timestamp",
        ],
    )
    _log(tmp_path, "b.log", [_line(timedelta(minutes=5), "WARN", "telegram_history")])

    digest = read_logs(tmp_path, _NOW)

    assert digest.problems == {
        ("ERROR", "model_comparison"): 2,
        ("WARN", "telegram_history"): 2,
    }
    assert digest.last_seen["cycle"] == (_NOW - timedelta(hours=1)).replace(
        microsecond=0
    )


def test_status_reports_services_and_problem_counts_without_message_text(db, tmp_path):
    _log(
        tmp_path,
        "a.log",
        [
            _line(timedelta(minutes=2), "INFO", "cycle"),
            _line(timedelta(minutes=30), "INFO", "telegram_export"),
            _line(timedelta(hours=1), "ERROR", "model_comparison", "private words"),
        ],
    )

    text = render_status(db, _CONFIG, read_logs(tmp_path, _NOW), True, _NOW)

    assert "cycle     last run 2 min ago" in text
    assert "model     reachable" in text
    assert "delivery  queue empty" in text
    assert "1 warnings and errors" in text
    assert "ERROR model_comparison  1" in text
    assert "private words" not in text


def test_status_flags_a_stalled_cycle_and_an_unreachable_model(db, tmp_path):
    _log(tmp_path, "a.log", [_line(timedelta(hours=3), "INFO", "cycle")])

    text = render_status(db, _CONFIG, read_logs(tmp_path, _NOW), False, _NOW)

    assert "⚠ last run 3 h ago" in text
    assert "⚠ not reachable" in text


class _CommandBot(BotSender):
    def __init__(self, updates):
        super().__init__(_TOKEN)
        self.updates = updates
        self.sent = []

    def username(self):
        return "fixture_bot"

    def button_presses(self, offset):
        if not self.updates:
            raise asyncio.CancelledError
        return [self.updates.pop(0)]

    def send(self, destination, html, /, *, reply_markup=None):
        self.sent.append((destination, html))
        return 1


class _BotChat:
    """The reader's side of the bot chat, newest message first."""

    def __init__(self, *messages, error=None):
        self.messages = [
            SimpleNamespace(id=mid, out=out, message=text)
            for mid, out, text in messages
        ]
        self.error = error
        self.reads = 0

    @property
    def ids(self):
        return [message.id for message in self.messages]

    async def get_input_entity(self, reference):
        assert reference == "fixture_bot"
        return "bot-peer"

    async def get_messages(self, peer, *, limit, offset_id=0):
        assert peer == "bot-peer"
        self.reads += 1
        return [m for m in self.messages if not offset_id or m.id < offset_id][:limit]

    async def delete_messages(self, peer, message_ids, *, revoke):
        assert peer == "bot-peer"
        assert revoke
        assert len(message_ids) <= 100
        if self.error:
            raise self.error
        self.messages = [m for m in self.messages if m.id not in message_ids]


def _serve(updates, handler, client=None, bot=None):
    bot = bot or _CommandBot(updates)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            serve_read_button(
                cast(TelegramClient, client or _BotChat()),
                None,
                bot,
                42,
                commands=handler,
            )  # type: ignore[arg-type]
        )
    return bot


def test_only_the_owner_gets_replies_and_unknown_commands_get_none():
    calls = []

    async def handler(name):
        calls.append(name)
        return f"<pre>{name}</pre>" if name == "info" else None

    bot = _serve(
        [
            BotCommand(1, 42, 42, "info"),
            BotCommand(2, 99, 99, "info"),
            BotCommand(3, 42, 42, "other"),
            ButtonPress(4, "", 0, "", None, None),
        ],
        handler,
    )

    assert calls == ["info", "other"]
    assert bot.sent == [(42, "<pre>info</pre>")]


def test_a_failing_command_is_answered_and_does_not_stop_polling():
    async def handler(name):
        raise RuntimeError("boom")

    bot = _serve(
        [BotCommand(1, 42, 42, "status"), BotCommand(2, 42, 42, "status")], handler
    )

    assert [chat for chat, _ in bot.sent] == [42, 42]
    assert "failed" in bot.sent[0][1]


async def _reply(name):
    return "answer"


_INFO = BotCommand(1, 42, 42, "info")
_CHAT = (
    (904, True, "/info"),
    (903, False, "/info is an old answer"),
    (900, True, "/info"),
)
_CHAT_IDS = [904, 903, 900]


class _ChattingBot(_CommandBot):
    """Its answers appear in the reader's side of the chat."""

    def __init__(self, updates, chat):
        super().__init__(updates)
        self.chat = chat

    def send(self, destination, html, /, *, reply_markup=None):
        newest = self.chat.ids[0]
        self.chat.messages.insert(
            0, SimpleNamespace(id=newest + 1, out=False, message=html)
        )
        return super().send(destination, html, reply_markup=reply_markup)


def _chat_after(chat, *commands, handler=_reply):
    return _serve([], handler, chat, _ChattingBot(list(commands), chat))


def test_a_command_deletes_the_messages_before_it_and_keeps_its_answer():
    chat = _BotChat(*_CHAT)

    _chat_after(chat, _INFO)

    assert chat.ids == [905, 904]
    # The position, then the one short page of older messages.
    assert chat.reads == 2


def test_a_command_queued_later_is_not_deleted():
    chat = _BotChat((905, True, "/status"), *_CHAT)

    _chat_after(chat, _INFO)

    assert chat.ids == [906, 905, 904]


def test_a_repeat_sent_while_answering_does_not_move_the_saved_position():
    chat = _BotChat(*_CHAT)

    class RepeatedDuringSend(_ChattingBot):
        def send(self, destination, html, /, *, reply_markup=None):
            result = super().send(destination, html, reply_markup=reply_markup)
            chat.messages.insert(0, SimpleNamespace(id=906, out=True, message="/info"))
            return result

    _serve([], _reply, chat, RepeatedDuringSend([_INFO], chat))

    assert chat.ids == [906, 905, 904]


def test_a_long_history_is_deleted_in_chunks():
    chat = _BotChat(
        (904, True, "/info"), *((mid, False, "old") for mid in range(903, 600, -1))
    )

    _chat_after(chat, _INFO)

    assert chat.ids == [905, 904]


def test_start_answers_without_clearing_the_chat():
    chat = _BotChat((904, True, "/start"), (903, False, "answer"))

    _chat_after(chat, BotCommand(1, 42, 42, "start"))

    assert chat.ids == [905, 904, 903]


def test_a_command_without_an_answer_keeps_the_chat():
    async def silent(name):
        return None

    chat = _BotChat(*_CHAT)

    _chat_after(chat, _INFO, handler=silent)

    assert chat.ids == _CHAT_IDS


def test_an_undelivered_answer_keeps_the_chat():
    class RefusingBot(_CommandBot):
        def send(self, destination, html, /, *, reply_markup=None):
            raise RejectDelivery("Telegram refused sendMessage.")

    chat = _BotChat(*_CHAT)

    _serve([], _reply, chat, RefusingBot([_INFO]))

    assert chat.ids == _CHAT_IDS


def test_nothing_is_deleted_when_the_command_is_not_found():
    chat = _BotChat((904, False, "/info"), (903, True, "/status"))

    _chat_after(chat, _INFO)

    assert chat.ids == [905, 904, 903]


def test_a_failed_position_lookup_still_answers():
    class UnreadableChat(_BotChat):
        async def get_messages(self, peer, *, limit, offset_id=0):
            raise ConnectionError("lost")

    chat = UnreadableChat(*_CHAT)

    _chat_after(chat, _INFO)

    assert chat.ids == [905, *_CHAT_IDS]


def test_a_failed_cleanup_does_not_stop_polling():
    chat = _BotChat(*_CHAT, error=ConnectionError("lost"))

    bot = _chat_after(chat, _INFO, BotCommand(2, 42, 42, "info"))

    assert len(bot.sent) == 2


class _Updates(BotSender):
    def __init__(self, updates):
        super().__init__(_TOKEN)
        self.updates = updates

    def _request(self, method, data, **kwargs):
        assert data["allowed_updates"] == ["callback_query", "message"]
        return self.updates


def _message(update_id, text, *, chat="private", user=42):
    return {
        "update_id": update_id,
        "message": {
            "from": {"id": user},
            "chat": {"id": user, "type": chat},
            "text": text,
        },
    }


def test_bot_polling_reads_private_slash_commands_and_skips_other_messages():
    updates = [
        _message(1, "/Status@gleaner_bot now"),
        _message(2, "/info"),
        _message(3, "hello"),
        _message(4, "/info", chat="group"),
    ]

    presses = _Updates(updates).button_presses(None)

    assert presses[:2] == [
        BotCommand(1, 42, 42, "status"),
        BotCommand(2, 42, 42, "info"),
    ]
    assert [press.update_id for press in presses] == [1, 2, 3, 4]
    assert all(isinstance(press, ButtonPress) for press in presses[2:])


class _Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def test_commands_repeat_no_faster_than_the_gap_and_reuse_a_fresh_telegram_check(
    db, tmp_path
):
    _send(db, _POLITICS, "e1", [1, 2])
    reader = _Reader(unread={_POLITICS: 2})
    clock = _Clock()
    commands = OwnerCommands(
        reader, db, _CONFIG, tmp_path, clock=clock, now=lambda: _NOW, sleep=_no_sleep
    )

    first = asyncio.run(commands("info"))
    again = asyncio.run(commands("info"))
    clock.now += 10
    cached = asyncio.run(commands("info"))
    _send(db, _POLITICS, "e2", [3])
    clock.now += 10
    fresh = asyncio.run(commands("info"))

    assert first and "Политота.Политика  2 (1)" in first
    assert again is None
    assert cached == first
    assert fresh and "3 (2)" in fresh and "⚠ Telegram: 2" in fresh
    # two checks: the first, and the one after a new export changed the stock
    assert reader.dialog_requests == 2


def test_info_leaves_out_empty_channels_unless_telegram_still_holds_messages(db):
    _send(db, _POLITICS, "e1", [1])
    stocks = channel_stocks(db, [_POLITICS, _SOCIETY, _SPAM])

    quiet = render_info(_CONFIG, stocks, {_POLITICS: 1, _SOCIETY: 0, _SPAM: 0})
    stray = render_info(_CONFIG, stocks, {_POLITICS: 1, _SOCIETY: 4, _SPAM: 0})
    nothing = render_info(_CONFIG, channel_stocks(db, [_SOCIETY, _SPAM]), None)

    assert "Политота.Общество" not in quiet and "SPAM" not in quiet
    assert "Политота.Общество  4 (0)" not in stray
    assert "Политота.Общество" in stray and "⚠ Telegram: 4" in stray
    assert "SPAM" not in stray
    assert nothing.startswith("Nothing unread")


def _sleeps():
    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    return waits, sleep


def test_a_short_flood_wait_is_waited_out_once_and_the_check_goes_on(db):
    _send(db, _POLITICS, "e1", [1, 2])
    _send(db, _SOCIETY, "e1", [3])
    stocks = channel_stocks(db, [_POLITICS, _SOCIETY])
    reader = _Reader(held={_POLITICS: 3, _SOCIETY: 2}, flood_on=_POLITICS)
    reader.floods = 1
    waits, sleep = _sleeps()

    live = asyncio.run(count_in_telegram(reader, stocks, sleep=sleep))

    assert live == {_POLITICS: 2, _SOCIETY: 1}
    assert waits == [31]


def test_a_second_or_long_flood_wait_ends_the_fallback_but_keeps_dialog_counts(db):
    _send(db, _POLITICS, "e1", [1])
    _send(db, _SOCIETY, "e1", [3])
    _send(db, _SPAM, "e1", [5])
    stocks = channel_stocks(db, [_POLITICS, _SOCIETY, _SPAM])
    unread = {_POLITICS: 0, _SPAM: 1}

    again = _sleeps()
    twice = asyncio.run(
        count_in_telegram(
            _Reader(unread=unread, flood_on=_POLITICS), stocks, sleep=again[1]
        )
    )
    long = _sleeps()
    over = asyncio.run(
        count_in_telegram(
            _Reader(unread=unread, flood_on=_POLITICS, flood_seconds=300),
            stocks,
            sleep=long[1],
        )
    )

    expected = {_POLITICS: None, _SOCIETY: None, _SPAM: 1}
    assert twice == over == expected
    assert again[0] == [31] and long[0] == []


def test_info_marks_each_channel_that_was_not_checked(db):
    _send(db, _POLITICS, "e1", [1])
    _send(db, _SOCIETY, "e1", [3])
    stocks = channel_stocks(db, [_POLITICS, _SOCIETY])

    text = render_info(_CONFIG, stocks, {_POLITICS: 1, _SOCIETY: None})

    assert "Политота.Политика  1 (1)\n" in text
    assert "Политота.Общество  1 (1)  · DB only" in text


def test_the_unread_channel_created_service_message_is_not_counted(db):
    _send(db, _POLITICS, "e1", [5])
    _send(db, _SOCIETY, "e1", [6])
    _send(db, _SPAM, "e1", [7])
    stocks = channel_stocks(db, [_POLITICS, _SOCIETY, _SPAM])
    # Never opened: Telegram counts the service message too. Opened: it does not.
    reader = _Reader(
        unread={_POLITICS: 2, _SOCIETY: 1, _SPAM: 0},
        read={_POLITICS: 0, _SOCIETY: 9},
        held={_SPAM: 2},
    )

    live = asyncio.run(count_in_telegram(reader, stocks, sleep=_no_sleep))

    assert live == {_POLITICS: 1, _SOCIETY: 1, _SPAM: 1}


def test_help_and_start_answer_with_every_menu_command(db, tmp_path):
    def commands():
        return OwnerCommands(object(), db, _CONFIG, tmp_path, now=lambda: _NOW)

    assert asyncio.run(commands()("help")) == HELP_TEXT
    assert asyncio.run(commands()("start")) == HELP_TEXT
    assert all(f"/{name} " in HELP_TEXT for name, _ in MENU)
    assert {"info", "status", "reactions", "delivery", "help"} == {
        name for name, _ in MENU
    }


def _requests(db):
    return [
        (row["command"], row["status"])
        for row in db.execute(
            "SELECT command, status FROM telegram_requests ORDER BY id"
        )
    ]


def test_delivery_queues_the_send_digest_request_for_the_listener(db, tmp_path):
    commands = OwnerCommands(object(), db, _CONFIG, tmp_path, now=lambda: _NOW)

    reply = asyncio.run(commands("delivery"))

    assert reply == "Export queued (request 1)."
    assert _requests(db) == [("send_digest", "pending")]


def test_delivery_adds_no_second_export_while_one_waits_or_runs(db, tmp_path):
    clock = _Clock()
    commands = OwnerCommands(
        object(), db, _CONFIG, tmp_path, clock=clock, now=lambda: _NOW
    )
    asyncio.run(commands("delivery"))
    db.execute("UPDATE telegram_requests SET status = 'running'")
    clock.now += 10

    running = asyncio.run(commands("delivery"))
    db.execute("UPDATE telegram_requests SET status = 'done'")
    clock.now += 10
    after = asyncio.run(commands("delivery"))

    assert running == "Export already queued (request 1)."
    assert after == "Export queued (request 2)."
    assert _requests(db) == [("send_digest", "done"), ("send_digest", "pending")]


def test_the_command_menu_is_set_before_polling_and_a_refusal_is_not_fatal():
    class MenuBot(_CommandBot):
        def __init__(self, error=None):
            super().__init__([])
            self.menus = []
            self.error = error

        def set_commands(self, commands):
            self.menus.append(list(commands))
            if self.error:
                raise self.error

    async def handler(name):
        return None

    for error in (None, RejectDelivery("Telegram refused setMyCommands.")):
        bot = MenuBot(error)
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                serve_read_button(
                    cast(TelegramClient, object()),
                    cast(Connection, None),
                    bot,
                    42,
                    commands=handler,
                    menu=MENU,
                )
            )
        assert bot.menus == [list(MENU)]


def test_set_commands_sends_the_menu_for_private_chats(monkeypatch):
    sent = []

    def request(self, method, data, **kwargs):
        sent.append((method, data))
        return True

    monkeypatch.setattr(BotSender, "_request", request)
    BotSender(_TOKEN).set_commands([("info", "Unread")])

    assert sent == [
        (
            "setMyCommands",
            {
                "commands": [{"command": "info", "description": "Unread"}],
                "scope": {"type": "all_private_chats"},
            },
        )
    ]


def _reactions_fixture(db):
    """Story posts in two channels and trash posts, with their reactions."""
    save_source(db, Source("news", "rss", "https://example.test/"))
    save_publication(db, Publication("news", "a", "a", _NOW))
    (pending,) = pending_publications(db, limit=1)
    save_processing_result(
        db,
        pending,
        Story("s", "s", "politics.politics", 1, 1),
        contribution="original",
        record_update=True,
    )
    for name in "bcd":
        save_publication(db, Publication("news", name, name, _NOW))
    publications = [row[0] for row in db.execute("SELECT id FROM publications")]

    def post(destination, message_id, *readings, test=0, trash=0, checked=None):
        db.execute(
            """INSERT INTO telegram_reaction_targets (destination, message_id,
                story_id, number, publication_id, revision, is_test, active,
                checked_at) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)""",
            (
                str(destination),
                message_id,
                None if trash else "s",
                None if trash else 1,
                publications[trash] if trash else None,
                1 if trash else None,
                test,
                checked,
            ),
        )
        db.executemany(
            """INSERT INTO telegram_reaction_observations
            (destination, message_id, observed_at, reaction) VALUES (?, ?, 't', ?)""",
            [(str(destination), message_id, reaction) for reaction in readings],
        )

    post(_POLITICS, 1, "👍", "👎", checked="2026-12-20T10:00:00+00:00")
    post(_POLITICS, 2, "🥱", checked="2026-12-20T11:00:00+00:00")
    post(_POLITICS, 3, "👍", None)
    post(_POLITICS, 4)
    post(_POLITICS, 5, "👍", test=1, checked="2026-12-21T00:00:00+00:00")
    post(_SOCIETY, 6, "✍")
    post(-1009, 10, "👍")
    post(_SPAM, 7, "👎", trash=1)
    post(_SPAM, 8, None, trash=2)
    post(_SPAM, 9, None, trash=3)
    for number, reason in (
        (1, "No enabled topic."),
        (2, "No enabled topic."),
        (3, "Matched ignore criteria."),
    ):
        db.execute(
            "UPDATE publications SET processing_state = 'processed', skip_reason = ? WHERE id = ?",
            (reason, publications[number]),
        )
    db.execute("INSERT INTO trash_agreements VALUES (?, 8, 't')", (str(_SPAM),))


def test_reaction_counts_use_the_latest_reading_of_real_posts_in_each_channel(db):
    _reactions_fixture(db)

    counts = reaction_counts(db)

    assert counts[str(_POLITICS)] == {"👎": 1, "🥱": 1, None: 2}
    assert counts[str(_SOCIETY)] == {"✍": 1}
    assert counts[str(_SPAM)] == {"👎": 1, None: 2}
    assert last_reaction_check(db) == "2026-12-20T11:00:00+00:00"


def test_reactions_reply_lists_channels_with_totals_and_trash_agreements(db):
    _reactions_fixture(db)
    commands = OwnerCommands(object(), db, _CONFIG, Path("."), now=lambda: _NOW)

    reply = asyncio.run(commands("reactions"))

    assert reply and reply.startswith("<pre>") and "Политота.Политика" in reply
    lines = reply[5:-6].splitlines()
    rows = {line.split("  ")[0]: line.split()[-4:] for line in lines[1:]}
    # 🤔 was never used, so its column is left out
    assert lines[0].split() == ["👍", "👎", "✍", "🥱"]
    assert rows["Политота.Политика"] == ["0", "1", "0", "1"]
    assert rows["Политота.Общество"] == ["0", "0", "1", "0"]
    # a channel that is no longer configured still counts, in one row
    assert rows["Former channels"] == ["1", "0", "0", "0"]
    assert rows["SPAM"] == ["0", "1", "0", "0"]
    assert rows["Total"] == ["1", "2", "1", "1"]
    assert "Deleted unmarked" not in reply and "SPAM:" not in reply
    assert reply.endswith("\n\nLast read: 2026-12-20T11:00:00+00:00</pre>")


def test_reactions_reply_leaves_out_posts_without_reaction_and_empty_rows():
    counts: dict[str, Counter[str | None]] = {
        str(_POLITICS): Counter({None: 5}),
        str(_SOCIETY): Counter({"👍": 2, None: 1}),
    }

    reply = render_reactions(_CONFIG, counts, None)

    assert "Политота.Политика" not in reply and "none" not in reply
    assert "👎" not in reply
    assert "Политота.Общество" in reply and "Last read: never" in reply


def test_reactions_reply_without_any_reaction_says_so(db):
    assert render_reactions(_CONFIG, {}, None) == "No reactions are recorded yet."
