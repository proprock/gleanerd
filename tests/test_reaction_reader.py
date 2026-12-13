from asyncio import Runner
from datetime import UTC, datetime
from typing import cast

from telethon import TelegramClient
from telethon.tl.types import (
    Channel,
    ChatPhotoEmpty,
    Message,
    MessageReactions,
    PeerChannel,
    ReactionCount,
    ReactionCustomEmoji,
    ReactionEmoji,
)

from gleanerd.export.mtproto import MtprotoSender

DESTINATION = -1000000000123
NOW = datetime(2026, 12, 12, tzinfo=UTC)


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


def test_read_reactions_uses_only_the_readers_choices():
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
            7: ("custom:123456", "👍"),
            8: (),
            9: (),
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
        assert sender.read_reactions(DESTINATION, (7, 8, 9)) == {7: None, 8: None}
