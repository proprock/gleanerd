"""Mark the originals of a channel's news read when the reader presses its button.

The press in an output channel marks each source of the news sent there read
up to its newest original, as opening that original from its link would.
Telegram marks a channel read up to one message, so older posts of the same
source sent elsewhere are marked too.
"""

import asyncio
import sys
from datetime import UTC, datetime
from sqlite3 import Connection

from telethon import TelegramClient, utils
from telethon.errors import FloodWaitError, RPCError
from telethon.tl.functions.channels import ReadHistoryRequest
from telethon.tl.types import PeerChannel

from gleanerd.export.bot import READ_CALLBACK, BotSender
from gleanerd.export.telegram import (
    RejectDelivery,
    RetryDelivery,
    TelegramAuthenticationError,
    UncertainDelivery,
)
from gleanerd.storage import read_mark_targets, save_read_mark

_BOT_ERRORS = (
    RetryDelivery,
    RejectDelivery,
    UncertainDelivery,
    TelegramAuthenticationError,
)


async def mark_sources_read(
    client: TelegramClient, db: Connection, destination: int
) -> tuple[int, int]:
    """Mark the sources of news sent to ``destination`` read up to their originals.

    Returns the number of channels marked and of channels left for a later
    press after a Telegram limit or error.
    """
    targets = read_mark_targets(db, str(destination))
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


async def serve_read_button(
    client: TelegramClient, db: Connection, bot: BotSender, owner_id: int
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
                await _quietly(bot.answer, press.callback_id, "Только для владельца.")
                continue
            if press.chat_id is None:
                await _quietly(bot.answer, press.callback_id, "Канал не определён.")
                continue
            marked, left = await mark_sources_read(client, db, press.chat_id)
            note = f"Отмечено каналов: {marked}."
            if left:
                note += f" Осталось {left}: нажмите позже."
            await _quietly(bot.answer, press.callback_id, note)
            if press.message_id is not None:
                label = f"✅ Прочитано {datetime.now().astimezone():%H:%M}"
                await _quietly(bot.relabel, press.chat_id, press.message_id, label)


async def _quietly(call, *args) -> None:
    try:
        await asyncio.to_thread(call, *args)
    except _BOT_ERRORS as error:
        print(f"Read button reply failed: {error}", file=sys.stderr)
