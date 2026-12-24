"""Answer the summary button: mark an export's originals read, maybe delete it.

The press under one export's summary marks each source of the news in that
export read up to its newest original, as opening that original from its link
would. Telegram marks a channel read up to one message and never back, so
pressing an older export after a newer one changes nothing. With
``delete_on_read`` the press asks for confirmation, then removes the export's
messages, its summary and the buttons, after saving the owner's reactions.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from sqlite3 import Connection

from telethon import TelegramClient, utils
from telethon.errors import FloodWaitError, RPCError
from telethon.hints import EntityLike
from telethon.tl.custom import Message
from telethon.tl.functions.channels import ReadHistoryRequest
from telethon.tl.types import (
    PageBlockList,
    PageBlockOrderedList,
    PeerChannel,
    TextCustomEmoji,
    TextEmpty,
)

from gleanerd.config import ConfigError
from gleanerd.diagnostics import describe, log
from gleanerd.export.bot import (
    CANCEL_CALLBACK,
    CONFIRM_ALL_PREFIX,
    CONFIRM_PREFIX,
    READ_ALL_CALLBACK,
    READ_CALLBACK,
    SUBMIT_CALLBACK,
    SUBMIT_CANCEL_CALLBACK,
    SUBMIT_CONFIRM_PREFIX,
    BotCommand,
    BotSender,
    ButtonPress,
    command_name,
    submit_keyboard,
    summary_keyboard,
)
from gleanerd.export.commands import Handler
from gleanerd.export.labeling import (
    NumberedReply,
    batch_items,
    parse_reply,
    record_answers,
    summary_batch,
)
from gleanerd.export.mtproto import own_reaction
from gleanerd.export.summary import top_link
from gleanerd.export.telegram import (
    RejectDelivery,
    RetryDelivery,
    TelegramAuthenticationError,
    UncertainDelivery,
)
from gleanerd.reactions import (
    MAX_REACTION_WAIT,
    active_reaction_targets,
    record_reactions,
    record_trash_agreements,
)
from gleanerd.storage import (
    export_message_ids,
    exports_through,
    mark_export_deleted,
    mark_export_read,
    read_mark_targets,
    save_read_mark,
    summary_export,
    telegram_channel_titles,
)

_BOT_ERRORS = (
    RetryDelivery,
    RejectDelivery,
    UncertainDelivery,
    TelegramAuthenticationError,
)
# How long a «Confirm delete» stays valid, in seconds.
CONFIRM_SECONDS = 30
# Telegram deletes at most this many messages per request.
_DELETE_CHUNK = 100
# How many of the newest messages in the bot's chat are searched for a command.
_COMMAND_LOOKBACK = 20


Sleep = Callable[[float], Awaitable[None]]


async def _patiently[T](
    what: str,
    call: Callable[[], Awaitable[T]],
    sleep: Sleep,
    *,
    stage: str = "telegram_read",
    source_id: object | None = None,
    source_title: str | None = None,
) -> T:
    """Run a Telegram call, waiting out each pause of up to MAX_REACTION_WAIT s.

    Telegram's limits are account-wide, so a press that gives up at a short
    pause would fail again on the next press (L115). A longer pause raises.
    """
    while True:
        try:
            return await call()
        except FloodWaitError as error:
            if error.seconds > MAX_REACTION_WAIT:
                raise
            log(
                stage,
                f"Telegram asked to wait {error.seconds} s while {what}; waiting.",
                level="WARN",
                source_id=source_id,
                source_title=source_title,
            )
            await sleep(error.seconds)


async def mark_sources_read(
    client: TelegramClient,
    db: Connection,
    destination: int,
    export_key: str,
    *,
    sleep: Sleep = asyncio.sleep,
) -> tuple[int, int]:
    """Mark the sources of one export read up to their originals.

    Returns the number of channels marked and of channels left for a later
    press after a Telegram limit or error.
    """
    targets = read_mark_targets(db, str(destination), export_key)
    titles = telegram_channel_titles(db)
    marked = 0
    for source_id, (channel, message_id) in targets.items():
        try:
            peer = await client.get_input_entity(PeerChannel(channel))
            request = ReadHistoryRequest(utils.get_input_channel(peer), message_id)
            await _patiently(
                f"marking source '{source_id}' read for export '{export_key}'",
                lambda request=request: client(request),
                sleep,
                source_id=channel,
                source_title=titles.get(source_id),
            )
        except FloodWaitError as error:
            log(
                "telegram_read",
                f"Telegram asked to wait {error.seconds} s while marking export "
                f"'{export_key}' read; {len(targets) - marked} sources wait for "
                "another press.",
                level="WARN",
                source_id=channel,
                source_title=titles.get(source_id),
            )
            break
        except (RPCError, ValueError) as error:
            log(
                "telegram_read",
                f"Source '{source_id}' (channel {channel}, up to message "
                f"{message_id}) was not marked read for export '{export_key}': "
                f"{describe(error)}",
                level="WARN",
                source_id=channel,
                source_title=titles.get(source_id),
            )
            continue
        save_read_mark(db, source_id, message_id, datetime.now(UTC).isoformat())
        marked += 1
    return marked, len(targets) - marked


async def delete_export(
    client: TelegramClient,
    db: Connection,
    destination: int,
    export_key: str,
    summary_message_id: int,
    *,
    sleep: Sleep = asyncio.sleep,
) -> bool:
    """Save the owner's reactions on an export, then delete it and its summary.

    The message carrying the button goes last, so after a Telegram limit the
    button stays for another press. Returns whether the export is gone.
    """
    ids = export_message_ids(db, destination, export_key)
    problem = db.execute(
        """SELECT problem_message_id FROM channel_exports
        WHERE destination = ? AND export_key = ?""",
        (str(destination), export_key),
    ).fetchone()
    delete_ids = ids
    if problem is not None and problem[0] is not None:
        delete_ids = (*ids, problem[0])
    now = datetime.now(UTC).isoformat()
    readings: dict[int, str | None] = {}
    try:
        channel = await client.get_input_entity(destination)
        if followed := active_reaction_targets(db, destination, ids):
            fetched = await _patiently(
                f"saving reactions of export '{export_key}'",
                lambda: client.get_messages(channel, ids=list(followed)),
                sleep,
                source_id=destination,
            )
            if not isinstance(fetched, list):
                # Deleting now would lose the owner's reactions for good.
                log(
                    "telegram_read",
                    f"Export '{export_key}' in channel {destination} was not "
                    f"deleted: Telegram returned {type(fetched).__name__} instead "
                    f"of its {len(followed)} messages, so the owner's reactions "
                    "could not be saved. The button stays for another press.",
                    level="WARN",
                    source_id=destination,
                )
                return False
            readings = {
                message.id: reaction
                for message in fetched
                if isinstance(message, Message)
                for readable, reaction in (own_reaction(message),)
                if readable
            }
            record_reactions(db, destination, followed, readings, now)
        await _delete_all(
            client,
            channel,
            delete_ids,
            summary_message_id,
            sleep,
            destination=destination,
        )
    except (FloodWaitError, RPCError, ValueError) as error:
        log(
            "telegram_read",
            f"Export '{export_key}' ({len(ids)} messages and summary "
            f"{summary_message_id} in channel {destination}) was not deleted; "
            f"the button stays for another press. {describe(error)}",
            level="WARN",
            source_id=destination,
        )
        return False
    # The owner deleted it after reading: unmarked trash posts are agreed.
    record_trash_agreements(db, destination, ids, readings, now)
    mark_export_deleted(db, destination, export_key, ids, now)
    return True


async def serve_read_button(
    client: TelegramClient,
    db: Connection,
    bot: BotSender,
    owner_id: int,
    *,
    delete: bool = False,
    commands: Handler | None = None,
    menu: Sequence[tuple[str, str]] = (),
    clock: Callable[[], float] = time.time,
    sleep: Sleep = asyncio.sleep,
) -> None:
    """Answer the summary buttons until cancelled; only the reader may press them.

    With ``commands`` the owner's slash commands in a private chat with the
    bot are answered too, and each answer except the one to ``/start`` clears
    the chat before its command. A non-empty ``menu`` is set as the bot's command menu
    first; if Telegram refuses it, that is logged and the commands still work.

    Without ``delete`` a press marks the export read. With it the press asks
    for confirmation first: «Confirm delete» within the confirmation window
    marks the export read and deletes it, «Cancel» or a late confirmation
    restores the buttons.
    """
    if menu:
        try:
            await asyncio.to_thread(bot.set_commands, menu)
        except _BOT_ERRORS as error:
            log(
                "telegram_read",
                f"Bot command menu not set; the commands still work: {describe(error)}",
                level="WARN",
            )
    offset: int | None = None
    while True:
        try:
            presses = await asyncio.to_thread(bot.button_presses, offset)
        except _BOT_ERRORS as error:
            log(
                "telegram_read",
                f"Read button polling paused for 60 s: {describe(error)}",
                level="WARN",
            )
            await asyncio.sleep(60)
            continue
        for press in presses:
            offset = press.update_id + 1
            if isinstance(press, BotCommand):
                await _answer_command(client, bot, owner_id, press, commands, sleep)
            elif press.callback_id and _is_summary_button(press.data):
                await _answer_press(
                    client, db, bot, owner_id, press, delete, clock, sleep
                )
            elif press.callback_id and _is_submit_button(press.data):
                await _answer_submit(client, db, bot, owner_id, press, clock, sleep)


async def _answer_command(
    client: TelegramClient,
    bot: BotSender,
    owner_id: int,
    command: BotCommand,
    handler: Handler | None,
    sleep: Sleep,
) -> None:
    if handler is None or command.user_id != owner_id:
        return
    try:
        reply = await handler(command.name)
    except Exception as error:  # noqa: BLE001 - one bad command must not stop the buttons
        log(
            "bot_commands",
            f"Command /{command.name} failed: {describe(error)}",
            level="ERROR",
        )
        reply = f"/{command.name} failed. See the listener log."
    if not reply:
        return
    # The position is saved before the answer, so the answer is never below it.
    position = None
    if command.name != "start":
        position = await _command_position(client, bot, command.name, sleep)
    # Without a new answer the previous one stays in the chat.
    if not await _quietly(bot.send, command.chat_id, reply) or position is None:
        return
    peer, command_id = position
    try:
        await _delete_before(client, peer, command_id, sleep)
    except Exception as error:  # noqa: BLE001 - a failed cleanup must not stop the buttons
        _log_not_cleared(command.name, describe(error))


def _log_not_cleared(name: str, reason: str) -> None:
    log(
        "bot_commands",
        f"The bot chat was not fully cleared after /{name}; the next command "
        f"clears it: {reason}",
        level="WARN",
    )


async def _command_position(
    client: TelegramClient, bot: BotSender, name: str, sleep: Sleep
) -> tuple[EntityLike, int] | None:
    """The owner's bot chat and the ID of the newest ``/name`` in it.

    Private chats number messages separately for each side, so the command is
    looked up in the reader's session instead of using the ID the bot received.
    """
    try:
        username = await asyncio.to_thread(bot.username)
        peer = await _patiently(
            "looking up the bot chat",
            lambda: client.get_input_entity(username),
            sleep,
            stage="bot_commands",
        )
        messages = await _patiently(
            "reading the bot chat",
            lambda: client.get_messages(peer, limit=_COMMAND_LOOKBACK),
            sleep,
            stage="bot_commands",
        )
    except Exception as error:  # noqa: BLE001 - the command is answered anyway
        _log_not_cleared(name, describe(error))
        return None
    for message in messages if isinstance(messages, list) else []:
        text = message.message or ""
        if message.out and text.startswith("/") and command_name(text) == name:
            return peer, message.id
    _log_not_cleared(
        name, f"the command is not among the newest {_COMMAND_LOOKBACK} messages."
    )
    return None


async def _delete_before(
    client: TelegramClient, peer: EntityLike, command_id: int, sleep: Sleep
) -> None:
    """Delete the chat's messages older than ``command_id`` for both sides.

    Messages are deleted by ID: deleting the history up to a maximum ID removed
    the whole chat, the command and its answer included. The reader's session
    does it, as the Bot API deletes nothing older than 48 hours.
    """
    before = command_id
    while True:
        page = await _patiently(
            "reading the bot chat",
            lambda before=before: client.get_messages(
                peer, limit=_DELETE_CHUNK, offset_id=before
            ),
            sleep,
            stage="bot_commands",
        )
        ids = [
            message.id
            for message in (page if isinstance(page, list) else [])
            if message.id < before
        ]
        if not ids:
            return
        await _patiently(
            f"deleting {len(ids)} messages of the bot chat",
            lambda ids=ids: client.delete_messages(peer, ids, revoke=True),
            sleep,
            stage="bot_commands",
        )
        if len(ids) < _DELETE_CHUNK:
            return
        # Going down, not from the top again, passes undeletable messages.
        before = min(ids)


def _is_summary_button(data: str) -> bool:
    return data in (READ_CALLBACK, READ_ALL_CALLBACK, CANCEL_CALLBACK) or (
        data.startswith((CONFIRM_PREFIX, CONFIRM_ALL_PREFIX))
    )


async def _answer_press(
    client: TelegramClient,
    db: Connection,
    bot: BotSender,
    owner_id: int,
    press: ButtonPress,
    delete: bool,
    clock: Callable[[], float],
    sleep: Sleep,
) -> None:
    if press.user_id != owner_id:
        await _quietly(bot.answer, press.callback_id, "Only the owner can.")
        return
    chat, message = press.chat_id, press.message_id
    found = (
        summary_export(db, chat, message)
        if chat is not None and message is not None
        else None
    )
    if found is None or chat is None or message is None:
        await _quietly(bot.answer, press.callback_id, "Unknown export.")
        return
    export_key = found
    top = top_link(db, chat)
    buttons = summary_keyboard(top, delete=delete)
    if press.data == CANCEL_CALLBACK:
        await _quietly(bot.set_keyboard, chat, message, buttons)
        await _quietly(bot.answer, press.callback_id, "Cancelled.")
        return
    if delete and press.data == READ_CALLBACK:
        confirm = summary_keyboard(top, confirm_stamp=int(clock()))
        await _quietly(bot.set_keyboard, chat, message, confirm)
        await _quietly(bot.answer, press.callback_id, "Confirm to delete this export.")
        return
    if delete and press.data == READ_ALL_CALLBACK:
        count = len(exports_through(db, chat, message))
        confirm = summary_keyboard(top, confirm_stamp=int(clock()), confirm_count=count)
        await _quietly(bot.set_keyboard, chat, message, confirm)
        await _quietly(
            bot.answer, press.callback_id, f"Confirm to delete {count} exports."
        )
        return
    if press.data.startswith((CONFIRM_PREFIX, CONFIRM_ALL_PREFIX)):
        stamp = press.data.split(":", 1)[1]
        if (
            not delete
            or not stamp.isdecimal()
            or clock() - int(stamp) > CONFIRM_SECONDS
        ):
            await _quietly(bot.set_keyboard, chat, message, buttons)
            await _quietly(bot.answer, press.callback_id, "Expired: press again.")
            return
    if press.data.startswith(CONFIRM_ALL_PREFIX):
        note, remain = await _delete_through(client, db, chat, message, sleep)
        if remain:
            # Older exports may be gone, and the top message with them.
            buttons = summary_keyboard(top_link(db, chat), delete=delete)
            await _quietly(bot.set_keyboard, chat, message, buttons)
        await _quietly(bot.answer, press.callback_id, note)
        return
    if press.data == READ_ALL_CALLBACK:
        # «all» without delete_on_read: an old keyboard; nothing to do.
        await _quietly(bot.answer, press.callback_id, "Unknown export.")
        return
    marked, left = await mark_sources_read(client, db, chat, export_key, sleep=sleep)
    note = f"Sources marked read: {marked}."
    if left:
        note += f" {left} left: press again later."
        if delete:
            await _quietly(bot.set_keyboard, chat, message, buttons)
        await _quietly(bot.answer, press.callback_id, note)
        return
    mark_export_read(db, chat, export_key, datetime.now(UTC).isoformat())
    if not delete:
        label = f"✅ Read {datetime.now().astimezone():%H:%M}"
        await _quietly(
            bot.set_keyboard,
            chat,
            message,
            summary_keyboard(top, read_label=label),
        )
    elif await delete_export(client, db, chat, export_key, message, sleep=sleep):
        note += " Export deleted."
    else:
        note += " Not deleted: press again later."
        await _quietly(bot.set_keyboard, chat, message, buttons)
    await _quietly(bot.answer, press.callback_id, note)


async def _delete_through(
    client: TelegramClient,
    db: Connection,
    chat: int,
    summary_message_id: int,
    sleep: Sleep,
) -> tuple[str, int]:
    """Read and delete every export of a channel up to the pressed one.

    The pressed export goes last, so after a Telegram limit or error its
    summary and buttons stay for another press that handles the rest.
    Returns the reply and the number of exports that remain.
    """
    exports = exports_through(db, chat, summary_message_id)
    done = 0
    for export_key, summary in exports:
        _, left = await mark_sources_read(client, db, chat, export_key, sleep=sleep)
        if left:
            break
        mark_export_read(db, chat, export_key, datetime.now(UTC).isoformat())
        if not await delete_export(client, db, chat, export_key, summary, sleep=sleep):
            break
        done += 1
    note = f"Read and deleted {done} of {len(exports)} exports."
    if remain := len(exports) - done:
        note += f" {remain} remain: press again later."
    return note, remain


def _is_submit_button(data: str) -> bool:
    return data in (SUBMIT_CALLBACK, SUBMIT_CANCEL_CALLBACK) or data.startswith(
        SUBMIT_CONFIRM_PREFIX
    )


async def _answer_submit(
    client: TelegramClient,
    db: Connection,
    bot: BotSender,
    owner_id: int,
    press: ButtonPress,
    clock: Callable[[], float],
    sleep: Sleep,
) -> None:
    """«Submit» asks for confirmation, then stores the answers and deletes."""
    if press.user_id != owner_id:
        await _quietly(bot.answer, press.callback_id, "Only the owner can.")
        return
    chat, message = press.chat_id, press.message_id
    batch = (
        summary_batch(db, chat, message)
        if chat is not None and message is not None
        else None
    )
    if batch is None or chat is None or message is None:
        await _quietly(bot.answer, press.callback_id, "Unknown questionnaire.")
        return
    if press.data == SUBMIT_CANCEL_CALLBACK:
        await _quietly(bot.set_keyboard, chat, message, submit_keyboard())
        await _quietly(bot.answer, press.callback_id, "Cancelled.")
        return
    if press.data == SUBMIT_CALLBACK:
        confirm = submit_keyboard(confirm_stamp=int(clock()))
        await _quietly(bot.set_keyboard, chat, message, confirm)
        await _quietly(bot.answer, press.callback_id, "Confirm to submit.")
        return
    stamp = press.data.removeprefix(SUBMIT_CONFIRM_PREFIX)
    if not stamp.isdecimal() or clock() - int(stamp) > CONFIRM_SECONDS:
        await _quietly(bot.set_keyboard, chat, message, submit_keyboard())
        await _quietly(bot.answer, press.callback_id, "Expired: press again.")
        return
    note = await submit_questionnaire(client, db, chat, batch, message, sleep=sleep)
    if not note.endswith("deleted."):
        await _quietly(bot.set_keyboard, chat, message, submit_keyboard())
    await _quietly(bot.answer, press.callback_id, note)


def _rich_reply_text(node: object) -> str:
    """Keep the readable text of rich Telegram replies, including list items."""
    if isinstance(node, str):
        return node
    if isinstance(node, TextEmpty):
        return ""
    if isinstance(node, TextCustomEmoji):
        return node.alt
    if isinstance(node, PageBlockList):
        return "\n".join(f"- {_rich_reply_text(item)}" for item in node.items)
    if isinstance(node, PageBlockOrderedList):
        return "\n".join(
            f"{number}. {_rich_reply_text(item)}"
            for number, item in enumerate(node.items, node.start or 1)
        )
    if (blocks := getattr(node, "blocks", None)) is not None:
        return "\n".join(_rich_reply_text(block) for block in blocks)
    if (texts := getattr(node, "texts", None)) is not None:
        return "".join(_rich_reply_text(text) for text in texts)
    if (text := getattr(node, "text", None)) is not None:
        return _rich_reply_text(text)
    raise ConfigError("Reply contains an unsupported rich-text element.")


async def submit_questionnaire(
    client: TelegramClient,
    db: Connection,
    destination: int,
    batch: str,
    summary_message_id: int,
    *,
    sleep: Sleep = asyncio.sleep,
) -> str:
    """Store the owner's answers once, then delete the questionnaire.

    Sources are not marked read. The summary goes last, so after a Telegram
    limit or error the button stays for another press, which only deletes.
    Returns the note shown to the owner.
    """
    items = batch_items(db, batch)
    known = {
        summary_message_id,
        *(item.message_id for item in items if item.message_id),
        *(news for item in items for news in item.news_ids),
    }
    targets = {item.message_id: item for item in items if item.message_id}
    targets |= {news: item for item in items for news in item.news_ids}
    try:
        channel = await client.get_input_entity(destination)
        fetched = await _patiently(
            f"reading questionnaire {batch}",
            lambda: client.get_messages(channel, min_id=min(known) - 1, limit=None),
            sleep,
            stage="labeling",
            source_id=destination,
        )
        if not isinstance(fetched, list):
            return (
                "Not submitted: Telegram did not return the questionnaire. "
                "Press again later."
            )
        replies: dict[int, NumberedReply] = {}
        submitted = db.execute(
            "SELECT submitted_at FROM label_batches WHERE batch = ?", (batch,)
        ).fetchone()[0]
        reply_ids = []
        for posted in sorted(
            (m for m in fetched if isinstance(m, Message)), key=lambda m: m.id
        ):
            target = posted.reply_to.reply_to_msg_id if posted.reply_to else None
            if posted.id in known or target not in targets:
                continue
            item = targets[target]
            reply_ids.append(posted.id)
            if submitted is not None:
                continue
            try:
                text = (
                    _rich_reply_text(posted.rich_message)
                    if posted.rich_message is not None
                    else posted.message or ""
                )
                replies[item.id] = parse_reply(text, item.options)
            except ConfigError as error:
                return f"Not submitted: {error} Edit it and press again."
        note = ""
        if submitted is None:
            by_id = {m.id: m for m in fetched if isinstance(m, Message)}
            reactions: dict[int, str | None] = {}
            for item in items:
                # The question first; a question's news post is a fallback,
                # since the owner reacts on news in the topic channels.
                readings = [
                    own_reaction(by_id[message_id])
                    for message_id in (item.message_id, *item.news_ids[:1])
                    if message_id is not None and message_id in by_id
                ]
                readable = [reaction for ok, reaction in readings if ok]
                if readable:
                    reactions[item.id] = next(
                        (reaction for reaction in readable if reaction), None
                    )
            counts = record_answers(db, batch, reactions, replies, datetime.now(UTC))
            labeled = sum(
                counts.get(key, 0) for key in ("shown", "alternative", "replied")
            )
            note = f"Labels saved: {labeled}. "
        ids = sorted((known - {summary_message_id}) | set(reply_ids))
        await _delete_all(
            client,
            channel,
            ids,
            summary_message_id,
            sleep,
            destination=destination,
            stage="labeling",
        )
    except (FloodWaitError, RPCError, ValueError) as error:
        log(
            "labeling",
            f"Questionnaire {batch} in channel {destination} was not finished; "
            f"the button stays for another press. {describe(error)}",
            level="WARN",
            source_id=destination,
        )
        return "Not finished: press again later."
    db.execute(
        "UPDATE label_batches SET deleted_at = ? WHERE batch = ?",
        (datetime.now(UTC).isoformat(), batch),
    )
    return note + "Questionnaire deleted."


async def _delete_all(
    client: TelegramClient,
    channel: EntityLike,
    ids: Sequence[int],
    summary_message_id: int,
    sleep: Sleep,
    *,
    destination: int,
    stage: str = "telegram_read",
) -> None:
    """Delete messages in chunks, then the message carrying the button last."""
    other_ids = list(dict.fromkeys(mid for mid in ids if mid != summary_message_id))
    for start in range(0, len(other_ids), _DELETE_CHUNK):
        chunk = other_ids[start : start + _DELETE_CHUNK]
        await _patiently(
            f"deleting {len(chunk)} messages",
            lambda chunk=chunk: client.delete_messages(channel, chunk),
            sleep,
            stage=stage,
            source_id=destination,
        )
    await _patiently(
        f"deleting summary {summary_message_id}",
        lambda: client.delete_messages(channel, [summary_message_id]),
        sleep,
        stage=stage,
        source_id=destination,
    )


async def _quietly(call, *args) -> bool:
    """Call the bot, logging a failure; returns whether it succeeded."""
    try:
        await asyncio.to_thread(call, *args)
        return True
    except _BOT_ERRORS as error:
        log(
            "telegram_read",
            f"Read button reply {getattr(call, '__name__', call)}"
            f"{tuple(arg for arg in args if isinstance(arg, int))} failed: "
            f"{describe(error)}",
            level="WARN",
        )
        return False
