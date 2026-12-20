import logging
import os
from asyncio import sleep
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Mapping,
    Sequence,
)
from collections.abc import Set as AbstractSet
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from sqlite3 import (
    SQLITE_BUSY,
    SQLITE_LOCKED,
    Connection,
    IntegrityError,
    OperationalError,
)
from sqlite3 import Error as DatabaseError
from typing import Any, Protocol

from telethon import TelegramClient, events, utils
from telethon.errors import FloodWaitError, RPCError
from telethon.tl.functions.messages import GetPeerDialogsRequest
from telethon.tl.types import (
    Channel,
    InputDialogPeer,
    Message,
    MessageEmpty,
    MessageEntityTextUrl,
    MessageMediaDocument,
    MessageMediaPhoto,
    MessageService,
    PeerChannel,
)

from gleanerd.config import Destination, TelegramHistory
from gleanerd.diagnostics import describe, log
from gleanerd.publications import AlbumMember, Publication
from gleanerd.storage import (
    Source,
    clear_fetch_failure,
    read_history_cursor,
    record_fetch_failure,
    record_fetch_success,
    save_publication,
    save_source,
    source_retry_at,
    store_history_page,
)

_DATABASE_RETRY_SECONDS = 5


class TelegramSourceError(RuntimeError):
    """An operator-facing error without credentials or message content."""


@dataclass(frozen=True)
class DialogState:
    """A joined broadcast channel as the reader's dialog list shows it."""

    channel: Channel
    top_id: int
    read_through: int | None


class DialogClient(Protocol):
    def iter_dialogs(self) -> AsyncIterator[Any]: ...


async def read_dialogs(client: DialogClient) -> dict[int, DialogState]:
    """Every joined broadcast channel with its newest post and read position.

    The dialog list comes in pages of 100 dialogs, so this replaces a
    request per channel at start. Each channel keyed by its ID.
    """
    states = {}
    async for dialog in client.iter_dialogs():
        channel = dialog.entity
        if not isinstance(channel, Channel) or not channel.broadcast or channel.left:
            continue
        top = getattr(dialog.message, "id", 0)
        read = getattr(dialog.dialog, "read_inbox_max_id", None)
        states[channel.id] = DialogState(
            channel,
            top if type(top) is int else 0,
            read if type(read) is int and read >= 0 else None,
        )
    return states


def _known_channel(
    reference: Destination, dialogs: Mapping[int, DialogState]
) -> Channel | None:
    if isinstance(reference, int):
        state = dialogs.get(utils.resolve_id(reference)[0])
        return state.channel if state else None
    name = reference.removeprefix("@").lower()
    for state in dialogs.values():
        usernames = {state.channel.username or ""} | {
            item.username for item in state.channel.usernames or ()
        }
        if name in {username.lower() for username in usernames}:
            return state.channel
    return None


class EntityClient(Protocol):
    async def get_entity(self, reference: Destination, /) -> object: ...


class HistoryClient(Protocol):
    async def get_messages(
        self,
        channel: Channel,
        /,
        *,
        limit: int,
        min_id: int,
        reverse: bool,
        offset_id: int = 0,
    ) -> object: ...


class ChannelClient(EntityClient, HistoryClient, Protocol):
    def add_event_handler(
        self,
        callback: Callable[[events.NewMessage.Event], Awaitable[None]],
        event: events.NewMessage | events.MessageEdited,
        /,
    ) -> None: ...


@asynccontextmanager
async def open_user_client(
    session: Path, *, receive_updates: bool = True
) -> AsyncGenerator[TelegramClient]:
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

    library_logger = logging.getLogger("telethon")
    library_logger.propagate = False
    if not library_logger.handlers:
        library_logger.addHandler(logging.NullHandler())
    client = TelegramClient(
        str(session),
        api_id,
        api_hash,
        sequential_updates=True,
        flood_sleep_threshold=0,
        receive_updates=receive_updates,
    )
    try:
        await client.connect()
        if not await client.is_user_authorized() or await client.is_bot():
            raise TelegramSourceError(
                "Sign in to the Telethon session as a Telegram user."
            )
        yield client
    except (OSError, RPCError) as error:
        raise TelegramSourceError(
            "Telegram is unavailable or the session cannot access it: "
            f"{describe(error)}"
        ) from None
    finally:
        await client.disconnect()


async def wait_for_disconnect(client: TelegramClient) -> bool:
    try:
        await client.run_until_disconnected()
    except (OSError, RPCError) as error:
        log(
            "telegram_listener",
            f"Telegram listener disconnected: {describe(error)}",
            level="ERROR",
        )
        return False
    return True


def channel_destinations(channel: Channel) -> set[Destination]:
    aliases: set[Destination] = {
        f"@{alias.username.lower()}"
        for alias in channel.usernames or ()
        if alias.active
    }
    if channel.username:
        aliases.add(f"@{channel.username.lower()}")
    aliases.add(utils.get_peer_id(channel))
    return aliases


async def resolve_channels(
    client: EntityClient,
    inputs: Mapping[str, Destination],
    outputs: AbstractSet[Destination],
    dialogs: Mapping[int, DialogState] | None = None,
) -> dict[str, Channel]:
    """Resolve source channels, taking known dialogs without a request."""
    selected = {}
    seen = set()
    for source_id, reference in inputs.items():
        if reference in outputs:
            continue
        try:
            channel = _known_channel(reference, dialogs or {}) or (
                await client.get_entity(reference)
            )
        except ValueError:
            raise TelegramSourceError(
                f"Cannot resolve Telegram source '{source_id}' in the user session."
            ) from None
        if not isinstance(channel, Channel) or not channel.broadcast or channel.left:
            raise TelegramSourceError(
                f"Source '{source_id}' must be a broadcast channel joined by the user."
            )
        if not channel_destinations(channel).isdisjoint(outputs):
            continue
        if channel.id in seen:
            raise TelegramSourceError(
                f"Source '{source_id}' duplicates another Telegram input channel."
            )
        seen.add(channel.id)
        selected[source_id] = channel
    return selected


def _hidden_links(message: Message) -> tuple[str, ...]:
    """Targets of text links such as «here», which `message.message` lacks."""
    found: dict[str, None] = {}
    for entity in message.entities or ():
        if isinstance(entity, MessageEntityTextUrl):
            url = entity.url.strip()
            if url.lower().startswith(("http://", "https://")):
                found[url] = None
    return tuple(found)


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
    album = None
    if message.grouped_id is not None:
        blocked = None
        if channel.noforwards or message.noforwards:
            blocked = "protected"
        elif not isinstance(message.media, (MessageMediaPhoto, MessageMediaDocument)):
            blocked = "unsupported"
        elif message.media.ttl_seconds:
            blocked = "ephemeral"
        album = AlbumMember(message.grouped_id, utils.get_peer_id(peer), blocked)
    if not text and not forward and not message.edit_date and not album:
        return None

    original = channel.username or f"c/{channel.id}"
    forward_reference = forward_title = None
    if forward and isinstance(forward.from_id, PeerChannel) and forward.channel_post:
        forward_reference = (
            f"https://t.me/c/{forward.from_id.channel_id}/{forward.channel_post}"
        )
        # Telegram sends the origin channel with the message, even unsubscribed.
        origin = getattr(getattr(message, "forward", None), "chat", None)
        forward_title = (getattr(origin, "title", None) or "").strip() or None

    return Publication(
        source_id=source_id,
        links=_hidden_links(message),
        native_id=str(message.id),
        text=text,
        retrieved_at=retrieved_at,
        published_at=message.date,
        original_url=f"https://t.me/{original}/{message.id}",
        forward_reference=forward_reference,
        forward_title=forward_title,
        source_updated_at=message.edit_date or message.date,
        album=album,
        has_media=album is not None
        or isinstance(message.media, (MessageMediaPhoto, MessageMediaDocument)),
    )


def register_updates(
    client: ChannelClient,
    channels: Mapping[str, Channel],
    persist: Callable[[Publication], object],
) -> None:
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
                log(
                    "telegram_ingestion",
                    f"Could not store a Telegram post from source '{source_id}'. Check the application database.",
                    level="ERROR",
                    source_id=channel.id,
                    source_title=channel.title,
                )

    peers = [utils.get_peer_id(channel) for channel in channels.values()]
    client.add_event_handler(receive, events.NewMessage(chats=peers))
    client.add_event_handler(receive, events.MessageEdited(chats=peers))


async def _history_page(
    client: HistoryClient,
    source_id: str,
    channel: Channel,
    *,
    limit: int,
    min_id: int,
    reverse: bool,
    offset_id: int = 0,
) -> Sequence[object]:
    while True:
        try:
            page = await client.get_messages(
                channel,
                limit=limit,
                min_id=min_id,
                reverse=reverse,
                offset_id=offset_id,
            )
        except FloodWaitError as error:
            log(
                "telegram_history",
                f"Telegram asked to wait {error.seconds} s reading the history of "
                f"'{source_id}'; reading goes on after it.",
                level="WARN",
                source_id=channel.id,
                source_title=channel.title,
            )
            await sleep(error.seconds)
            continue
        if not isinstance(page, Sequence):
            raise TelegramSourceError(
                f"Telegram did not return a history page for '{source_id}'."
            )
        return page


def _message_ids(page: Sequence[object]) -> list[int]:
    return [
        message.id
        for message in page
        if isinstance(message, (Message, MessageService, MessageEmpty))
    ]


async def _import_latest(
    client: HistoryClient,
    db: Connection,
    source_id: str,
    channel: Channel,
    *,
    page_size: int,
    initial: int,
    initial_hours: int,
    now: datetime,
    read_through: int | None = None,
) -> int:
    """Save the first position, importing the configured recent posts.

    ``read_through`` is the newest post the reader has read in Telegram;
    older posts are not imported.
    """
    cutoff = now - timedelta(hours=initial_hours) if initial_hours else None
    unread = read_through is not None
    importing = bool(initial or cutoff or unread)
    collected: list[object] = []
    newest = 0
    remaining = initial or (None if cutoff or unread else 1)
    offset_id = 0
    while True:
        limit = page_size if remaining is None else min(page_size, remaining)
        page = await _history_page(
            client,
            source_id,
            channel,
            limit=limit,
            min_id=0,
            reverse=False,
            offset_id=offset_id,
        )
        ids = _message_ids(page)
        newest = max(newest, *ids, 0)
        recent = [
            message
            for message in page
            if (
                cutoff is None
                or (
                    isinstance(message, Message)
                    and message.date is not None
                    and message.date >= cutoff
                )
            )
            and (read_through is None or getattr(message, "id", 0) > read_through)
        ]
        collected.extend(recent)
        if len(page) < limit or not ids or len(recent) < len(page):
            break
        if remaining is not None:
            remaining -= len(page)
            if not remaining:
                break
        offset_id = min(ids)

    retrieved_at = datetime.now(UTC)
    publications = (
        publication
        for message in (collected if importing else ())
        if isinstance(message, Message)
        and (
            publication := publication_from_message(
                source_id, channel, message, retrieved_at
            )
        )
        is not None
    )
    return store_history_page(
        db,
        source_id,
        previous=None,
        covered_through=newest,
        publications=publications,
    )


async def reconcile_history(
    client: HistoryClient,
    db: Connection,
    source_id: str,
    channel: Channel,
    *,
    page_size: int = TelegramHistory.page_size,
    initial: int = TelegramHistory.initial,
    initial_hours: int = TelegramHistory.initial_hours,
    now: datetime | None = None,
    read_through: int | None = None,
) -> int:
    """Store posts newer than the saved position, or start one.

    ``read_through`` limits a first import to posts unread in Telegram.
    """
    if not 1 <= page_size <= 100:
        raise ValueError("Telegram history page size must be between 1 and 100.")
    if initial < 0:
        raise ValueError("Telegram initial history must be zero or more.")

    cursor = read_history_cursor(db, source_id)
    if cursor is None:
        return await _import_latest(
            client,
            db,
            source_id,
            channel,
            page_size=page_size,
            initial=initial,
            initial_hours=initial_hours,
            now=now or datetime.now(UTC),
            read_through=read_through,
        )

    received = 0
    while True:
        page = await _history_page(
            client, source_id, channel, limit=page_size, min_id=cursor, reverse=True
        )
        highest_id = max(_message_ids(page), default=cursor)
        if highest_id <= cursor:
            return received
        retrieved_at = datetime.now(UTC)
        publications = (
            publication
            for message in page
            if isinstance(message, Message)
            and message.id > cursor
            and (
                publication := publication_from_message(
                    source_id, channel, message, retrieved_at
                )
            )
            is not None
        )
        received += store_history_page(
            db,
            source_id,
            previous=cursor,
            covered_through=highest_id,
            publications=publications,
        )
        if len(page) < page_size:
            return received
        cursor = highest_id


async def unread_after(
    client: TelegramClient, source_id: str, channel: Channel
) -> int | None:
    """The newest post the reader has read in this channel, if Telegram says."""
    try:
        peer = InputDialogPeer(utils.get_input_peer(channel))
        reply = await client(GetPeerDialogsRequest([peer]))
    except (RPCError, TypeError) as error:
        log(
            "telegram_history",
            f"Telegram source '{source_id}' ({channel.id} "
            f"'{getattr(channel, 'title', '')}'): read position unknown, "
            f"importing by time and count only. {describe(error)}",
            level="WARN",
            source_id=channel.id,
            source_title=channel.title,
        )
        return None
    dialogs = getattr(reply, "dialogs", None) or ()
    position = getattr(dialogs[0], "read_inbox_max_id", None) if dialogs else None
    return position if type(position) is int and position >= 0 else None


async def watch_channel(
    client: ChannelClient,
    db: Connection,
    source_id: str,
    reference: Destination,
    outputs: AbstractSet[Destination],
    claimed_channels: set[int],
    retry_delay: timedelta,
    history: TelegramHistory,
    *,
    dialogs: Mapping[int, DialogState] | None = None,
) -> None:
    """Subscribe to a source channel and read the posts it missed.

    ``dialogs`` from ``read_dialogs`` spare a request per channel: a known
    channel is not resolved again and its history is read only when it has
    posts after the saved position.
    """
    dialogs = dialogs or {}
    channel = None
    resolved = None
    pending_failure: tuple[str, datetime] | None = None
    while True:
        try:
            if pending_failure is not None:
                message, retry_at = pending_failure
                record_fetch_failure(
                    db, source_id, kind="telegram", error=message, retry_at=retry_at
                )
                pending_failure = None
            retry_at = source_retry_at(db, source_id)
            now = datetime.now(UTC)
            if retry_at is not None and retry_at > now:
                await sleep((retry_at - now).total_seconds())

            try:
                if channel is None:
                    selected = await resolve_channels(
                        client, {source_id: reference}, outputs, dialogs
                    )
                    resolved = selected.get(source_id)
                    if resolved is None:
                        clear_fetch_failure(db, source_id)
                        return
                    if resolved.id in claimed_channels:
                        raise TelegramSourceError(
                            "Telegram channel is already configured under another source key."
                        )
                    try:
                        save_source(
                            db,
                            Source(
                                source_id,
                                "telegram",
                                str(resolved.id),
                                title=resolved.title,
                            ),
                        )
                    except ValueError as error:
                        raise TelegramSourceError(str(error)) from None
                    except IntegrityError:
                        raise TelegramSourceError(
                            "Telegram channel is already registered. Keep its original source key."
                        ) from None
                    claimed_channels.add(resolved.id)
                    register_updates(
                        client, selected, lambda item: save_publication(db, item)
                    )
                    channel = resolved
                cursor = read_history_cursor(db, source_id)
                state = dialogs.get(channel.id)
                if cursor is not None and (
                    not history.catch_up
                    or (state is not None and state.top_id <= cursor)
                ):
                    record_fetch_success(db, source_id, datetime.now(UTC))
                    return
                read_mark = (
                    None
                    if not history.unread or cursor is not None
                    else state.read_through
                    if state is not None
                    else await unread_after(client, source_id, channel)
                    if isinstance(client, TelegramClient)
                    else None
                )
                await reconcile_history(
                    client,
                    db,
                    source_id,
                    channel,
                    page_size=history.page_size,
                    initial=history.initial,
                    initial_hours=history.initial_hours,
                    read_through=read_mark,
                )
            except FloodWaitError as error:
                target = channel or resolved
                log(
                    "telegram_history",
                    f"Telegram source '{source_id}' waits {error.seconds} s after a "
                    "Telegram flood limit.",
                    level="WARN",
                    source_id=target.id if target else source_id,
                    source_title=target.title if target else None,
                )
                pending_failure = (
                    f"Telegram requested a delay of {error.seconds} s.",
                    datetime.now(UTC) + timedelta(seconds=error.seconds),
                )
            except (OSError, RPCError, TelegramSourceError) as error:
                message = (
                    str(error)
                    if isinstance(error, TelegramSourceError)
                    else f"Telegram fetch failed: {describe(error)}"
                )
                target = channel or resolved
                log(
                    "telegram_history",
                    f"Telegram source '{source_id}' was not read; retried in "
                    f"{retry_delay}. {message}",
                    level="WARN",
                    source_id=target.id if target else source_id,
                    source_title=target.title if target else None,
                )
                pending_failure = (message, datetime.now(UTC) + retry_delay)
            else:
                record_fetch_success(db, source_id, datetime.now(UTC))
                return
        except OperationalError as error:
            code = getattr(error, "sqlite_errorcode", None)
            if code is None or code & 0xFF not in (SQLITE_BUSY, SQLITE_LOCKED):
                raise
            target = channel or resolved
            log(
                "telegram_history",
                f"Telegram source '{source_id}': "
                f"SQLite {type(error).__name__}: {error}; "
                f"retrying in {_DATABASE_RETRY_SECONDS} s.",
                level="WARN",
                source_id=target.id if target else source_id,
                source_title=target.title if target else None,
            )
            await sleep(_DATABASE_RETRY_SECONDS)
