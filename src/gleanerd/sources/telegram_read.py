"""Answer the summary button: mark an export's originals read, maybe delete it.

The press under one export's summary marks each source of the news in that
export read up to its newest original, as opening that original from its link
would. Telegram marks a channel read up to one message and never back, so
pressing an older export after a newer one changes nothing. With
``delete_on_read`` the press asks for confirmation, then removes the export's
messages, its summary and the buttons, after saving the owner's reactions.
"""

import asyncio
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from sqlite3 import Connection

from telethon import TelegramClient, utils
from telethon.errors import FloodWaitError, RPCError
from telethon.tl.custom import Message
from telethon.tl.functions.channels import ReadHistoryRequest
from telethon.tl.types import PeerChannel

from gleanerd.diagnostics import describe
from gleanerd.export.bot import (
    CANCEL_CALLBACK,
    CONFIRM_PREFIX,
    READ_CALLBACK,
    BotSender,
    ButtonPress,
    summary_keyboard,
)
from gleanerd.export.mtproto import own_reaction
from gleanerd.export.summary import message_link
from gleanerd.export.telegram import (
    RejectDelivery,
    RetryDelivery,
    TelegramAuthenticationError,
    UncertainDelivery,
)
from gleanerd.reactions import active_reaction_targets, record_reactions
from gleanerd.storage import (
    export_message_ids,
    mark_export_deleted,
    mark_export_read,
    read_mark_targets,
    save_read_mark,
    summary_export,
)

_BOT_ERRORS = (
    RetryDelivery,
    RejectDelivery,
    UncertainDelivery,
    TelegramAuthenticationError,
)
# How long a «Confirm delete» stays valid, in seconds.
CONFIRM_SECONDS = 30
# Telegram deletes at most this many channel messages per request.
_DELETE_CHUNK = 100


async def mark_sources_read(
    client: TelegramClient, db: Connection, destination: int, export_key: str
) -> tuple[int, int]:
    """Mark the sources of one export read up to their originals.

    Returns the number of channels marked and of channels left for a later
    press after a Telegram limit or error.
    """
    targets = read_mark_targets(db, str(destination), export_key)
    marked = 0
    for source_id, (channel, message_id) in targets.items():
        try:
            peer = await client.get_input_entity(PeerChannel(channel))
            await client(ReadHistoryRequest(utils.get_input_channel(peer), message_id))
        except FloodWaitError as error:
            print(
                f"Telegram asked to wait {error.seconds} s while marking export "
                f"'{export_key}' read; {len(targets) - marked} sources wait for "
                "another press.",
                file=sys.stderr,
            )
            break
        except (RPCError, ValueError) as error:
            print(
                f"Source '{source_id}' (channel {channel}, up to message "
                f"{message_id}) was not marked read for export '{export_key}': "
                f"{describe(error)}",
                file=sys.stderr,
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
) -> bool:
    """Save the owner's reactions on an export, then delete it and its summary.

    The summary with its button goes last, so after a Telegram limit the button
    stays for another press. Returns whether the export is gone.
    """
    ids = export_message_ids(db, destination, export_key)
    now = datetime.now(UTC).isoformat()
    try:
        channel = await client.get_input_entity(destination)
        if followed := active_reaction_targets(db, destination, ids):
            fetched = await client.get_messages(channel, ids=list(followed))
            if not isinstance(fetched, list):
                # Deleting now would lose the owner's reactions for good.
                print(
                    f"Export '{export_key}' in channel {destination} was not "
                    f"deleted: Telegram returned {type(fetched).__name__} instead "
                    f"of its {len(followed)} messages, so the owner's reactions "
                    "could not be saved. The button stays for another press.",
                    file=sys.stderr,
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
        for start in range(0, len(ids), _DELETE_CHUNK):
            await client.delete_messages(
                channel, list(ids[start : start + _DELETE_CHUNK])
            )
        await client.delete_messages(channel, [summary_message_id])
    except (FloodWaitError, RPCError, ValueError) as error:
        print(
            f"Export '{export_key}' ({len(ids)} messages and summary "
            f"{summary_message_id} in channel {destination}) was not deleted; "
            f"the button stays for another press. {describe(error)}",
            file=sys.stderr,
        )
        return False
    mark_export_deleted(db, destination, export_key, ids, now)
    return True


async def serve_read_button(
    client: TelegramClient,
    db: Connection,
    bot: BotSender,
    owner_id: int,
    *,
    delete: bool = False,
    clock: Callable[[], float] = time.time,
) -> None:
    """Answer the summary buttons until cancelled; only the reader may press them.

    Without ``delete`` a press marks the export read. With it the press asks
    for confirmation first: «Confirm delete» within the confirmation window
    marks the export read and deletes it, «Cancel» or a late confirmation
    restores the buttons.
    """
    offset: int | None = None
    while True:
        try:
            presses = await asyncio.to_thread(bot.button_presses, offset)
        except _BOT_ERRORS as error:
            print(
                f"Read button polling paused for 60 s: {describe(error)}",
                file=sys.stderr,
            )
            await asyncio.sleep(60)
            continue
        for press in presses:
            offset = press.update_id + 1
            if press.callback_id and _is_summary_button(press.data):
                await _answer_press(client, db, bot, owner_id, press, delete, clock)


def _is_summary_button(data: str) -> bool:
    return data in (READ_CALLBACK, CANCEL_CALLBACK) or data.startswith(CONFIRM_PREFIX)


async def _answer_press(
    client: TelegramClient,
    db: Connection,
    bot: BotSender,
    owner_id: int,
    press: ButtonPress,
    delete: bool,
    clock: Callable[[], float],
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
    export_key, first_id = found
    first_news = message_link(chat, first_id) if first_id else None
    buttons = summary_keyboard(first_news, delete=delete)
    if press.data == CANCEL_CALLBACK:
        await _quietly(bot.set_keyboard, chat, message, buttons)
        await _quietly(bot.answer, press.callback_id, "Cancelled.")
        return
    if delete and press.data == READ_CALLBACK:
        confirm = summary_keyboard(first_news, confirm_stamp=int(clock()))
        await _quietly(bot.set_keyboard, chat, message, confirm)
        await _quietly(bot.answer, press.callback_id, "Confirm to delete this export.")
        return
    if press.data.startswith(CONFIRM_PREFIX):
        stamp = press.data.removeprefix(CONFIRM_PREFIX)
        if (
            not delete
            or not stamp.isdecimal()
            or clock() - int(stamp) > CONFIRM_SECONDS
        ):
            await _quietly(bot.set_keyboard, chat, message, buttons)
            await _quietly(bot.answer, press.callback_id, "Expired: press again.")
            return
    marked, left = await mark_sources_read(client, db, chat, export_key)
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
            summary_keyboard(first_news, read_label=label),
        )
    elif await delete_export(client, db, chat, export_key, message):
        note += " Export deleted."
    else:
        note += " Not deleted: press again later."
        await _quietly(bot.set_keyboard, chat, message, buttons)
    await _quietly(bot.answer, press.callback_id, note)


async def _quietly(call, *args) -> None:
    try:
        await asyncio.to_thread(call, *args)
    except _BOT_ERRORS as error:
        print(
            f"Read button reply {getattr(call, '__name__', call)}"
            f"{tuple(arg for arg in args if isinstance(arg, int))} failed: "
            f"{describe(error)}",
            file=sys.stderr,
        )
