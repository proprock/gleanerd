"""Create the output channels of topics that name no channel.

On each listener start the reader session creates what is missing: a private
broadcast channel named by the topic's title, the reactions it allows, the
service bot as its administrator and the output Telegram folder holding it.
Topics that share a title share one channel. Created channel IDs are kept in
a private state file, written right after creation, so an interrupted start or
a renamed title creates no duplicate.
A channel of a removed topic is left alone. The labeling channel («Labeling»),
where the owner answers questionnaires, is kept the same way under its own
state key.
"""

import json
from asyncio import sleep
from dataclasses import replace
from pathlib import Path
from tempfile import NamedTemporaryFile

from telethon import TelegramClient, utils
from telethon.errors import (
    ChannelInvalidError,
    ChannelPrivateError,
    ChatNotModifiedError,
    FloodWaitError,
)
from telethon.tl.functions.channels import (
    CreateChannelRequest,
    EditAdminRequest,
    GetChannelsRequest,
)
from telethon.tl.functions.messages import (
    GetDialogFiltersRequest,
    SetChatAvailableReactionsRequest,
    UpdateDialogFilterRequest,
)
from telethon.tl.tlobject import TLRequest
from telethon.tl.types import (
    Channel,
    ChannelForbidden,
    ChatAdminRights,
    ChatReactionsSome,
    DialogFilter,
    InputChannel,
    InputPeerChannel,
    ReactionEmoji,
    TextWithEntities,
)

from gleanerd.config import TRASH_TOPIC, Config, ConfigError
from gleanerd.diagnostics import log
from gleanerd.reactions import REACTION_MEANINGS, ROUTINE_REACTION

# A flood wait of up to this many seconds is waited out inside the request.
# A longer one is raised for the listener to retry after it.
MAX_FLOOD_WAIT = 60
_FLOOD_ATTEMPTS = 3

_STATE = "telegram-channels.json"
# Topic keys contain a dot, so this key cannot collide with a topic.
_LABELING = "labeling"
LABELING_TITLE = "Labeling"
# 👍 the shown decision is right, 👎 it is wrong, 🤔 skip a hard case.
LABELING_REACTIONS = ("👍", "👎", "🤔")
_TRASH_REACTIONS = tuple(r for r in REACTION_MEANINGS if r != ROUTINE_REACTION)
"""A rejected post cannot be routine: it was never delivered."""
# Telegram allows at most this many chats in a folder.
_FOLDER_LIMIT = 100
# Filter IDs 0 and 1 are reserved for the main list and the archive.
_FIRST_FOLDER_ID = 2


def _load_state(data_dir: Path) -> dict[str, dict[str, object]]:
    try:
        state = json.loads((data_dir / _STATE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except OSError, UnicodeError, ValueError:
        raise ConfigError(
            f"Cannot read {_STATE}. Restore it, or delete it to create new channels."
        ) from None
    if not isinstance(state, dict) or not all(
        isinstance(entry, dict) and type(entry.get("channel")) is int
        for entry in state.values()
    ):
        raise ConfigError(
            f"{_STATE} is invalid. Restore it, or delete it to create new channels."
        )
    return state


def _save_state(data_dir: Path, state: dict[str, dict[str, object]]) -> None:
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(
        mode="w", dir=data_dir, encoding="utf-8", delete=False
    ) as file:
        temporary = Path(file.name)
        try:
            json.dump(state, file, ensure_ascii=False, indent=1)
            file.close()
            temporary.replace(data_dir / _STATE)
        finally:
            temporary.unlink(missing_ok=True)


def labeling_channel(data_dir: Path) -> int | None:
    """The labeling channel the listener created, if any."""
    entry = _load_state(data_dir).get(_LABELING)
    channel = None if entry is None else entry["channel"]
    return channel if type(channel) is int else None


def _channel_owners(
    managed: dict[str, str], state: dict[str, dict[str, object]]
) -> dict[str, str]:
    """Map each managed topic to the topic whose state entry holds its channel.

    Topics with one title share one channel. It belongs to the first of them
    that already has a state entry, else to the first of them.
    """
    groups: dict[str, list[str]] = {}
    for topic, title in managed.items():
        groups.setdefault(title, []).append(topic)
    return {
        topic: next((t for t in topics if t in state), topics[0])
        for topics in groups.values()
        for topic in topics
    }


def apply_topic_channels(config: Config, data_dir: Path) -> Config:
    """Route managed topics to the channels the listener created for them."""
    if not config.managed_topics:
        return config
    state = _load_state(data_dir)
    owners = _channel_owners(config.managed_topics, state)
    created = {
        topic: state[owner]["channel"]
        for topic, owner in owners.items()
        if owner in state
    }
    return replace(
        config,
        destinations={**config.destinations, **created},
        export_channels=config.export_channels.union(
            entry["channel"] for entry in state.values()
        ),
    )


async def _send(client: TelegramClient, request: TLRequest):
    """Send a request, waiting out short Telegram flood waits.

    A wait longer than MAX_FLOOD_WAIT, or a third one in a row, is raised.
    """
    for attempt in range(1, _FLOOD_ATTEMPTS + 1):
        try:
            return await client(request)
        except FloodWaitError as error:
            if error.seconds > MAX_FLOOD_WAIT or attempt == _FLOOD_ATTEMPTS:
                raise
            log(
                "telegram_channels",
                f"Telegram asked to wait {error.seconds} s; waiting.",
                level="WARN",
            )
            await sleep(error.seconds + 1)


async def _existing_channel(
    client: TelegramClient, entry: dict[str, object]
) -> Channel | None:
    """The recorded channel, or None only when Telegram says it is gone.

    Other failures propagate, so an unreachable Telegram never causes a
    duplicate channel.
    """
    peer_id, access_hash = entry.get("channel"), entry.get("access_hash")
    if type(peer_id) is not int or type(access_hash) is not int:
        return None
    channel_id, _ = utils.resolve_id(peer_id)
    try:
        result = await _send(
            client, GetChannelsRequest([InputChannel(channel_id, access_hash)])
        )
    except ChannelInvalidError, ChannelPrivateError:
        return None
    chats = getattr(result, "chats", ())
    channel = next(
        (chat for chat in chats if getattr(chat, "id", None) == channel_id), None
    )
    if isinstance(channel, ChannelForbidden):
        return None
    if isinstance(channel, Channel):
        return channel if channel.broadcast and not channel.left else None
    raise ConfigError("Telegram did not confirm a recorded output channel.")


async def _create_channel(client: TelegramClient, title: str) -> Channel:
    result = await _send(
        client, CreateChannelRequest(title=title, about="", broadcast=True)
    )
    chats = getattr(result, "chats", ())
    channel = next((chat for chat in chats if isinstance(chat, Channel)), None)
    if channel is None:
        raise ConfigError(f"Telegram did not confirm the channel '{title}'.")
    return channel


async def _set_reactions(
    client: TelegramClient, channel: Channel, reactions: tuple[str, ...]
) -> None:
    try:
        await _send(
            client,
            SetChatAvailableReactionsRequest(
                peer=utils.get_input_peer(channel),
                available_reactions=ChatReactionsSome(
                    [ReactionEmoji(emoticon) for emoticon in reactions]
                ),
                reactions_limit=1,
            ),
        )
    except ChatNotModifiedError:
        pass


async def _set_up(
    client: TelegramClient, channel: Channel, bot: str, reactions: tuple[str, ...]
) -> None:
    await _set_reactions(client, channel, reactions)
    user = utils.get_input_user(await client.get_input_entity(bot))
    await _send(
        client,
        EditAdminRequest(
            channel=utils.get_input_channel(channel),
            user_id=user,
            admin_rights=ChatAdminRights(
                post_messages=True, edit_messages=True, delete_messages=True
            ),
            rank="",
        ),
    )


async def _add_to_folder(
    client: TelegramClient, title: str, channels: list[Channel]
) -> bool:
    """Put the channels in the folder, creating it; report a change."""
    response = await _send(client, GetDialogFiltersRequest())
    filters = list(getattr(response, "filters", ()))
    matches = [
        folder
        for folder in filters
        if isinstance(folder, DialogFilter) and folder.title.text == title
    ]
    if len(matches) > 1:
        raise ConfigError(
            f"Several Telegram folders are titled '{title}'; keep one for output."
        )
    peers = [utils.get_input_peer(channel) for channel in channels]
    if not matches:
        if not peers:
            return False
        used = {getattr(folder, "id", 0) for folder in filters}
        folder_id = max({_FIRST_FOLDER_ID - 1, *used}) + 1
        folder = DialogFilter(
            id=folder_id,
            title=TextWithEntities(title, []),
            pinned_peers=[],
            include_peers=peers,
            exclude_peers=[],
        )
    else:
        folder = matches[0]
        present = {
            peer.channel_id
            for peer in (*folder.pinned_peers, *folder.include_peers)
            if isinstance(peer, InputPeerChannel)
        }
        missing = [
            peer
            for peer in peers
            if isinstance(peer, InputPeerChannel) and peer.channel_id not in present
        ]
        if not missing:
            return False
        folder.include_peers = [*folder.include_peers, *missing]
    if len(folder.pinned_peers) + len(folder.include_peers) > _FOLDER_LIMIT:
        raise ConfigError(
            f"The Telegram folder '{title}' would exceed {_FOLDER_LIMIT} chats."
        )
    await _send(client, UpdateDialogFilterRequest(id=folder.id, filter=folder))
    return True


async def ensure_topic_channels(
    client: TelegramClient, config: Config, data_dir: Path, *, bot: str | None
) -> list[str]:
    """Create missing output channels; return what was done, for the log.

    ``bot`` is the service bot's username; without it a channel waits for its
    administrator and reactions until a later start.
    """
    if not config.managed_topics:
        return []
    state = _load_state(data_dir)
    owners = _channel_owners(config.managed_topics, state)
    notes: list[str] = []
    channels = [
        await _ensure_channel(
            client,
            data_dir,
            state,
            key=topic,
            title=title,
            reactions=(
                _TRASH_REACTIONS if topic == TRASH_TOPIC else tuple(REACTION_MEANINGS)
            ),
            bot=bot,
            notes=notes,
        )
        for topic, title in config.managed_topics.items()
        if owners[topic] == topic
    ]
    if await _add_to_folder(client, config.output_folder, channels):
        notes.append(f"Updated the Telegram folder '{config.output_folder}'.")
    return notes


async def ensure_labeling_channel(
    client: TelegramClient, config: Config, data_dir: Path, *, bot: str | None
) -> list[str]:
    """Create the labeling channel in the output folder if it is missing.

    Like the topic channels, it exists only when the listener manages output.
    """
    if not config.managed_topics:
        return []
    state = _load_state(data_dir)
    notes: list[str] = []
    channel = await _ensure_channel(
        client,
        data_dir,
        state,
        key=_LABELING,
        title=LABELING_TITLE,
        reactions=LABELING_REACTIONS,
        bot=bot,
        notes=notes,
    )
    if await _add_to_folder(client, config.output_folder, [channel]):
        notes.append(f"Updated the Telegram folder '{config.output_folder}'.")
    return notes


async def _ensure_channel(
    client: TelegramClient,
    data_dir: Path,
    state: dict[str, dict[str, object]],
    *,
    key: str,
    title: str,
    reactions: tuple[str, ...],
    bot: str | None,
    notes: list[str],
) -> Channel:
    """Find or create one channel, set it up once the bot is known."""
    entry = state.get(key)
    channel = await _existing_channel(client, entry) if entry else None
    if entry is None or channel is None:
        channel = await _create_channel(client, title)
        entry = {
            "channel": utils.get_peer_id(channel),
            "access_hash": channel.access_hash,
            "ready": False,
        }
        state[key] = entry
        _save_state(data_dir, state)
        notes.append(f"Created Telegram channel '{title}' for '{key}'.")
    if entry["ready"] is not True:
        if bot is None:
            notes.append(
                f"Channel '{title}' waits for the service bot: set "
                "GLEANERD_TELEGRAM_BOT_TOKEN and restart the listener."
            )
            return channel
        await _set_up(client, channel, bot, reactions)
        entry["ready"] = True
        entry["reactions"] = list(reactions)
        _save_state(data_dir, state)
    elif entry.get("reactions") != list(reactions):
        # A reaction added to the product reaches channels set up earlier.
        await _set_reactions(client, channel, reactions)
        entry["reactions"] = list(reactions)
        _save_state(data_dir, state)
    return channel
