import asyncio
from contextlib import closing
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from telethon.tl.types import (
    Channel,
    ChatPhotoEmpty,
    Message,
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


def test_edited_private_caption_replaces_existing_publication(tmp_path):
    from gleanerd.sources.telegram import publication_from_message

    channel = _channel(1234)
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("private", "telegram", "1234"))
        for caption, edited_at in (
            ("Подпись", None),
            ("Исправленная подпись", _RECEIVED),
        ):
            post = Message(
                8, PeerChannel(channel.id), _PUBLISHED, caption, edit_date=edited_at
            )
            publication = publication_from_message("private", channel, post, _RECEIVED)
            assert publication is not None
            save_publication(db, publication)

        (item,) = pending_publications(db, limit=10)
        assert item.revision == 2
        assert item.publication.text == "Исправленная подпись"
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


def test_cli_listener_registers_new_messages_and_edits(tmp_path, monkeypatch):
    from telethon import events

    from gleanerd.app import main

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

        async def get_entity(self, reference):
            assert reference == "@example_public"
            return _channel(1234, "example_public")

        def add_event_handler(self, handler, builder):
            handlers.append((handler, builder))

        async def get_messages(self, channel, *, limit, min_id, reverse):
            assert min_id == 0 and not reverse
            assert channel.id == 1234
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
