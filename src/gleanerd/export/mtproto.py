"""Publish through the owner-authorized Telegram user session."""

import sqlite3
from asyncio import (
    AbstractEventLoop,
    Runner,
    get_running_loop,
    run_coroutine_threadsafe,
    wait_for,
)
from collections.abc import Awaitable, Collection, Coroutine, Generator
from contextlib import AsyncExitStack, closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from telethon import TelegramClient
from telethon.errors import FloodWaitError, RPCError
from telethon.tl.functions.messages import MarkDialogUnreadRequest, SendReactionRequest
from telethon.tl.types import (
    Channel,
    InputDialogPeer,
    Message,
    MessageEntityCode,
    MessageEntityPre,
    MessageMediaDocument,
    MessageMediaPhoto,
    ReactionCustomEmoji,
    ReactionEmoji,
)
from telethon.utils import get_input_peer

from gleanerd.config import ConfigError, Destination
from gleanerd.diagnostics import describe
from gleanerd.export.telegram import (
    RejectDelivery,
    RetryDelivery,
    TelegramAuthenticationError,
    UncertainDelivery,
)
from gleanerd.sources.telegram import TelegramSourceError, open_user_client

_TIMEOUT = 30


class MtprotoSender:
    def __init__(
        self,
        runner: Runner | _LoopRunner,
        client: TelegramClient,
        destinations: Collection[Destination],
    ):
        self._runner = runner
        self._client = client
        self._destinations = frozenset(destinations)
        self._output_channels: dict[Destination, Channel] = {}

    def send(self, destination: Destination, html: str, /) -> int:
        channel = self._destination(destination)
        message = self._call(
            self._client.send_message(
                channel, html, parse_mode="html", link_preview=False
            )
        )
        message_id = _positive_message_id(message)
        if message_id is None:
            raise UncertainDelivery("Telegram did not confirm the MTProto message ID.")
        return message_id

    def reply(self, destination: Destination, reply_to: int, html: str, /) -> int:
        """Send a message in reply to an existing message of the channel."""
        channel = self._destination(destination)
        message = self._call(
            self._client.send_message(
                channel, html, parse_mode="html", link_preview=False, reply_to=reply_to
            )
        )
        message_id = _positive_message_id(message)
        if message_id is None:
            raise UncertainDelivery("Telegram did not confirm the MTProto message ID.")
        return message_id

    def read_reactions(
        self, destination: Destination, message_ids: tuple[int, ...], /
    ) -> dict[int, str | None]:
        """Read the session owner's latest reaction to existing channel messages."""
        if not message_ids:
            return {}
        channel = self._destination(destination)
        fetched = self._call(
            self._client.get_messages(channel, ids=list(message_ids)), reading=True
        )
        if not isinstance(fetched, list):
            raise RetryDelivery(
                "Telegram did not confirm the requested output messages."
            )
        requested = set(message_ids)
        readings = {
            message.id: own_reaction(message)
            for message in fetched
            if isinstance(message, Message) and message.id in requested
        }
        return {
            message_id: reaction
            for message_id, (readable, reaction) in readings.items()
            if readable
        }

    def send_captioned_media(
        self,
        destination: Destination,
        from_chat_id: int,
        message_ids: tuple[int, ...],
        html: str,
        /,
    ) -> tuple[int, ...]:
        output = self._destination(destination)
        _, media = self._source_media(from_chat_id, message_ids)
        if len(media) == 1:
            results = self._call(
                self._client.send_file(
                    output, media[0], caption=html, parse_mode="html"
                )
            )
        else:
            results = self._call(
                self._client.send_file(
                    output,
                    media,
                    caption=[html, *([""] * (len(media) - 1))],
                    parse_mode="html",
                )
            )
        return _confirmed_attachment_ids(results, len(message_ids))

    def _source_media(
        self, from_chat_id: int, message_ids: tuple[int, ...]
    ) -> tuple[Channel, list[MessageMediaPhoto | MessageMediaDocument]]:
        if (
            not 1 <= len(message_ids) <= 10
            or any(type(mid) is not int or mid <= 0 for mid in message_ids)
            or tuple(sorted(set(message_ids))) != message_ids
        ):
            raise RejectDelivery("Invalid MTProto attachment IDs.")
        source, messages = self._source_messages(from_chat_id, message_ids)
        media = [item for message in messages if (item := _available_media(message))]
        if len(media) != len(message_ids):
            raise RejectDelivery(
                "The Telegram source media is unavailable or restricted."
            )
        groups = {message.grouped_id for message in messages if message is not None}
        if len(message_ids) > 1 and (len(groups) != 1 or None in groups):
            raise RejectDelivery("The Telegram source messages do not form one album.")
        return source, media

    def delete_messages(
        self, destination: int, message_ids: tuple[int, ...], /
    ) -> None:
        if not message_ids or any(
            type(mid) is not int or mid <= 0 for mid in message_ids
        ):
            raise RejectDelivery("Invalid MTProto deletion IDs.")
        channel = self._destination(destination)
        result = self._call(
            self._client.delete_messages(channel, message_ids, revoke=True)
        )
        if not result:
            raise UncertainDelivery("Telegram did not confirm MTProto deletion.")

    def mark_unread(self, destination: Destination, /) -> None:
        """Set Telegram's manual unread mark; it does not change the counter."""
        channel = self._destination(destination)
        peer = InputDialogPeer(get_input_peer(channel))
        if not self._call(self._client(MarkDialogUnreadRequest(peer, unread=True))):
            raise UncertainDelivery("Telegram did not confirm the unread mark.")

    def set_reactions(
        self, destination: Destination, message_id: int, reactions: tuple[str, ...], /
    ) -> None:
        """Set the session owner's reactions on a channel message."""
        chosen: list[ReactionEmoji | ReactionCustomEmoji] = [
            ReactionCustomEmoji(document_id=int(value.removeprefix("custom:")))
            if value.startswith("custom:")
            else ReactionEmoji(emoticon=value)
            for value in reactions
        ]
        channel = self._destination(destination)
        self._call(
            self._client(
                SendReactionRequest(
                    get_input_peer(channel), message_id, reaction=list(chosen)
                )
            )
        )

    def has_standalone(self, peer: int, message_id: int) -> bool:
        try:
            _, (message,) = self._source_messages(peer, (message_id,))
        except RejectDelivery:
            return False
        return (
            message is not None
            and _available_media(message) is not None
            and message.grouped_id is None
        )

    def original_code(self, peer: int, message_id: int) -> str | None:
        try:
            _, (message,) = self._source_messages(peer, (message_id,))
        except RejectDelivery:
            return None
        if message is None or message.noforwards or not message.message:
            return None
        entities = message.entities or ()
        entity = next(
            (item for item in entities if isinstance(item, MessageEntityPre)),
            next(
                (item for item in entities if isinstance(item, MessageEntityCode)), None
            ),
        )
        if entity is None:
            return None
        start = entity.offset * 2
        end = start + entity.length * 2
        return message.message.encode("utf-16-le")[start:end].decode(
            "utf-16-le", errors="replace"
        )

    def _destination(self, destination: Destination) -> Channel:
        if destination not in self._destinations:
            raise RejectDelivery(
                f"MTProto destination {destination} is outside the configured channels."
            )
        channel = self._output_channels.get(destination)
        if channel is None:
            channel = self._channel(destination)
            self._output_channels[destination] = channel
        return channel

    def _channel(self, peer: Destination) -> Channel:
        try:
            channel = self._call(self._client.get_entity(peer), reading=True)
        except ValueError as error:
            raise RejectDelivery(
                f"MTProto could not resolve the Telegram channel {peer}: "
                f"{describe(error)}."
            ) from None
        if not isinstance(channel, Channel) or not channel.broadcast or channel.left:
            title = getattr(channel, "title", None)
            raise RejectDelivery(
                f"MTProto requires an accessible Telegram broadcast channel; "
                f"{peer} ({title!r}) is {type(channel).__name__}"
                f"{', left' if getattr(channel, 'left', False) else ''}."
            )
        return channel

    def _source_messages(
        self, peer: int, message_ids: tuple[int, ...]
    ) -> tuple[Channel, tuple[Message | None, ...]]:
        channel = self._channel(peer)
        if channel.noforwards:
            raise RejectDelivery("Telegram protects media from this source channel.")
        fetched = self._call(
            self._client.get_messages(channel, ids=list(message_ids)), reading=True
        )
        if not isinstance(fetched, list):
            raise RetryDelivery(
                "Telegram did not confirm the requested source messages."
            )
        by_id = {
            message.id: message for message in fetched if isinstance(message, Message)
        }
        return channel, tuple(by_id.get(mid) for mid in message_ids)

    def _call[T](self, request: Awaitable[T], *, reading: bool = False) -> T:
        operation = getattr(request, "__qualname__", type(request).__name__)
        cause = "no reply"
        try:
            return self._runner.run(wait_for(request, timeout=_TIMEOUT))
        except FloodWaitError as error:
            raise RetryDelivery(
                f"Telegram asked to wait {error.seconds} s ({operation}).",
                retry_after=error.seconds,
            ) from None
        except RPCError as error:
            cause = describe(error)
            if error.code == 401:
                raise TelegramAuthenticationError(
                    f"Telegram rejected the MTProto user session ({operation}: {cause})."
                ) from None
            if isinstance(error.code, int) and 400 <= error.code < 500:
                raise RejectDelivery(
                    f"Telegram rejected the MTProto operation ({operation}: {cause})."
                ) from None
            if reading:
                raise RetryDelivery(
                    f"Telegram MTProto could not read the channel ({operation}: {cause})."
                ) from None
        except (OSError, EOFError) as error:
            cause = describe(error)
            if reading:
                raise RetryDelivery(
                    f"Telegram MTProto could not read the channel ({operation}: {cause})."
                ) from None
        raise UncertainDelivery(
            f"Telegram did not confirm the MTProto operation ({operation}: {cause})."
        )


_VARIATION_SELECTOR = "\ufe0f"


def own_reaction(message: Message) -> tuple[bool, str | None]:
    """Whether the reactions are readable, and the reader's latest one."""
    reactions = message.reactions
    if reactions is None:
        return True, None
    if reactions.min or reactions.reactions_as_tags:
        return False, None
    latest: tuple[int, str] | None = None
    for result in reactions.results:
        if result.chosen_order is None:
            continue
        reaction = result.reaction
        if isinstance(reaction, ReactionEmoji):
            code = reaction.emoticon.replace(_VARIATION_SELECTOR, "")
        elif isinstance(reaction, ReactionCustomEmoji):
            code = f"custom:{reaction.document_id}"
        else:
            return False, None
        if latest is None or result.chosen_order > latest[0]:
            latest = (result.chosen_order, code)
    return True, latest[1] if latest else None


def _positive_message_id(message: object) -> int | None:
    message_id = getattr(message, "id", None)
    if type(message_id) is int and message_id > 0:
        return message_id
    return None


def _confirmed_attachment_ids(results: object, expected: int) -> tuple[int, ...]:
    messages = results if isinstance(results, list) else [results]
    confirmed = tuple(
        dict.fromkeys(
            mid for item in messages if (mid := _positive_message_id(item)) is not None
        )
    )
    if not confirmed or len(confirmed) > expected:
        raise UncertainDelivery("Telegram did not confirm MTProto attachment IDs.")
    return confirmed


def _available_media(
    message: Message | None,
) -> MessageMediaPhoto | MessageMediaDocument | None:
    if (
        message is not None
        and not message.noforwards
        and isinstance(message.media, (MessageMediaPhoto, MessageMediaDocument))
        and not message.media.ttl_seconds
    ):
        return message.media
    return None


class _LoopRunner:
    """Run coroutines on the listener's event loop from an export thread."""

    def __init__(self, loop: AbstractEventLoop) -> None:
        self._loop = loop

    def run[T](self, coroutine: Coroutine[object, object, T]) -> T:
        if self._loop.is_closed():
            coroutine.close()
            raise OSError("The Telegram listener has stopped.")
        try:
            running = get_running_loop()
        except RuntimeError:
            running = None
        if running is self._loop:
            coroutine.close()
            raise RuntimeError("Run MTProto export in a worker thread of the listener.")
        return run_coroutine_threadsafe(coroutine, self._loop).result()


_shared: tuple[TelegramClient, AbstractEventLoop] | None = None


@contextmanager
def share_listener_client(
    client: TelegramClient, loop: AbstractEventLoop
) -> Generator[None]:
    """Let exports in this process use the listener's connected session."""
    global _shared
    _shared = (client, loop)
    try:
        yield
    finally:
        _shared = None


@contextmanager
def open_mtproto_sender(
    data_dir: Path, destinations: Collection[Destination]
) -> Generator[MtprotoSender]:
    """Use the listener's client when it runs here, else a private session snapshot.

    One process holds the session at a time: a second connection with the
    same authorization key risks Telegram revoking it.
    """
    if _shared is not None:
        client, loop = _shared
        yield MtprotoSender(_LoopRunner(loop), client, destinations)
        return
    with _own_mtproto_sender(data_dir, destinations) as sender:
        yield sender


@contextmanager
def _own_mtproto_sender(
    data_dir: Path, destinations: Collection[Destination]
) -> Generator[MtprotoSender]:
    """Take a private session snapshot so the reader keeps its own SQLite connection."""
    original = data_dir / "telegram.session"
    with (
        TemporaryDirectory(prefix="gleanerd-mtproto-") as directory,
        Runner() as runner,
    ):
        session = Path(directory) / "telegram.session"
        try:
            if not original.is_file() or original.stat().st_mode & 0o077:
                raise ConfigError(
                    "Provide an existing owner-only Telegram user session."
                )
            session.touch(mode=0o600)
            with (
                closing(
                    sqlite3.connect(f"{original.resolve().as_uri()}?mode=ro", uri=True)
                ) as reader,
                closing(sqlite3.connect(session)) as snapshot,
            ):
                reader.backup(snapshot)
        except (OSError, sqlite3.Error) as error:
            raise ConfigError(
                "Could not read the Telegram user session for MTProto export: "
                f"{type(error).__name__}."
            ) from None

        stack = AsyncExitStack()
        try:
            try:
                client = runner.run(
                    wait_for(
                        stack.enter_async_context(
                            open_user_client(session, receive_updates=False)
                        ),
                        timeout=_TIMEOUT,
                    )
                )
            except (TelegramSourceError, TimeoutError) as error:
                message = str(error) or (
                    f"Telegram MTProto connection timed out after {_TIMEOUT} s."
                )
                raise ConfigError(message) from None
            yield MtprotoSender(runner, client, destinations)
        finally:
            runner.run(stack.aclose())
