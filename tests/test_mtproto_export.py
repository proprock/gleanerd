import sqlite3
from asyncio import Runner
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import cast

import pytest
from telethon import TelegramClient
from telethon.errors import ChatForwardsRestrictedError, FloodWaitError
from telethon.tl.types import (
    Channel,
    ChatPhotoEmpty,
    Message,
    MessageEntityCode,
    MessageEntityPre,
    MessageMediaPhoto,
    PeerChannel,
)

from gleanerd.export.mtproto import MtprotoSender, open_mtproto_sender
from gleanerd.export.telegram import RejectDelivery, RetryDelivery, UncertainDelivery

DESTINATION = -1000000000123
SOURCE = -1000000000456
NOW = datetime(2026, 12, 12, tzinfo=UTC)


def photo(message_id, *, album=99, protected=False):
    return Message(
        message_id,
        PeerChannel(456),
        NOW,
        "",
        grouped_id=album,
        noforwards=protected,
        media=MessageMediaPhoto(),
    )


class Client:
    def __init__(self):
        self.items = [photo(7), photo(8)]
        self.source = Channel(456, "Source", ChatPhotoEmpty(), NOW, broadcast=True)
        self.destination = Channel(123, "Output", ChatPhotoEmpty(), NOW, broadcast=True)
        self.sent = []
        self.forwarded = []
        self.files = []
        self.deleted = []
        self.result: list[SimpleNamespace | None] = [
            SimpleNamespace(id=71),
            SimpleNamespace(id=72),
        ]
        self.error = None

    async def get_entity(self, peer):
        return {
            DESTINATION: self.destination,
            SOURCE: self.source,
            "@output": self.destination,
        }[peer]

    async def get_messages(self, channel, *, ids):
        return [
            next((item for item in self.items if item.id == mid), None) for mid in ids
        ]

    async def send_message(self, channel, html, **kwargs):
        self.sent.append((channel, html, kwargs))
        if self.error:
            raise self.error
        return SimpleNamespace(id=1234)

    async def forward_messages(self, channel, source_ids, **kwargs):
        if self.error:
            raise self.error
        self.forwarded.append((channel, source_ids, kwargs))
        return self.result

    async def delete_messages(self, channel, ids, **kwargs):
        self.deleted.append((channel, ids, kwargs))
        return [SimpleNamespace(pts_count=len(ids))]

    async def send_file(self, channel, media, **kwargs):
        self.files.append((channel, media, kwargs))
        if self.error:
            raise self.error
        return self.result if isinstance(media, list) else self.result[0]


def test_transport_uses_html_and_disables_link_previews():
    client = Client()
    with Runner() as runner:
        sender = MtprotoSender(runner, cast(TelegramClient, client), [DESTINATION])
        assert sender.send(DESTINATION, "<pre>x</pre>") == 1234
    assert client.sent == [
        (
            client.destination,
            "<pre>x</pre>",
            {"parse_mode": "html", "link_preview": False},
        )
    ]


def test_media_forward_uses_one_request_for_exact_ids_and_omits_captions():
    client = Client()
    with Runner() as runner:
        sender = MtprotoSender(runner, cast(TelegramClient, client), [DESTINATION])
        assert sender.copy_album_messages(DESTINATION, SOURCE, (7, 8)) == (71, 72)
    assert client.forwarded == [
        (
            client.destination,
            (7, 8),
            {
                "from_peer": client.source,
                "drop_author": True,
                "drop_media_captions": True,
            },
        )
    ]


@pytest.mark.parametrize("ids", [(7, 8), (7,)])
def test_captioned_media_uses_existing_media_and_first_caption_only(ids):
    client = Client()
    html = "<b>News</b>"
    with Runner() as runner:
        sender = MtprotoSender(runner, cast(TelegramClient, client), [DESTINATION])
        assert sender.send_captioned_media(DESTINATION, SOURCE, ids, html) == tuple(
            range(71, 71 + len(ids))
        )
    if len(ids) == 1:
        wanted_media, captions = client.items[0].media, html
    else:
        wanted_media = [message.media for message in client.items]
        captions = [html, ""]
    assert client.files == [
        (client.destination, wanted_media, {"caption": captions, "parse_mode": "html"})
    ]


def test_captioned_media_returns_only_confirmed_ids():
    client = Client()
    client.result[1] = None
    with Runner() as runner:
        sender = MtprotoSender(runner, cast(TelegramClient, client), [DESTINATION])
        assert sender.send_captioned_media(DESTINATION, SOURCE, (7, 8), "News") == (71,)


def test_media_forward_exposes_confirmed_partial_ids_only():
    client = Client()
    client.result[1] = None
    with Runner() as runner:
        sender = MtprotoSender(runner, cast(TelegramClient, client), [DESTINATION])
        assert sender.copy_album_messages(DESTINATION, SOURCE, (7, 8)) == (71,)
        with pytest.raises(UncertainDelivery):
            sender.copy_album(DESTINATION, SOURCE, (7, 8))


def test_media_discovery_and_send_respect_message_protection():
    client = Client()
    client.items = [photo(7, album=None, protected=True), photo(8, album=None)]
    with Runner() as runner:
        sender = MtprotoSender(runner, cast(TelegramClient, client), [DESTINATION])
        assert not sender.has_standalone(SOURCE, 7)
        assert sender.has_standalone(SOURCE, 8)
        with pytest.raises(RejectDelivery):
            sender.copy_album_messages(DESTINATION, SOURCE, (7,))
    assert not client.forwarded


def test_delete_is_scoped_to_allowlisted_destination():
    client = Client()
    with Runner() as runner:
        sender = MtprotoSender(runner, cast(TelegramClient, client), [DESTINATION])
        sender.delete_messages(DESTINATION, (71, 72))
        with pytest.raises(RejectDelivery):
            sender.delete_messages(SOURCE, (71, 72))
    assert client.deleted == [(client.destination, (71, 72), {"revoke": True})]


def test_original_code_favors_multiline_pre_and_honors_utf16_offsets():
    client = Client()
    prefix = "🐍 inline\n"
    body = "def f():\n    return 1"
    client.items = [
        Message(
            7,
            PeerChannel(456),
            NOW,
            prefix + body,
            entities=[
                MessageEntityCode(3, 6),
                MessageEntityPre(
                    len(prefix.encode("utf-16-le")) // 2, len(body), "python"
                ),
            ],
        )
    ]
    with Runner() as runner:
        sender = MtprotoSender(runner, cast(TelegramClient, client), [DESTINATION])
        assert sender.original_code(SOURCE, 7) == body


@pytest.mark.parametrize(
    ("error", "mapped"),
    [
        (FloodWaitError(None, capture=18), RetryDelivery),
        (ConnectionError(), UncertainDelivery),
    ],
)
def test_send_failures_record_whether_retry_is_safe(error, mapped):
    client = Client()
    client.error = error
    with Runner() as runner:
        sender = MtprotoSender(runner, cast(TelegramClient, client), [DESTINATION])
        with pytest.raises(mapped) as raised:
            sender.send(DESTINATION, "example")
    if mapped is RetryDelivery:
        assert raised.value.retry_after == 18


def test_telegram_protection_406_is_a_confirmed_rejection():
    client = Client()
    client.error = ChatForwardsRestrictedError(None)
    with Runner() as runner:
        sender = MtprotoSender(runner, cast(TelegramClient, client), [DESTINATION])
        with pytest.raises(RejectDelivery):
            sender.copy_album_messages(DESTINATION, SOURCE, (7, 8))


def test_export_session_is_private_temporary_snapshot(tmp_path, monkeypatch):
    original = tmp_path / "telegram.session"
    original.touch(mode=0o600)
    with closing(sqlite3.connect(original)) as db, db:
        db.execute("CREATE TABLE fixture (value INTEGER)")
        db.execute("INSERT INTO fixture VALUES (7)")

    opened = []

    @asynccontextmanager
    async def open_session(path, *, receive_updates):
        assert receive_updates is False
        assert path != original
        assert path.stat().st_mode & 0o077 == 0
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT value FROM fixture").fetchone() == (7,)
            with db:
                db.execute("UPDATE fixture SET value=8")
        opened.append(path)
        yield Client()

    monkeypatch.setattr("gleanerd.export.mtproto.open_user_client", open_session)
    with open_mtproto_sender(tmp_path, [DESTINATION]) as sender:
        assert sender.send(DESTINATION, "fixture") == 1234
    (snapshot,) = opened
    assert not snapshot.exists()
    with closing(sqlite3.connect(original)) as db:
        assert db.execute("SELECT value FROM fixture").fetchone() == (7,)
