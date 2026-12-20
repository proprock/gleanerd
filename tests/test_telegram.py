import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from telethon.errors import FloodWaitError
from telethon.tl.types import (
    Channel,
    ChatPhotoEmpty,
    Message,
    MessageEntityTextUrl,
    MessageEntityUrl,
    MessageFwdHeader,
    MessageMediaDocument,
    MessageMediaPhoto,
    MessageMediaWebPage,
    PeerChannel,
    WebPageEmpty,
)

from gleanerd.storage import (
    Source,
    open_database,
    pending_publications,
    save_publication,
    save_source,
)

_PUBLISHED = datetime(2026, 12, 1, tzinfo=UTC)


_RECEIVED = datetime(2026, 12, 10, tzinfo=UTC)


def _channel(channel_id, username=None):
    return Channel(
        id=channel_id,
        title="Synthetic fixture",
        date=_PUBLISHED,
        photo=ChatPhotoEmpty(),
        broadcast=True,
        username=username,
    )


@pytest.mark.parametrize(
    ("media", "attached"),
    [
        (None, False),
        (MessageMediaWebPage(WebPageEmpty(42)), False),
        (MessageMediaPhoto(), True),
        (MessageMediaDocument(), True),
        (MessageMediaDocument(video=True), True),
    ],
)
def test_message_attachment_flag_ignores_link_previews(media, attached):
    from gleanerd.sources.telegram import publication_from_message

    channel = _channel(1234)
    post = Message(8, PeerChannel(channel.id), _PUBLISHED, "Caption", media=media)
    publication = publication_from_message("private", channel, post, _RECEIVED)
    assert publication is not None
    assert publication.has_media is attached


def test_hidden_link_targets_are_kept_and_visible_ones_are_not_repeated():
    from gleanerd.sources.telegram import publication_from_message

    channel = _channel(1234)
    text = "Take it here, or here https://example.org/a"
    entities = [
        MessageEntityTextUrl(8, 4, "https://github.com/example/repo"),
        MessageEntityTextUrl(16, 4, "https://github.com/example/repo"),
        MessageEntityTextUrl(0, 4, "tg://resolve?domain=example"),
        MessageEntityUrl(21, 21),
    ]
    post = Message(8, PeerChannel(channel.id), _PUBLISHED, text, entities=entities)

    publication = publication_from_message("private", channel, post, _RECEIVED)

    assert publication is not None
    assert publication.links == ("https://github.com/example/repo",)


def test_edited_private_caption_replaces_existing_publication(tmp_path):
    from gleanerd.sources.telegram import publication_from_message

    channel = _channel(1234)
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("private", "telegram", "1234"))
        for caption, edited_at in (
            ("Caption", None),
            ("Corrected caption", _RECEIVED),
        ):
            post = Message(
                8, PeerChannel(channel.id), _PUBLISHED, caption, edit_date=edited_at
            )
            publication = publication_from_message("private", channel, post, _RECEIVED)
            assert publication is not None
            save_publication(db, publication)

        (item,) = pending_publications(db, limit=10)
        assert item.revision == 2
        assert item.publication.text == "Corrected caption"
        assert item.publication.original_url == "https://t.me/c/1234/8"
        assert item.publication.published_at == _PUBLISHED
        assert item.publication.retrieved_at == _RECEIVED


def test_forward_preserves_comment_and_own_link_when_origin_is_hidden():
    from gleanerd.sources.telegram import publication_from_message

    channel = _channel(1234, "example_public")
    post = Message(
        12,
        PeerChannel(channel.id),
        _PUBLISHED,
        "An editor's comment",
        fwd_from=MessageFwdHeader(_PUBLISHED, from_name="Unavailable origin"),
    )
    publication = publication_from_message("public", channel, post, _RECEIVED)
    assert publication is not None
    assert publication.text == "An editor's comment"
    assert publication.original_url == "https://t.me/example_public/12"
    assert publication.forward_reference is None


def test_known_forward_retains_both_references():
    from gleanerd.sources.telegram import publication_from_message

    channel = _channel(1234, "example_public")
    post = Message(
        13,
        PeerChannel(channel.id),
        _PUBLISHED,
        "A comment",
        fwd_from=MessageFwdHeader(
            _PUBLISHED, from_id=PeerChannel(5678), channel_post=99
        ),
    )
    publication = publication_from_message("public", channel, post, _RECEIVED)
    assert publication is not None
    assert publication.original_url == "https://t.me/example_public/13"
    assert publication.forward_reference == "https://t.me/c/5678/99"
    assert publication.text == "A comment"


def test_forward_keeps_the_title_of_an_unsubscribed_origin_channel():
    from telethon import utils

    from gleanerd.sources.telegram import publication_from_message

    channel = _channel(1234, "example_public")
    origin = Channel(
        id=5678,
        title="Ivan Petrov",
        date=_PUBLISHED,
        photo=ChatPhotoEmpty(),
        broadcast=True,
    )
    post = Message(
        13,
        PeerChannel(channel.id),
        _PUBLISHED,
        "A comment",
        fwd_from=MessageFwdHeader(
            _PUBLISHED, from_id=PeerChannel(origin.id), channel_post=99
        ),
    )
    # Telethon attaches the entities Telegram sent with the message.
    post._finish_init(
        SimpleNamespace(_self_id=0, _mb_entity_cache={}),
        {utils.get_peer_id(origin): origin},
        None,
    )
    publication = publication_from_message("public", channel, post, _RECEIVED)
    assert publication is not None
    assert publication.forward_title == "Ivan Petrov"


def test_output_channel_is_excluded_after_resolving_input_alias():
    from gleanerd.sources.telegram import resolve_channels

    class FixtureClient:
        async def get_entity(self, reference):
            return {
                "@example_public": _channel(1234, "example_public"),
                -1000000005678: _channel(5678, "example_output"),
            }[reference]

    selected = asyncio.run(
        resolve_channels(
            FixtureClient(),
            {"input": "@example_public", "output_alias": -1000000005678},
            {"@example_output"},
        )
    )
    assert [(source_id, channel.id) for source_id, channel in selected.items()] == [
        ("input", 1234)
    ]


@pytest.mark.parametrize("channel_setup_fails", [False, True])
def test_cli_listener_registers_new_messages_and_edits(
    tmp_path, monkeypatch, channel_setup_fails
):
    from telethon import events

    from gleanerd.app import main
    from gleanerd.config import ConfigError

    if channel_setup_fails:

        async def failing_setup(*args, **kwargs):
            raise ConfigError("Telegram did not confirm the channel.")

        # Output channel setup never stops reading news.
        monkeypatch.setattr("gleanerd.app.ensure_topic_channels", failing_setup)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TELEGRAM_API_ID", "123")
    monkeypatch.setenv("TELEGRAM_API_HASH", "fixture")
    session = tmp_path / ".local" / "telegram.session"
    session.parent.mkdir()
    session.touch(mode=0o600)
    config_path = tmp_path / "input.toml"
    config_path.write_text("""
        [sources.input]
        kind = "telegram"
        channel = "example_public"
    """)
    handlers = []

    class FixtureClient:
        def __init__(self, path, api_id, api_hash, **kwargs):
            assert (path, api_id, api_hash) == (
                str(session.relative_to(tmp_path)),
                123,
                "fixture",
            )
            assert kwargs["sequential_updates"]

        async def connect(self):
            pass

        async def disconnect(self):
            pass

        async def is_user_authorized(self):
            return True

        async def is_bot(self):
            return False

        async def iter_dialogs(self):
            # The channel is not among the dialogs: it is resolved on its own.
            for _ in ():
                yield

        async def get_entity(self, reference):
            assert reference == "@example_public"
            return _channel(1234, "example_public")

        def add_event_handler(self, handler, builder):
            handlers.append((handler, builder))

        async def get_messages(self, channel, *, limit, min_id, reverse, offset_id=0):
            assert min_id == 0 and not reverse and offset_id == 0
            assert channel.id == 1234
            # The default first import reads back a day, a page at a time.
            assert limit == 50
            return []

        async def run_until_disconnected(self):
            await asyncio.sleep(0)
            assert type(handlers[0][1]) is events.NewMessage
            assert type(handlers[1][1]) is events.MessageEdited
            for (handler, _), body in zip(
                handlers, ("Caption", "Edited caption"), strict=True
            ):
                await handler(
                    SimpleNamespace(
                        message=Message(12, PeerChannel(1234), _PUBLISHED, body)
                    )
                )
            await handlers[0][0](
                SimpleNamespace(
                    message=Message(13, PeerChannel(5678), _PUBLISHED, "Unselected")
                )
            )

    monkeypatch.setattr("gleanerd.sources.telegram.TelegramClient", FixtureClient)

    assert main(["--config", str(config_path), "--listen-telegram"]) == 0

    with closing(open_database(session.parent / "gleanerd.sqlite3")) as db:
        (item,) = pending_publications(db, limit=10)
        assert item.publication.native_id == "12"
        assert item.publication.text == "Edited caption"
        assert (
            db.execute("SELECT title FROM sources WHERE id='input'").fetchone()[0]
            == "Synthetic fixture"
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
            async def get_messages(
                self, channel, *, limit, min_id, reverse, offset_id=0
            ):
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
            async def get_messages(
                self, channel, *, limit, min_id, reverse, offset_id=0
            ):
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


class _NewestFirstClient:
    """Serves posts 1..newest newest first, as Telegram pages without a cursor."""

    def __init__(self, newest):
        self.newest = newest
        self.requests = []

    async def get_messages(self, channel, *, limit, min_id, reverse, offset_id=0):
        assert channel is _CHANNEL and min_id == 0 and not reverse
        self.requests.append((limit, offset_id))
        top = (offset_id or self.newest + 1) - 1
        return [_post(number) for number in range(top, max(top - limit, 0), -1)]


def _first_import(tmp_path, client, **settings):
    from gleanerd.sources.telegram import reconcile_history
    from gleanerd.storage import read_history_cursor

    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("news", "telegram", "1234"))
        received = asyncio.run(
            reconcile_history(client, db, "news", _CHANNEL, **settings)
        )
        stored = sorted(
            int(row.publication.native_id) for row in pending_publications(db, limit=50)
        )
        return received, read_history_cursor(db, "news"), stored


def test_first_history_import_of_zero_only_saves_the_position(tmp_path):
    client = _NewestFirstClient(20)

    assert _first_import(tmp_path, client, page_size=5, initial_hours=0, initial=0) == (
        0,
        20,
        [],
    )
    assert client.requests == [(1, 0)]


def test_first_history_import_within_one_page_reads_latest_posts(tmp_path):
    client = _NewestFirstClient(20)

    assert _first_import(tmp_path, client, page_size=5, initial_hours=0, initial=3) == (
        3,
        20,
        [18, 19, 20],
    )
    assert client.requests == [(3, 0)]


def test_first_history_import_pages_back_until_the_initial_count(tmp_path):
    client = _NewestFirstClient(20)

    assert _first_import(
        tmp_path, client, page_size=5, initial_hours=0, initial=12
    ) == (
        12,
        20,
        list(range(9, 21)),
    )
    assert client.requests == [(5, 0), (5, 16), (2, 11)]


def test_first_history_import_stops_at_the_start_of_the_channel(tmp_path):
    client = _NewestFirstClient(7)

    assert _first_import(
        tmp_path, client, page_size=5, initial_hours=0, initial=12
    ) == (
        7,
        7,
        list(range(1, 8)),
    )
    assert client.requests == [(5, 0), (5, 3)]


class _HourlyClient(_NewestFirstClient):
    """Post n is published n hours after the fixture date."""

    async def get_messages(self, channel, *, limit, min_id, reverse, offset_id=0):
        page = await super().get_messages(
            channel, limit=limit, min_id=min_id, reverse=reverse, offset_id=offset_id
        )
        for message in page:
            message.date = _DATE + timedelta(hours=message.id)
        return page


_AFTER_POST_20 = _DATE + timedelta(hours=20, minutes=30)


def test_first_history_import_reads_back_the_configured_hours(tmp_path):
    client = _HourlyClient(20)

    assert _first_import(
        tmp_path, client, page_size=5, initial=0, initial_hours=6, now=_AFTER_POST_20
    ) == (6, 20, list(range(15, 21)))
    assert client.requests == [(5, 0), (5, 16)]


def test_initial_count_caps_the_hours_window(tmp_path):
    client = _HourlyClient(20)

    assert _first_import(
        tmp_path, client, page_size=5, initial=3, initial_hours=6, now=_AFTER_POST_20
    ) == (3, 20, [18, 19, 20])


def test_quiet_channel_saves_its_position_without_old_posts(tmp_path):
    client = _HourlyClient(20)
    later = _AFTER_POST_20 + timedelta(days=2)

    assert _first_import(
        tmp_path, client, page_size=5, initial=0, initial_hours=6, now=later
    ) == (0, 20, [])


def test_unread_first_import_skips_posts_the_reader_has_read(tmp_path):
    client = _HourlyClient(20)

    assert _first_import(
        tmp_path,
        client,
        page_size=5,
        initial=0,
        initial_hours=6,
        now=_AFTER_POST_20,
        read_through=17,
    ) == (3, 20, [18, 19, 20])
    assert client.requests == [(5, 0)]


def test_unread_first_import_keeps_the_count_and_hours_limits(tmp_path):
    client = _HourlyClient(20)

    assert _first_import(
        tmp_path,
        client,
        page_size=5,
        initial=2,
        initial_hours=6,
        now=_AFTER_POST_20,
        read_through=10,
    ) == (2, 20, [19, 20])
    (tmp_path / "hours").mkdir()
    assert _first_import(
        tmp_path / "hours",
        _HourlyClient(20),
        page_size=5,
        initial=0,
        initial_hours=3,
        now=_AFTER_POST_20,
        read_through=10,
    ) == (3, 20, [18, 19, 20])


def test_unread_first_import_without_limits_reads_every_unread_post(tmp_path):
    client = _NewestFirstClient(20)

    assert _first_import(
        tmp_path, client, page_size=5, initial=0, initial_hours=0, read_through=8
    ) == (12, 20, list(range(9, 21)))


def test_the_read_position_comes_from_the_reader_dialog():
    from typing import cast

    from telethon import TelegramClient
    from telethon.errors import RPCError
    from telethon.tl.functions.messages import GetPeerDialogsRequest

    from gleanerd.sources.telegram import unread_after

    class Client:
        def __init__(self, reply):
            self.reply = reply

        async def __call__(self, request):
            assert isinstance(request, GetPeerDialogsRequest)
            if isinstance(self.reply, Exception):
                raise self.reply
            return self.reply

    channel = Channel(
        1234, "Fixture", ChatPhotoEmpty(), _DATE, broadcast=True, access_hash=5
    )
    dialog = SimpleNamespace(dialogs=[SimpleNamespace(read_inbox_max_id=17)])
    assert (
        asyncio.run(unread_after(cast(TelegramClient, Client(dialog)), "n", channel))
        == 17
    )
    failure = RPCError(None, "CHANNEL_PRIVATE")
    assert (
        asyncio.run(unread_after(cast(TelegramClient, Client(failure)), "n", channel))
        is None
    )


def test_negative_initial_hours_are_rejected():
    from gleanerd.config import ConfigError, telegram_initial_history_hours

    with pytest.raises(ConfigError, match="from 0 to 8760"):
        telegram_initial_history_hours(-1, "telegram.initial_history_hours")


def test_recovery_waits_before_retrying_same_page(tmp_path, monkeypatch):
    from gleanerd.sources.telegram import reconcile_history

    attempts = []

    async def record_wait(seconds):
        attempts.append(("wait", seconds))

    class FixtureClient:
        async def get_messages(self, channel, *, limit, min_id, reverse, offset_id=0):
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
        async def get_messages(self, channel, *, limit, min_id, reverse, offset_id=0):
            assert min_id == 0 and not reverse
            return [_post(11, "Earlier caption")]

    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("news", "telegram", "1234"))
        edit = _post(11, "Live edit", edited_at=_DATE + timedelta(minutes=5))
        publication = publication_from_message("news", _CHANNEL, edit, _DATE)
        assert publication is not None
        save_publication(db, publication)

        assert (
            asyncio.run(
                reconcile_history(FixtureClient(), db, "news", _CHANNEL, initial=1)
            )
            == 0
        )
        (stored,) = pending_publications(db, limit=5)
        assert stored.publication.text == "Live edit"


def test_failed_history_page_leaves_saved_cursor_and_rows_unchanged(tmp_path):
    import sqlite3

    from gleanerd.sources.telegram import reconcile_history
    from gleanerd.storage import read_history_cursor

    class FixtureClient:
        async def get_messages(self, channel, *, limit, min_id, reverse, offset_id=0):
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


class _DialogClient:
    """A fake reader client that only knows its dialogs; other calls fail."""

    def __init__(self, posts=()):
        self.posts = list(posts)
        self.history_reads = []
        self.handlers = []

    async def get_entity(self, reference):
        raise AssertionError("a known channel is not requested again")

    async def get_messages(self, channel, *, limit, min_id, reverse, offset_id=0):
        self.history_reads.append(min_id)
        return [post for post in self.posts if post.id > min_id][:limit]

    def add_event_handler(self, handler, builder):
        self.handlers.append(builder)


def _watch_known(tmp_path, client, *, top, catch_up=True):
    from gleanerd.config import TelegramHistory
    from gleanerd.sources.telegram import DialogState, watch_channel

    path = tmp_path / "test.sqlite3"
    with closing(open_database(path)) as db:
        save_source(db, Source("news", "telegram", "1234", cursor="10"))
        asyncio.run(
            watch_channel(
                client,
                db,
                "news",
                -1000000001234,
                frozenset(),
                set(),
                timedelta(minutes=5),
                TelegramHistory(catch_up=catch_up),
                dialogs={1234: DialogState(_CHANNEL, top_id=top, read_through=None)},
            )
        )
        return [
            item.publication.native_id for item in pending_publications(db, limit=10)
        ]


def test_a_channel_without_new_posts_reads_no_history(tmp_path):
    client = _DialogClient()

    assert _watch_known(tmp_path, client, top=10) == []
    assert client.history_reads == []
    assert len(client.handlers) == 2


def test_a_channel_with_new_posts_reads_after_its_position(tmp_path):
    client = _DialogClient([_post(11), _post(12)])

    assert _watch_known(tmp_path, client, top=12) == ["11", "12"]
    assert client.history_reads == [10]


def test_skipping_catch_up_reads_no_history_and_keeps_the_position(tmp_path):
    from gleanerd.storage import read_history_cursor

    client = _DialogClient([_post(11), _post(12)])

    assert _watch_known(tmp_path, client, top=12, catch_up=False) == []
    assert client.history_reads == []
    assert len(client.handlers) == 2
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        assert read_history_cursor(db, "news") == 10


def test_dialogs_give_each_joined_channel_its_newest_post_and_read_position():
    from gleanerd.sources.telegram import read_dialogs

    group = Channel(77, "Group", ChatPhotoEmpty(), _DATE, megagroup=True)

    class Client:
        async def iter_dialogs(self):
            for entity, top in ((_CHANNEL, 40), (group, 5)):
                yield SimpleNamespace(
                    entity=entity,
                    message=SimpleNamespace(id=top),
                    dialog=SimpleNamespace(read_inbox_max_id=33),
                )

    (state,) = asyncio.run(read_dialogs(Client())).values()
    assert (state.channel.id, state.top_id, state.read_through) == (1234, 40, 33)
