"""Answer the summary button: mark an export's originals read, maybe delete it.

The press under one export's summary marks each source of the news in that
export read up to its newest original, as opening that original from its link
would. Telegram marks a channel read up to one message and never back, so
pressing an older export after a newer one changes nothing. With
``delete_on_read`` the press then removes the export's messages, its summary
and the button, after saving the owner's reactions on them.
"""

import asyncio
import sys
from datetime import UTC, datetime
from sqlite3 import Connection

from telethon import TelegramClient, utils
from telethon.errors import FloodWaitError, RPCError
from telethon.tl.custom import Message
from telethon.tl.functions.channels import ReadHistoryRequest
from telethon.tl.types import PeerChannel

from gleanerd.export.bot import READ_CALLBACK, BotSender
from gleanerd.export.mtproto import own_reaction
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
        except FloodWaitError:
            break
        except (RPCError, ValueError) as error:
            print(f"Source '{source_id}' was not marked read: {error}", file=sys.stderr)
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
            readings = {
                message.id: reaction
                for message in (fetched if isinstance(fetched, list) else ())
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
        print(f"Export '{export_key}' was not deleted: {error}", file=sys.stderr)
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
) -> None:
    """Answer the summary button until cancelled; only the reader may press it."""
    offset: int | None = None
    while True:
        try:
            presses = await asyncio.to_thread(bot.button_presses, offset)
        except _BOT_ERRORS as error:
            print(f"Read button polling paused: {error}", file=sys.stderr)
            await asyncio.sleep(60)
            continue
        for press in presses:
            offset = press.update_id + 1
            if not press.callback_id or press.data != READ_CALLBACK:
                continue
            if press.user_id != owner_id:
                await _quietly(bot.answer, press.callback_id, "Only the owner can.")
                continue
            export_key = (
                summary_export(db, press.chat_id, press.message_id)
                if press.chat_id is not None and press.message_id is not None
                else None
            )
            if export_key is None or press.chat_id is None or press.message_id is None:
                await _quietly(bot.answer, press.callback_id, "Unknown export.")
                continue
            marked, left = await mark_sources_read(
                client, db, press.chat_id, export_key
            )
            note = f"Sources marked read: {marked}."
            if left:
                note += f" {left} left: press again later."
            elif delete:
                deleted = await delete_export(
                    client, db, press.chat_id, export_key, press.message_id
                )
                note += (
                    " Export deleted."
                    if deleted
                    else " Not deleted: press again later."
                )
            await _quietly(bot.answer, press.callback_id, note)
            if not delete:
                label = f"✅ Read {datetime.now().astimezone():%H:%M}"
                await _quietly(bot.relabel, press.chat_id, press.message_id, label)


async def _quietly(call, *args) -> None:
    try:
        await asyncio.to_thread(call, *args)
    except _BOT_ERRORS as error:
        print(f"Read button reply failed: {error}", file=sys.stderr)
