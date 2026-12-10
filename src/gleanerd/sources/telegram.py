import logging
import os
from collections.abc import AsyncGenerator, Callable, Mapping
from collections.abc import Set as AbstractSet
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from telethon import TelegramClient, events, utils
from telethon.errors import RPCError
from telethon.tl.types import Channel, Message, PeerChannel

from gleanerd.config import Destination
from gleanerd.publications import Publication

_logger = logging.getLogger(__name__)


class TelegramSourceError(RuntimeError):
    """An operator-facing error without credentials or message content."""


class EntityClient(Protocol):
    async def get_entity(self, reference: Destination, /) -> object: ...


@asynccontextmanager
async def open_user_client(session: Path) -> AsyncGenerator[TelegramClient]:
    try:
        api_id = int(os.environ.get("TELEGRAM_API_ID", ""))
    except ValueError:
        api_id = 0
    api_hash = os.environ.get("TELEGRAM_API_HASH")
    if api_id <= 0 or not api_hash:
        raise TelegramSourceError("Set TELEGRAM_API_ID and TELEGRAM_API_HASH.")

    if not session.is_file() or session.stat().st_mode & 0o077:
        raise TelegramSourceError(
            "Provide an existing Telethon user session with owner-only permissions."
        )

    logging.getLogger("telethon").propagate = False
    client = TelegramClient(str(session), api_id, api_hash, sequential_updates=True)
    try:
        await client.connect()
        if not await client.is_user_authorized() or await client.is_bot():
            raise TelegramSourceError(
                "Sign in to the Telethon session as a Telegram user."
            )
        yield client
    except OSError, RPCError:
        raise TelegramSourceError(
            "Telegram is unavailable or the session cannot access it."
        ) from None
    finally:
        await client.disconnect()


async def resolve_channels(
    client: EntityClient,
    inputs: Mapping[str, Destination],
    outputs: AbstractSet[Destination],
) -> dict[str, Channel]:
    selected = {}
    seen = set()
    for source_id, reference in inputs.items():
        if reference in outputs:
            continue
        try:
            channel = await client.get_entity(reference)
        except ValueError:
            raise TelegramSourceError(
                f"Cannot resolve Telegram source '{source_id}' in the user session."
            ) from None
        if not isinstance(channel, Channel) or not channel.broadcast or channel.left:
            raise TelegramSourceError(
                f"Source '{source_id}' must be a broadcast channel joined by the user."
            )
        aliases = {
            f"@{alias.username.lower()}"
            for alias in channel.usernames or ()
            if alias.active
        }
        if channel.username:
            aliases.add(f"@{channel.username.lower()}")
        peer_id = utils.get_peer_id(channel)
        if peer_id in outputs or not aliases.isdisjoint(outputs):
            continue
        if channel.id in seen:
            raise TelegramSourceError(
                f"Source '{source_id}' duplicates another Telegram input channel."
            )
        seen.add(channel.id)
        selected[source_id] = channel
    return selected


def publication_from_message(
    source_id: str, channel: Channel, message: Message, retrieved_at: datetime
) -> Publication | None:
    peer = message.peer_id
    if (
        not isinstance(peer, PeerChannel)
        or peer.channel_id != channel.id
        or getattr(message, "action", None)
    ):
        return None

    text = message.message or ""
    forward = message.fwd_from
    if not text and not forward and not message.edit_date:
        return None

    original = channel.username or f"c/{channel.id}"
    forward_reference = None
    if forward and isinstance(forward.from_id, PeerChannel) and forward.channel_post:
        forward_reference = (
            f"https://t.me/c/{forward.from_id.channel_id}/{forward.channel_post}"
        )

    return Publication(
        source_id=source_id,
        native_id=str(message.id),
        text=text,
        retrieved_at=retrieved_at,
        published_at=message.date,
        original_url=f"https://t.me/{original}/{message.id}",
        forward_reference=forward_reference,
    )


def register_updates(
    client: TelegramClient,
    channels: Mapping[str, Channel],
    persist: Callable[[Publication], object],
) -> None:
    from sqlite3 import Error as DatabaseError

    by_id = {
        channel.id: (source_id, channel) for source_id, channel in channels.items()
    }

    async def receive(event: events.NewMessage.Event) -> None:
        message = event.message
        if not isinstance(message, Message) or not isinstance(
            message.peer_id, PeerChannel
        ):
            return
        selected = by_id.get(message.peer_id.channel_id)
        if selected is None:
            return
        source_id, channel = selected
        publication = publication_from_message(
            source_id, channel, message, datetime.now(UTC)
        )
        if publication is not None:
            try:
                persist(publication)
            except DatabaseError:
                _logger.error(
                    "Could not store a Telegram post from source '%s'. Check the application database.",
                    source_id,
                )

    peers = [utils.get_peer_id(channel) for channel in channels.values()]
    client.add_event_handler(receive, events.NewMessage(chats=peers))
    client.add_event_handler(receive, events.MessageEdited(chats=peers))
