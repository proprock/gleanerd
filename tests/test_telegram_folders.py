import asyncio
from contextlib import closing
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import cast

import pytest
from telethon import TelegramClient, utils
from telethon.tl.functions.messages import GetDialogFiltersRequest
from telethon.tl.types import (
    Channel,
    ChatPhotoEmpty,
    DialogFilter,
    InputPeerChannel,
    InputPeerUser,
    TextWithEntities,
)
from telethon.tl.types.messages import DialogFilters

from gleanerd.config import load_config, source_processing, telegram_sources
from gleanerd.storage import Source, open_database, read_history_cursor, save_source

_NOW = datetime(2026, 12, 10, tzinfo=UTC)


def _config(tmp_path, text):
    path = tmp_path / "folders.toml"
    path.write_text(text)
    return load_config(path)


def _channel(number, username, *, broadcast=True, left=False):
    return Channel(
        number,
        "Synthetic channel",
        ChatPhotoEmpty(),
        _NOW,
        username=username,
        broadcast=broadcast,
        megagroup=not broadcast,
        left=left,
    )


class _FolderClient:
    def __init__(self, folder, channels, *, dialog_settings=None):
        self.folders = folder if isinstance(folder, list) else [folder]
        self.channels = {channel.id: channel for channel in channels}
        self.dialog_settings = dialog_settings or {}

    async def __call__(self, request):
        assert isinstance(request, GetDialogFiltersRequest)
        return DialogFilters(self.folders)

    async def iter_dialogs(self, **kwargs):
        for channel in self.channels.values():
            settings = {
                "unread_count": 1,
                "unread_mark": False,
                "unread_mentions_count": 0,
                "folder_id": None,
                "notify_settings": SimpleNamespace(mute_until=None),
            }
            settings.update(self.dialog_settings.get(channel.id, {}))
            yield SimpleNamespace(
                entity=channel,
                id=utils.get_peer_id(channel),
                dialog=SimpleNamespace(**settings),
            )

    async def get_entity(self, reference):
        if isinstance(reference, str):
            return next(
                channel
                for channel in self.channels.values()
                if channel.username == reference.removeprefix("@")
            )
        number = (
            reference.channel_id
            if isinstance(reference, InputPeerChannel)
            else utils.resolve_id(reference)[0]
        )
        return self.channels[number]


def test_load_config_accepts_enabled_named_folders(tmp_path):
    config = _config(
        tmp_path,
        """
        [telegram.folders.tech]
        title = "IT"
        processing = "local"

        [telegram.folders.off]
        title = "Not selected"
        enabled = false
        """,
    )

    assert list(config.telegram_folders) == ["tech"]
    assert config.telegram_folders["tech"].title == "IT"
    assert config.telegram_folders["tech"].processing == "local"


def test_folder_discovery_keeps_cursors_and_filters_channels(tmp_path):
    from gleanerd.sources.telegram_folders import discover_folder_sources

    config = _config(
        tmp_path,
        """
        [telegram.folders.tech]
        title = "IT"

        [sources.explicit]
        folder = "tech"
        kind = "telegram"
        channel = "explicit_channel"

        [telegram.folders.tech.topics.tech]
        [telegram.folders.tech.topics.tech.telegram]
        channel = "https://t.me/output_channel"
        """,
    )
    folder = DialogFilter(
        8,
        TextWithEntities("IT", []),
        pinned_peers=[InputPeerChannel(1002, 1)],
        include_peers=[
            *(InputPeerChannel(number, 1) for number in range(1001, 1008)),
            InputPeerUser(2001, 1),
        ],
        exclude_peers=[InputPeerChannel(1007, 1)],
    )
    client = _FolderClient(
        folder,
        [
            _channel(1001, "original_channel"),
            _channel(1002, "pinned_channel"),
            _channel(1003, "left_channel", left=True),
            _channel(1004, "group_channel", broadcast=False),
            _channel(1005, "output_channel"),
            _channel(1006, "explicit_channel"),
            _channel(1007, "excluded_channel"),
            _channel(1008, "not_in_folder"),
        ],
    )
    with closing(open_database(tmp_path / "pilot.sqlite3")) as db:
        save_source(db, Source("user_chosen_key", "telegram", "1001", cursor="41"))
        groups = asyncio.run(
            discover_folder_sources(cast(TelegramClient, client), config, db)
        )

        assert tuple(groups) == ("tech",)
        assert groups["tech"]["user_chosen_key"] == -1000000001001
        assert set(groups["tech"].values()) == {-1000000001001, -1000000001002}
        assert read_history_cursor(db, "user_chosen_key") == 41


def test_folder_cache_reuses_policy_without_accepting_stale_titles(tmp_path):
    from gleanerd.sources.telegram_folders import (
        apply_folder_sources,
        save_folder_sources,
    )

    config = _config(
        tmp_path,
        """
        [telegram.folders.tech]
        title = "IT"
        processing = "local"
        """,
    )
    save_folder_sources(config, tmp_path, {"tech": {"old_key": -1000000001001}})
    effective = apply_folder_sources(config, tmp_path)
    assert telegram_sources(effective) == {"old_key": -1000000001001}
    assert source_processing(effective, "old_key") == "local"

    renamed = _config(tmp_path, '[telegram.folders.tech]\ntitle = "Other"\n')
    assert telegram_sources(apply_folder_sources(renamed, tmp_path)) == {}
    disabled = _config(
        tmp_path, '[telegram.folders.tech]\ntitle = "IT"\nenabled = false\n'
    )
    assert telegram_sources(apply_folder_sources(disabled, tmp_path)) == {}


def test_broadcast_filter_honors_flags_but_keeps_an_explicit_pin(tmp_path):
    from gleanerd.sources.telegram_folders import discover_folder_sources

    config = _config(tmp_path, '[telegram.folders.tech]\ntitle = "IT"\n')
    folder = DialogFilter(
        8,
        TextWithEntities("IT", []),
        pinned_peers=[InputPeerChannel(1005, 1)],
        include_peers=[],
        exclude_peers=[],
        broadcasts=True,
        exclude_read=True,
        exclude_muted=True,
        exclude_archived=True,
    )
    client = _FolderClient(
        folder,
        [_channel(number, f"channel_{number}") for number in range(1001, 1006)],
        dialog_settings={
            1002: {"unread_count": 0},
            1003: {
                "notify_settings": SimpleNamespace(
                    mute_until=datetime.max.replace(tzinfo=UTC)
                )
            },
            1004: {"folder_id": 1},
            1005: {"folder_id": 1, "unread_count": 0},
        },
    )
    with closing(open_database(tmp_path / "pilot.sqlite3")) as db:
        groups = asyncio.run(
            discover_folder_sources(cast(TelegramClient, client), config, db)
        )

    assert set(groups["tech"].values()) == {-1000000001001, -1000000001005}


@pytest.mark.parametrize("match_count", [0, 2])
def test_folder_title_must_identify_exactly_one_filter(tmp_path, match_count):
    from gleanerd.sources.telegram import TelegramSourceError
    from gleanerd.sources.telegram_folders import discover_folder_sources

    config = _config(tmp_path, '[telegram.folders.tech]\ntitle = "IT"\n')
    folders = [
        DialogFilter(number, TextWithEntities("IT", []), [], [], [])
        for number in range(8, 8 + match_count)
    ]
    client = _FolderClient(folders, [])
    with (
        closing(open_database(tmp_path / "pilot.sqlite3")) as db,
        pytest.raises(TelegramSourceError, match="exactly one matching folder title"),
    ):
        asyncio.run(discover_folder_sources(cast(TelegramClient, client), config, db))


def test_explicit_source_overrides_its_folders_criteria(tmp_path):
    from gleanerd.sources.telegram_folders import (
        apply_folder_sources,
        discover_folder_sources,
        save_folder_sources,
    )

    config = _config(
        tmp_path,
        """
        [criteria]
        shared = "The article announces a new release."
        drop = "The article describes a trial period."
        initial = "The article promotes a newsletter."
        later = "The article announces a compatibility fix."
        explicit = "The article describes a migration."

        [telegram.folders.first]
        title = "First"
        processing = "external"
        highlight = ["shared", "drop"]
        ignore = ["initial"]

        [telegram.folders.second]
        title = "Second"
        processing = "local"
        highlight = ["later"]
        ignore = ["shared"]

        [sources.explicit]
        kind = "telegram"
        channel = "explicit_channel"
        processing = "external"
        highlight = ["explicit"]
        ignore = ["shared"]
        disable = ["drop"]
        """,
    )
    folders = [
        DialogFilter(
            number,
            TextWithEntities(title, []),
            [],
            [InputPeerChannel(channel, 1)],
            [],
        )
        for number, title, channel in [(8, "First", 1001), (9, "Second", 1002)]
    ]
    client = _FolderClient(
        folders,
        [_channel(1001, "explicit_channel"), _channel(1002, "folder_input")],
    )
    with closing(open_database(tmp_path / "pilot.sqlite3")) as db:
        groups = asyncio.run(
            discover_folder_sources(cast(TelegramClient, client), config, db)
        )

    assert config.criteria["shared"] == "The article announces a new release."
    assert groups == {
        "first": {"explicit": -1000000001001},
        "second": {"telegram-1002": -1000000001002},
    }
    save_folder_sources(config, tmp_path, groups)
    effective = apply_folder_sources(config, tmp_path)
    assert telegram_sources(effective) == {
        "explicit": "@explicit_channel",
        "telegram-1002": -1000000001002,
    }
    assert source_processing(effective, "explicit") == "external"
    assert source_processing(effective, "telegram-1002") == "local"
    assert effective.source_criteria == {
        "explicit": {"explicit": "highlight", "initial": "ignore", "shared": "ignore"},
        "telegram-1002": {"later": "highlight", "shared": "ignore"},
    }


@pytest.mark.parametrize(
    "scope",
    [
        '[sources.explicit]\nkind = "telegram"\nchannel = "explicit_channel"\n',
        '[telegram.folders.first]\ntitle = "First"\n',
    ],
)
def test_unknown_criterion_is_rejected_at_config_load(tmp_path, scope):
    from gleanerd.config import ConfigError

    with pytest.raises(ConfigError, match="undefined") as failure:
        _config(
            tmp_path,
            '[criteria]\nknown = "Private prompt text"\n'
            + scope
            + 'highlight = ["undefined"]\n',
        )

    assert "Private prompt text" not in str(failure.value)


def test_source_criterion_cannot_have_two_overrides(tmp_path):
    from gleanerd.config import ConfigError

    with pytest.raises(ConfigError):
        _config(
            tmp_path,
            """
            [criteria]
            known = "The article describes a migration."

            [sources.explicit]
            kind = "telegram"
            channel = "explicit_channel"
            ignore = ["known"]
            disable = ["known"]
            """,
        )


def test_channel_in_two_folders_stops_discovery(tmp_path):
    from gleanerd.sources.telegram import TelegramSourceError
    from gleanerd.sources.telegram_folders import discover_folder_sources

    config = _config(
        tmp_path,
        '[telegram.folders.it]\ntitle = "IT"\n'
        '[telegram.folders.politics]\ntitle = "Politics"\n',
    )
    shared = _channel(1001, "shared")
    peer = InputPeerChannel(1001, 1)
    folders = [
        DialogFilter(8, TextWithEntities("IT", []), [], [peer], []),
        DialogFilter(9, TextWithEntities("Politics", []), [], [peer], []),
    ]
    client = _FolderClient(folders, [shared])
    with (
        closing(open_database(tmp_path / "pilot.sqlite3")) as db,
        pytest.raises(
            TelegramSourceError, match="in Telegram folders 'IT' and 'Politics'"
        ),
    ):
        asyncio.run(discover_folder_sources(cast(TelegramClient, client), config, db))


def test_an_output_channel_in_two_folders_is_skipped_not_an_error(tmp_path):
    from dataclasses import replace

    from gleanerd.sources.telegram_folders import discover_folder_sources

    config = _config(
        tmp_path,
        '[telegram.folders.it]\ntitle = "IT"\n'
        '[telegram.folders.politics]\ntitle = "Politics"\n',
    )
    output = _channel(1001, "output")
    config = replace(config, export_channels=frozenset({"@output"}))
    peer = InputPeerChannel(1001, 1)
    folders = [
        DialogFilter(8, TextWithEntities("IT", []), [], [peer], []),
        DialogFilter(9, TextWithEntities("Politics", []), [], [peer], []),
    ]
    client = _FolderClient(folders, [output])
    with closing(open_database(tmp_path / "pilot.sqlite3")) as db:
        groups = asyncio.run(
            discover_folder_sources(cast(TelegramClient, client), config, db)
        )
    assert groups == {"it": {}, "politics": {}}


def test_folder_members_among_the_dialogs_are_not_requested(tmp_path):
    from gleanerd.sources.telegram_folders import discover_folder_sources

    config = _config(
        tmp_path,
        """
        [telegram.folders.tech]
        title = "IT"
        """,
    )
    folder = DialogFilter(
        8,
        TextWithEntities("IT", []),
        pinned_peers=[],
        include_peers=[InputPeerChannel(1001, 1), InputPeerChannel(1002, 1)],
        exclude_peers=[],
    )
    known = _channel(1001, "known_channel")
    client = _FolderClient(folder, [_channel(1002, "other_channel")])

    with closing(open_database(tmp_path / "pilot.sqlite3")) as db:
        groups = asyncio.run(
            discover_folder_sources(
                cast(TelegramClient, client), config, db, {1001: known}
            )
        )

    assert set(groups["tech"].values()) == {-1000000001001, -1000000001002}
