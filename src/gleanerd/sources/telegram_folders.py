import json
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import Connection
from tempfile import NamedTemporaryFile

from telethon import TelegramClient, utils
from telethon.errors import ChannelInvalidError, ChannelPrivateError
from telethon.tl.custom.dialog import Dialog
from telethon.tl.functions.messages import GetDialogFiltersRequest
from telethon.tl.types import (
    Channel,
    DialogFilter,
    DialogFilterChatlist,
    InputPeerChannel,
)

from gleanerd.config import (
    PERMISSION_RANK,
    Config,
    ConfigError,
    CriterionBinding,
    Destination,
    resolve_source_criteria,
    telegram_sources,
)
from gleanerd.diagnostics import describe, log
from gleanerd.sources.telegram import TelegramSourceError, channel_destinations
from gleanerd.storage import telegram_channel_ids

_SNAPSHOT = "telegram-folders.json"


def _in_broadcast_filter(dialog: Dialog, folder: DialogFilter) -> bool:
    info = dialog.dialog
    mute_until = info.notify_settings.mute_until
    return not (
        (
            folder.exclude_read
            and not (
                info.unread_count or info.unread_mentions_count or info.unread_mark
            )
        )
        or (folder.exclude_archived and info.folder_id == 1)
        or (
            folder.exclude_muted
            and mute_until
            and mute_until > datetime.now(UTC)
            and (not info.unread_mentions_count or info.folder_id == 1)
        )
    )


async def _folder_channels(
    client: TelegramClient,
    folder: DialogFilter | DialogFilterChatlist,
    known: Mapping[int, Channel],
) -> dict[int, Channel]:
    channels = {}
    excluded = (
        {
            peer.channel_id
            for peer in folder.exclude_peers
            if isinstance(peer, InputPeerChannel)
        }
        if isinstance(folder, DialogFilter)
        else set()
    )
    if isinstance(folder, DialogFilter) and folder.broadcasts:
        async for dialog in client.iter_dialogs():
            channel = dialog.entity
            if (
                isinstance(channel, Channel)
                and channel.broadcast
                and not channel.left
                and channel.id not in excluded
                and _in_broadcast_filter(dialog, folder)
            ):
                channels[channel.id] = channel
    included = {
        peer.channel_id: peer
        for peer in (*folder.pinned_peers, *folder.include_peers)
        if isinstance(peer, InputPeerChannel) and peer.channel_id not in excluded
    }
    for channel_id, peer in included.items():
        if channel_id in channels:
            continue
        if channel_id in known:
            channels[channel_id] = known[channel_id]
            continue
        try:
            channel = await client.get_entity(peer)
        except (ValueError, ChannelInvalidError, ChannelPrivateError) as error:
            log(
                "telegram_folders",
                f"Telegram folder '{getattr(folder.title, 'text', folder.title)}' "
                f"member channel {channel_id} "
                f"is skipped: {describe(error)}",
                level="WARN",
                source_id=channel_id,
            )
            continue
        if isinstance(channel, Channel) and channel.broadcast and not channel.left:
            channels[channel.id] = channel
    return channels


async def discover_folder_sources(
    client: TelegramClient,
    config: Config,
    db: Connection,
    known: Mapping[int, Channel] | None = None,
) -> dict[str, dict[str, int]]:
    """Map each configured folder to its member channels.

    ``known`` channels (joined dialogs by ID) are taken without a request.
    """
    if not config.telegram_folders:
        return {}
    response = await client(GetDialogFiltersRequest())
    by_title: dict[str, list[DialogFilter | DialogFilterChatlist]] = {}
    for folder in response.filters:
        if isinstance(folder, (DialogFilter, DialogFilterChatlist)):
            by_title.setdefault(folder.title.text, []).append(folder)
    registered = {
        channel_id: source_id
        for source_id, channel_id in telegram_channel_ids(db).items()
    }
    explicit = telegram_sources(config)
    outputs: set[Destination] = set(config.export_channels)
    outputs.update(config.destinations.values())
    groups = {}
    seen: dict[int, tuple[str, str]] = {}
    for key, settings in config.telegram_folders.items():
        matches = by_title.get(settings.title, [])
        if len(matches) != 1:
            raise TelegramSourceError(
                f"Telegram folder '{key}' requires exactly one matching folder title."
            )
        channels = await _folder_channels(client, matches[0], known or {})
        members = {}
        for channel in channels.values():
            destinations = channel_destinations(channel)
            if not outputs.isdisjoint(destinations):
                continue
            if channel.id in seen:
                title, other = seen[channel.id]
                raise TelegramSourceError(
                    f"Channel '{title}' is in Telegram folders '{other}' and "
                    f"'{settings.title}'. Keep it in one folder."
                )
            seen[channel.id] = (channel.title, settings.title)
            explicit_source = next(
                (
                    source
                    for source, address in explicit.items()
                    if address in destinations
                ),
                None,
            )
            if explicit_source is not None:
                if settings.criteria:
                    members[explicit_source] = utils.get_peer_id(channel)
                continue
            source_id = registered.get(str(channel.id), f"telegram-{channel.id}")
            if source_id not in config.sources:
                members[source_id] = utils.get_peer_id(channel)
        groups[key] = members
    return groups


def save_folder_sources(
    config: Config, data_dir: Path, groups: dict[str, dict[str, int]]
) -> None:
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    state = {
        key: {"title": config.telegram_folders[key].title, "sources": sources}
        for key, sources in groups.items()
    }
    with NamedTemporaryFile(
        mode="w", dir=data_dir, encoding="utf-8", delete=False
    ) as file:
        temporary = Path(file.name)
        try:
            json.dump(state, file, ensure_ascii=False)
            file.close()
            temporary.replace(data_dir / _SNAPSHOT)
        finally:
            temporary.unlink(missing_ok=True)


def apply_folder_sources(config: Config, data_dir: Path) -> Config:
    if not config.telegram_folders:
        return config
    try:
        state = json.loads((data_dir / _SNAPSHOT).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return config
    except OSError, UnicodeError, ValueError:
        raise ConfigError(
            "Cannot read resolved Telegram folder sources. Restart the listener."
        ) from None
    if not isinstance(state, dict):
        raise ConfigError(
            "Resolved Telegram folder sources are invalid. Restart the listener."
        )

    sources = {}
    keep_uncertain: set[str] = set()
    inherited: dict[str, dict[str, CriterionBinding]] = {}
    for key, folder in config.telegram_folders.items():
        group = state.get(key)
        if not isinstance(group, dict) or group.get("title") != folder.title:
            continue
        members = group.get("sources")
        if not isinstance(members, dict):
            raise ConfigError(
                "Resolved Telegram folder sources are invalid. Restart the listener."
            )
        for source_id, channel in members.items():
            previous = sources.get(source_id)
            if type(channel) is not int:
                raise ConfigError(
                    "Resolved Telegram folder channel IDs must be integers."
                )
            if folder.keep_uncertain:
                keep_uncertain.add(source_id)
            if folder.criteria:
                bindings = inherited.setdefault(source_id, {})
                for name, action in folder.criteria.items():
                    if name not in bindings or action == "highlight":
                        bindings[name] = action
            if (
                previous is None
                or PERMISSION_RANK[folder.processing]
                < PERMISSION_RANK[previous["processing"]]
            ):
                sources[source_id] = {
                    "kind": "telegram",
                    "channel": channel,
                    "processing": folder.processing,
                    # The first folder in configuration order chooses the topics.
                    "folder": previous["folder"] if previous else key,
                }
    return replace(
        config,
        sources={**sources, **config.sources},
        keep_uncertain_sources=config.keep_uncertain_sources | keep_uncertain,
        source_criteria=resolve_source_criteria(inherited, config.criterion_overrides),
    )
