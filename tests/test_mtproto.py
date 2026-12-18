import sqlite3
from asyncio import Runner
from contextlib import asynccontextmanager, closing, contextmanager
from dataclasses import replace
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
    MessageReactions,
    PeerChannel,
    ReactionCount,
    ReactionCustomEmoji,
    ReactionEmoji,
)

from gleanerd.app import export_test_digest, undo_test_digest
from gleanerd.config import ConfigError, load_config
from gleanerd.export.mtproto import MtprotoSender, open_mtproto_sender
from gleanerd.export.telegram import RejectDelivery, RetryDelivery, UncertainDelivery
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


def test_media_discovery_and_send_respect_message_protection():
    client = Client()
    client.items = [photo(7, album=None, protected=True), photo(8, album=None)]
    with Runner() as runner:
        sender = MtprotoSender(runner, cast(TelegramClient, client), [DESTINATION])
        assert not sender.has_standalone(SOURCE, 7)
        assert sender.has_standalone(SOURCE, 8)
        with pytest.raises(RejectDelivery):
            sender.send_captioned_media(DESTINATION, SOURCE, (7,), "News")
    assert not client.files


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
            sender.send_captioned_media(DESTINATION, SOURCE, (7, 8), "News")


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


@pytest.mark.parametrize("transport", ["mtproto", "bot"])
def test_removed_telegram_transport_setting_is_rejected(tmp_path, transport):
    path = tmp_path / "config.toml"
    path.write_text(f'[export.telegram]\ntransport="{transport}"\n')
    with pytest.raises(ConfigError, match="transport"):
        load_config(path)


@pytest.mark.parametrize("debug", [False, True])
def test_mtproto_exact_test_sample_uses_original_media_and_code(
    tmp_path, monkeypatch, debug
):
    path = tmp_path / "config.toml"
    path.write_text("""
        [telegram.folders.news]
        title = "News"
        [sources.news]
        kind = "rss"
        url = "https://example.test/news"
        enabled = false
        processing = "disabled"
        folder = "news"
        [telegram.folders.news.topics.tech]
        keywords = ["python"]
        [export.telegram]
        [telegram.folders.news.topics.tech.telegram]
        channel = -1001234567890
    """)
    config = replace(load_config(path), telegram_debug=debug)
    now = datetime(2026, 12, 12, tzinfo=UTC)
    urls = ("https://t.me/fixture/3", "https://t.me/fixture/2")

    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        save_source(db, Source("news", "telegram", "123", title="Fixture"))
        for index in ("1", "2", "3"):
            text = f"Python test {index}"
            save_publication(
                db,
                Publication(
                    "news",
                    index,
                    text,
                    now,
                    original_url=f"https://t.me/fixture/{index}",
                ),
            )
            (item,) = pending_publications(db, limit=1)
            assert save_processing_result(
                db,
                item,
                Story(index, text, "", 0, 1),
                contribution="original",
                record_update=True,
            )
        assert select_stories(db, config, client=None, limit=10) == 3

    class Sender:
        def __init__(self):
            self.parts = []
            self.deleted = []

        def has_standalone(self, peer, mid):
            return mid == 2

        def original_code(self, peer, mid):
            return "print(2 < 3)" if mid == 3 else None

        def send(self, destination, html):
            self.parts.append(html)
            return len(self.parts)

        def send_captioned_media(self, destination, peer, ids, html):
            self.parts.append((peer, ids, html))
            return (len(self.parts),)

        def delete_messages(self, destination, ids):
            self.deleted.extend(ids)

    sender = Sender()
    opened = []

    @contextmanager
    def open_sender(data_dir, destinations):
        opened.append((data_dir, destinations))
        yield sender

    monkeypatch.setattr("gleanerd.app.open_mtproto_sender", open_sender)
    result = export_test_digest(
        config, "news.tech", sources=urls, with_code=True, data_dir=tmp_path
    )
    assert result.sent == (4 if debug else 2)
    assert "Python test 3" in sender.parts[0]
    assert "<pre>print(2 &lt; 3)</pre>" in sender.parts[0]
    peer, ids, caption = sender.parts[2 if debug else 1]
    assert (peer, ids) == (-1000000000123, (2,))
    assert "Python test 2" in caption
    assert "https://t.me/fixture/2" in caption
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        assert db.execute("SELECT COUNT(*) FROM telegram_test_parts").fetchone()[0]
        assert (
            db.execute(
                "SELECT COUNT(*) FROM story_updates WHERE shown_at IS NOT NULL"
            ).fetchone()[0]
            == 0
        )
    assert undo_test_digest(data_dir=tmp_path) == (4 if debug else 2)
    assert opened == [(tmp_path, (config.destinations["news.tech"],))] * 2
    assert sender.deleted == ([4, 3, 2, 1] if debug else [2, 1])


def test_normal_export_code_matches_preview_and_is_opt_in(tmp_path, monkeypatch):
    from dataclasses import replace

    from gleanerd.app import export_digest, preview_telegram

    config_path = tmp_path / "config.toml"
    config_path.write_text("""
        [telegram.folders.news]
        title = "News"
        [sources.news]
        kind = "rss"
        url = "https://example.test/news"
        enabled = false
        processing = "disabled"
        folder = "news"
        [telegram.folders.news.topics.tech]
        keywords = ["python"]
        [export.telegram]
        include_code = true
        [telegram.folders.news.topics.tech.telegram]
        channel = -1001234567890
    """)
    config = load_config(config_path)
    now = datetime(2026, 12, 12, tzinfo=UTC)
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        save_source(db, Source("news", "telegram", "123", title="Fixture"))
        text = "Python test announcement."
        save_publication(
            db,
            Publication(
                "news",
                "2",
                text,
                now,
                original_url="https://t.me/fixture/2",
                has_media=False,
            ),
        )
        (item,) = pending_publications(db, limit=1)
        assert save_processing_result(
            db,
            item,
            Story("example", text, "", 0, 1),
            contribution="original",
            record_update=True,
        )
        assert select_stories(db, config, client=None, limit=10) == 1

    sent = []
    code_calls = []

    class Sender:
        def original_code(self, peer, mid):
            code_calls.append((peer, mid))
            return "print(2 < 3)"

        def send(self, destination, html):
            sent.append(html)
            return 101

    @contextmanager
    def open_sender(data_dir, destinations):
        yield Sender()

    monkeypatch.setattr("gleanerd.app.open_mtproto_sender", open_sender)
    (plain,) = preview_telegram(replace(config, include_code=False), data_dir=tmp_path)
    assert "<pre>" not in plain.html
    assert code_calls == []
    (preview,) = preview_telegram(config, data_dir=tmp_path)
    assert "<pre>print(2 &lt; 3)</pre>" in preview.html
    assert "https://t.me/fixture/2" in preview.html
    assert export_digest(config, data_dir=tmp_path, clock=lambda: now).sent == 1
    assert sent == [preview.html]
    assert set(code_calls) == {(-1000000000123, 2)}


def test_a_wait_while_composing_is_waited_out_and_composing_goes_on(
    tmp_path, monkeypatch
):
    from gleanerd.app import export_digest
    from gleanerd.export.telegram import RetryDelivery

    config_path = tmp_path / "config.toml"
    config_path.write_text("""
        [telegram.folders.news]
        title = "News"
        [sources.news]
        kind = "rss"
        url = "https://example.test/news"
        enabled = false
        processing = "disabled"
        folder = "news"
        [telegram.folders.news.topics.tech]
        keywords = ["python"]
        [export.telegram]
        include_code = true
        [telegram.folders.news.topics.tech.telegram]
        channel = -1001234567890
    """)
    config = load_config(config_path)
    now = datetime(2026, 12, 12, tzinfo=UTC)
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        save_source(db, Source("news", "telegram", "123", title="Fixture"))
        for index in ("1", "2"):
            text = f"Python test {index}"
            save_publication(
                db,
                Publication(
                    "news",
                    index,
                    text,
                    now,
                    original_url=f"https://t.me/fixture/{index}",
                    has_media=False,
                ),
            )
            (item,) = pending_publications(db, limit=1)
            assert save_processing_result(
                db,
                item,
                Story(index, text, "", 0, 1),
                contribution="original",
                record_update=True,
            )
        assert select_stories(db, config, client=None, limit=10) == 2

    sent = []
    waiting = [True]

    class Sender:
        def original_code(self, peer, mid):
            calls.append(mid)
            if waiting[0] and len(calls) == 1:
                raise RetryDelivery("Telegram requested a wait.", retry_after=30)

        def send(self, destination, html):
            sent.append(html)
            return len(sent)

    calls = []

    @contextmanager
    def open_sender(data_dir, destinations):
        yield Sender()

    monkeypatch.setattr("gleanerd.app.open_mtproto_sender", open_sender)
    waits = []

    def wait(seconds):
        # The listener keeps writing while an export waits for Telegram.
        waits.append(seconds)
        with closing(
            sqlite3.connect(tmp_path / "gleanerd.sqlite3", timeout=0.1)
        ) as other:
            other.execute(
                "INSERT INTO problems (occurred_at, kind, message) "
                "VALUES ('now', 'fixture', 'A listener write.')"
            )
            other.commit()

    result = export_digest(config, data_dir=tmp_path, clock=lambda: now, sleep=wait)
    # Composing waited as Telegram asked, read the same story again and went
    # on; both stories of the one source share a message.
    assert waits == [30]
    assert calls[0] == calls[1]
    assert result.sent == len(sent) == 1
    assert "Python test 1" in sent[0] and "Python test 2" in sent[0]


def test_cli_exports_story_file_in_exact_order_with_debug_labels(tmp_path, monkeypatch):
    from gleanerd.app import main

    monkeypatch.chdir(tmp_path)
    config = tmp_path / "config.toml"
    config.write_text("""
        [telegram.folders.news]
        title = "News"
        [sources.news]
        kind = "rss"
        url = "https://example.test/news"
        enabled = false
        processing = "disabled"
        folder = "news"
        [telegram.folders.news.topics.tech]
        [export.telegram]
        debug = true
        [telegram.folders.news.topics.tech.telegram]
        channel = -1001234567890
    """)
    local = tmp_path / ".local"
    local.mkdir()
    now = datetime(2026, 12, 12, tzinfo=UTC)
    with closing(open_database(local / "gleanerd.sqlite3")) as db:
        save_source(db, Source("news", "telegram", "123", title="Fixture"))
        for name in ("first", "second"):
            save_publication(
                db,
                Publication(
                    "news",
                    name,
                    name,
                    now,
                    original_url=f"https://t.me/fixture/{1 if name == 'first' else 2}",
                ),
            )
            (item,) = pending_publications(db, limit=1)
            assert save_processing_result(
                db,
                item,
                Story(name, name, "", 0, 1),
                contribution="original",
                record_update=True,
            )
        db.execute(
            "UPDATE story_updates SET shown_at = ? WHERE story_id = 'first'",
            (now.isoformat(),),
        )
    file = tmp_path / "stories.txt"
    file.write_text("second 1\nfirst 1\n")
    sent = []

    class Sender:
        def send(self, destination, html):
            sent.append(html)
            return len(sent)

    @contextmanager
    def open_sender(data_dir, destinations):
        yield Sender()

    monkeypatch.setattr("gleanerd.app.open_mtproto_sender", open_sender)
    assert (
        main(
            [
                "--config",
                str(config),
                "--test-send-digest",
                "news.tech",
                "--test-digest-file",
                str(file),
            ]
        )
        == 0
    )
    assert len(sent) == 4
    assert "second" in sent[0] and "first" not in sent[0]
    assert "first" in sent[2] and "second" not in sent[2]
    for html, story in zip(sent[1::2], ("second", "first"), strict=True):
        assert html.index("1.") < html.index("ID:") < html.rindex(story)
    with closing(open_database(local / "gleanerd.sqlite3")) as db:
        assert db.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM telegram_test_parts").fetchone()[0] == 4


class ReactionClient:
    def __init__(self, *messages):
        self.messages = messages
        self.channel = Channel(123, "Output", ChatPhotoEmpty(), NOW, broadcast=True)
        self.reads = []

    async def get_entity(self, destination):
        assert destination == DESTINATION
        return self.channel

    async def get_messages(self, channel, *, ids):
        self.reads.append((channel, ids))
        by_id = {message.id: message for message in self.messages}
        return [by_id.get(mid) for mid in ids]


def message(message_id, reactions=None):
    return Message(message_id, PeerChannel(123), NOW, "News", reactions=reactions)


def test_read_reactions_keeps_the_readers_latest_choice():
    client = ReactionClient(
        message(
            7,
            MessageReactions(
                [
                    ReactionCount(ReactionEmoji("👎"), 4),
                    ReactionCount(ReactionCustomEmoji(123456), 1, chosen_order=1),
                    ReactionCount(ReactionEmoji("👍"), 2, chosen_order=0),
                ]
            ),
        ),
        message(8, MessageReactions([ReactionCount(ReactionEmoji("❤️"), 3)])),
        message(9),
    )
    with Runner() as runner:
        sender = MtprotoSender(runner, cast(TelegramClient, client), [DESTINATION])
        assert sender.read_reactions(DESTINATION, (7, 8, 9)) == {
            7: "custom:123456",
            8: None,
            9: None,
        }
    assert client.reads == [(client.channel, [7, 8, 9])]


def test_read_reactions_distinguishes_unavailable_and_incomplete_from_empty():
    count = ReactionCount(ReactionEmoji("👍"), 1, chosen_order=0)
    client = ReactionClient(
        message(7, MessageReactions([count], min=True)),
        message(8, MessageReactions([count], reactions_as_tags=True)),
    )
    with Runner() as runner:
        sender = MtprotoSender(runner, cast(TelegramClient, client), [DESTINATION])
        assert sender.read_reactions(DESTINATION, (7, 8, 9)) == {}


def test_read_reaction_drops_the_emoji_variation_selector():
    chosen = ReactionCount(ReactionEmoji("✍️"), 1, chosen_order=0)
    client = ReactionClient(message(7, MessageReactions([chosen])))
    with Runner() as runner:
        sender = MtprotoSender(runner, cast(TelegramClient, client), [DESTINATION])
        assert sender.read_reactions(DESTINATION, (7,)) == {7: "✍"}


def test_test_export_sends_every_selected_story_in_its_own_message(
    tmp_path, monkeypatch
):
    path = tmp_path / "config.toml"
    path.write_text("""
        [telegram.folders.news]
        title = "News"
        [sources.news]
        kind = "rss"
        url = "https://example.test/news"
        enabled = false
        processing = "disabled"
        folder = "news"
        [telegram.folders.news.topics.tech]
        keywords = ["python"]
        [telegram.folders.news.topics.tech.telegram]
        channel = -1001234567890
    """)
    config = load_config(path)
    now = datetime(2026, 12, 12, tzinfo=UTC)
    names = [f"story{index:02}" for index in range(12)]
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        save_source(db, Source("news", "telegram", "123", title="Fixture"))
        for index, name in enumerate(names, 1):
            text = f"Python {name}"
            save_publication(
                db,
                Publication(
                    "news", str(index), text, now, f"https://t.me/fixture/{index}"
                ),
            )
            (item,) = pending_publications(db, limit=1)
            assert save_processing_result(
                db,
                item,
                Story(name, text, "", 0, 1),
                contribution="original",
                record_update=True,
            )
        assert select_stories(db, config, client=None, limit=20) == 12
    sent = []

    class Sender:
        def send(self, destination, html):
            sent.append(html)
            return len(sent)

    @contextmanager
    def open_sender(data_dir, destinations):
        yield Sender()

    monkeypatch.setattr("gleanerd.app.open_mtproto_sender", open_sender)
    assert export_test_digest(config, "news.tech", data_dir=tmp_path).sent == 12
    shown = [[name for name in names if name in html] for html in sent]
    assert all(len(found) == 1 for found in shown)
    assert sorted(found for (found,) in shown) == names


@pytest.mark.export_close
@pytest.mark.parametrize("summary", [False, True])
def test_test_export_undo_only_journals_its_own_messages(
    tmp_path, monkeypatch, summary
):
    import json

    from gleanerd.app import _close_test_export
    from gleanerd.config import Config
    from gleanerd.export.bot import BotSender

    calls = []

    def request(self, method, data, **kwargs):
        calls.append((method, data))
        return {"message_id": 900 + len(calls)}

    monkeypatch.setattr(BotSender, "_request", request)
    monkeypatch.setenv("GLEANERD_TELEGRAM_BOT_TOKEN", "123:fixture")

    class Sender:
        def __init__(self):
            self.deleted = []

        def send(self, destination, html):
            raise AssertionError("Unexpected reader message")

        def mark_unread(self, destination):
            pass

        def delete_messages(self, destination, ids):
            self.deleted.extend(ids)

    sender = Sender()
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        db.execute(
            """INSERT INTO channel_exports
            (destination, export_key, finished_at, summary_status, summary_html)
            VALUES ('-100999', 'real:previous', ?, 'pending', 'Other summary')""",
            (NOW.isoformat(),),
        )
        db.executemany(
            "INSERT INTO telegram_test_parts VALUES (?, ?, ?)",
            [
                (1, DESTINATION, json.dumps([101])),
                (2, DESTINATION, json.dumps([102, 103])),
            ],
        )
        _close_test_export(
            db, Config(export_summary=summary), sender, DESTINATION, now=NOW
        )
        journal = [
            json.loads(row[0])
            for row in db.execute(
                "SELECT message_ids FROM telegram_test_parts ORDER BY part_number"
            )
        ]
    assert journal == ([[101], [102, 103], [902]] if summary else [[101], [102, 103]])
    assert calls[0][0] == "sendMessage" and calls[0][1]["chat_id"] == -100999
    if summary:
        assert calls[1][0] == "sendMessage"
    else:
        assert calls[1][0] == "editMessageReplyMarkup"
        assert calls[1][1]["message_id"] == 103
    assert undo_test_digest(data_dir=tmp_path, sender=sender) == (4 if summary else 3)
    assert sender.deleted == ([902, 102, 103, 101] if summary else [102, 103, 101])
