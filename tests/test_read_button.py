import asyncio
import json
from contextlib import closing
from datetime import UTC, datetime
from typing import cast

import pytest
from telethon import TelegramClient
from telethon.errors import FloodWaitError
from telethon.tl.functions.channels import ReadHistoryRequest
from telethon.tl.types import InputPeerChannel

from gleanerd.export.bot import BotSender, ButtonPress, read_button
from gleanerd.publications import Publication
from gleanerd.sources.telegram_read import mark_sources_read, serve_read_button
from gleanerd.storage import (
    Source,
    Story,
    open_database,
    pending_publications,
    read_mark_targets,
    save_processing_result,
    save_publication,
    save_source,
)

_NOW = datetime(2026, 12, 15, tzinfo=UTC)
_TOKEN = "123:fixture"


@pytest.fixture
def db(tmp_path):
    with closing(open_database(tmp_path / "read.db")) as db:
        save_source(db, Source("news", "telegram", "1001"))
        save_source(db, Source("blog", "telegram", "1002"))
        yield db


def _post(db, source, message, *, processed):
    save_publication(db, Publication(source, str(message), f"Post {message}", _NOW))
    if processed:
        item = next(
            p
            for p in pending_publications(db, limit=100)
            if p.publication.native_id == str(message)
        )
        save_processing_result(
            db,
            item,
            Story(f"{source}{message}", "x", "", 0, 1),
            contribution="original",
        )


def test_a_source_is_marked_up_to_its_first_unprocessed_post(db):
    for message, processed in ((10, True), (11, True), (12, False), (13, True)):
        _post(db, "news", message, processed=processed)
    _post(db, "blog", 7, processed=True)
    _post(db, "blog", 5, processed=False)

    assert read_mark_targets(db) == {"news": (1001, 11)}


class _Reader:
    def __init__(self, flood_after=None):
        self.read = []
        self.flood_after = flood_after

    async def get_input_entity(self, peer):
        return InputPeerChannel(peer.channel_id, 1)

    async def __call__(self, request):
        assert isinstance(request, ReadHistoryRequest)
        if self.flood_after is not None and len(self.read) >= self.flood_after:
            raise FloodWaitError(request=None, capture=30)
        self.read.append((request.channel.channel_id, request.max_id))
        return True


def test_marking_reads_each_source_once_and_remembers_it(db):
    _post(db, "news", 10, processed=True)
    _post(db, "blog", 4, processed=True)
    reader = _Reader()

    assert asyncio.run(mark_sources_read(cast(TelegramClient, reader), db)) == (2, 0)
    assert sorted(reader.read) == [(1001, 10), (1002, 4)]
    assert asyncio.run(mark_sources_read(cast(TelegramClient, reader), db)) == (0, 0)
    _post(db, "news", 11, processed=True)
    assert read_mark_targets(db) == {"news": (1001, 11)}


def test_a_flood_wait_leaves_the_rest_for_a_later_press(db):
    _post(db, "news", 10, processed=True)
    _post(db, "blog", 4, processed=True)

    assert asyncio.run(
        mark_sources_read(cast(TelegramClient, _Reader(flood_after=1)), db)
    ) == (1, 1)
    assert len(read_mark_targets(db)) == 1


class _Bot(BotSender):
    def __init__(self, presses):
        super().__init__(_TOKEN)
        self.presses = presses
        self.answers = []
        self.labels = []

    def button_presses(self, offset):
        if not self.presses:
            raise asyncio.CancelledError
        return [self.presses.pop(0)]

    def answer(self, callback_id, text):
        self.answers.append((callback_id, text))

    def relabel(self, chat_id, message_id, text):
        self.labels.append((chat_id, message_id, text))


def test_only_the_owners_press_marks_sources_read(db):
    _post(db, "news", 10, processed=True)
    reader = _Reader()
    bot = _Bot(
        [
            ButtonPress(1, "stranger", 99, "read", -100, 5),
            ButtonPress(2, "other", 42, "something", -100, 5),
            ButtonPress(3, "owner", 42, "read", -100, 5),
        ]
    )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(serve_read_button(cast(TelegramClient, reader), db, bot, 42))

    assert reader.read == [(1001, 10)]
    assert bot.answers == [
        ("stranger", "Только для владельца."),
        ("owner", "Отмечено каналов: 1."),
    ]
    ((chat, message, label),) = bot.labels
    assert (chat, message) == (-100, 5) and label.startswith("✅ Прочитано ")


def test_bot_requests_carry_the_button_and_parse_presses(monkeypatch):
    calls = []

    def request(self, method, data, *, timeout=None, max_reply=None):
        calls.append((method, data, max_reply))
        if method == "getUpdates":
            return [
                {
                    "update_id": 8,
                    "callback_query": {
                        "id": "q",
                        "from": {"id": 42},
                        "data": "read",
                        "message": {"message_id": 5, "chat": {"id": -100}},
                    },
                },
                {"update_id": 9, "message": {"text": "hi"}},
            ]
        return {"message_id": 3}

    monkeypatch.setattr(BotSender, "_request", request)
    bot = BotSender(_TOKEN)

    assert bot.send(-100, "Summary", reply_markup=read_button()) == 3
    assert calls[0][1]["reply_markup"] == read_button()
    first, second = bot.button_presses(None)
    method, data, max_reply = calls[1]
    assert method == "getUpdates" and data["limit"] == 20
    assert max_reply is not None and max_reply > 32768
    assert first == ButtonPress(8, "q", 42, "read", -100, 5)
    assert second.update_id == 9 and not second.callback_id


def test_a_bot_summary_carries_the_read_button(db, monkeypatch):
    from gleanerd.export.summary import close_exports

    sent = []

    def request(self, method, data, *, timeout=None, max_reply=None):
        sent.append(data)
        return {"message_id": 7}

    monkeypatch.setattr(BotSender, "_request", request)
    db.execute(
        """INSERT INTO channel_exports
        (destination, export_key, finished_at, summary_html, summary_status, unread_at)
        VALUES ('-100', 'k', '2026-12-15', 'Summary', 'pending', '2026-12-15')"""
    )

    class Reader:
        def mark_unread(self, destination):
            raise AssertionError("The channel was already marked unread")

    assert close_exports(db, Reader(), BotSender(_TOKEN)) == (7,)
    assert sent[0]["reply_markup"] == read_button()


def test_a_large_update_reply_is_still_parsed():
    from gleanerd.export.bot import _response_result

    body = json.dumps({"ok": True, "result": [{"update_id": 1, "x": "y" * 40000}]})
    assert _response_result(200, body.encode(), 1 << 20) == [
        {"update_id": 1, "x": "y" * 40000}
    ]
