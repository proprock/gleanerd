import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import cast

import pytest
from telethon import TelegramClient
from telethon.errors import ChannelInvalidError, FloodWaitError
from telethon.tl.functions.channels import (
    CreateChannelRequest,
    EditAdminRequest,
    GetChannelsRequest,
)
from telethon.tl.functions.messages import (
    GetDialogFiltersRequest,
    UpdateDialogFilterRequest,
)
from telethon.tl.types import (
    Channel,
    ChatPhotoEmpty,
    DialogFilter,
    InputPeerChannel,
    InputPeerUser,
    TextWithEntities,
)

from gleanerd.config import Config
from gleanerd.export.channels import apply_topic_channels, ensure_topic_channels

_DATE = datetime(2026, 12, 15, tzinfo=UTC)
_CONFIG = Config(
    managed_topics={"opensource": "IT.OpenSource"}, output_folder="GleanerD"
)


def _channel(number, title="Channel"):
    return Channel(
        number, title, ChatPhotoEmpty(), _DATE, broadcast=True, access_hash=number
    )


class FakeTelegram:
    """Serves the requests channel creation uses; never reaches Telegram."""

    def __init__(self, filters=(), *, fail_admin=False):
        self.channels: dict[int, Channel] = {}
        self.filters = list(filters)
        self.requests: list[object] = []
        self.fail_admin = fail_admin

    async def get_entity(self, peer):
        raise ValueError("A user session cannot find an uncached channel.")

    async def get_input_entity(self, name):
        assert name == "gleaner_bot"
        return InputPeerUser(900, 9)

    async def __call__(self, request):
        self.requests.append(request)
        if isinstance(request, CreateChannelRequest):
            channel = _channel(500 + len(self.channels), request.title)
            self.channels[channel.id] = channel
            return SimpleNamespace(chats=[channel])
        if isinstance(request, GetChannelsRequest):
            (wanted,) = request.id
            if wanted.channel_id not in self.channels:
                raise ChannelInvalidError(request)
            return SimpleNamespace(chats=[self.channels[wanted.channel_id]])
        if isinstance(request, EditAdminRequest) and self.fail_admin:
            raise ConnectionError("interrupted")
        if isinstance(request, GetDialogFiltersRequest):
            return SimpleNamespace(filters=list(self.filters))
        if isinstance(request, UpdateDialogFilterRequest):
            self.filters = [f for f in self.filters if f.id != request.id]
            self.filters.append(request.filter)
        return None

    def kinds(self):
        return [type(request).__name__ for request in self.requests]


def _ensure(client, tmp_path, *, bot="gleaner_bot", config=_CONFIG):
    return asyncio.run(
        ensure_topic_channels(cast(TelegramClient, client), config, tmp_path, bot=bot)
    )


def test_missing_channel_is_created_set_up_and_routed(tmp_path):
    client = FakeTelegram()

    notes = _ensure(client, tmp_path)

    assert client.kinds() == [
        "CreateChannelRequest",
        "SetChatAvailableReactionsRequest",
        "EditAdminRequest",
        "GetDialogFiltersRequest",
        "UpdateDialogFilterRequest",
    ]
    create, reactions, admin, _, folder = cast(list, client.requests)
    assert (create.title, create.broadcast) == ("IT.OpenSource", True)
    assert reactions.reactions_limit == 1
    assert [r.emoticon for r in reactions.available_reactions.reactions] == [
        "👍",
        "👎",
        "🤔",
        "✍",
        "🥱",
    ]
    assert admin.user_id.user_id == 900
    assert admin.admin_rights.post_messages and admin.admin_rights.delete_messages
    assert folder.filter.title.text == "GleanerD" and folder.id == 2
    assert [p.channel_id for p in folder.filter.include_peers] == [500]
    assert "Created Telegram channel 'IT.OpenSource'" in notes[0]
    routed = apply_topic_channels(_CONFIG, tmp_path)
    assert routed.destinations == {"opensource": -1000000000500}
    assert -1000000000500 in routed.export_channels


def test_a_channel_set_up_before_a_reaction_existed_gets_it_once(tmp_path):
    client = FakeTelegram()
    _ensure(client, tmp_path)
    state_path = tmp_path / "telegram-channels.json"
    state = json.loads(state_path.read_text())
    state["opensource"]["reactions"] = ["👍", "👎", "🤔", "✍"]
    state_path.write_text(json.dumps(state))
    client.requests.clear()

    _ensure(client, tmp_path)

    assert client.kinds() == [
        "GetChannelsRequest",
        "SetChatAvailableReactionsRequest",
        "GetDialogFiltersRequest",
    ]
    reactions = client.requests[1]
    assert reactions.available_reactions.reactions[-1].emoticon == "🥱"
    client.requests.clear()
    _ensure(client, tmp_path)
    assert client.kinds() == ["GetChannelsRequest", "GetDialogFiltersRequest"]


def test_the_trash_channel_does_not_allow_the_routine_reaction(tmp_path):
    client = FakeTelegram()
    config = Config(managed_topics={"trash": "SPAM"}, output_folder="GleanerD")

    _ensure(client, tmp_path, config=config)

    reactions = cast(list, client.requests)[1]
    assert [r.emoticon for r in reactions.available_reactions.reactions] == [
        "👍",
        "👎",
        "🤔",
        "✍",
    ]


def test_a_second_start_creates_nothing(tmp_path):
    client = FakeTelegram()
    _ensure(client, tmp_path)
    client.requests.clear()

    assert _ensure(client, tmp_path) == []
    assert client.kinds() == ["GetChannelsRequest", "GetDialogFiltersRequest"]


def test_an_interrupted_start_finishes_without_a_duplicate(tmp_path):
    client = FakeTelegram(fail_admin=True)
    with pytest.raises(ConnectionError):
        _ensure(client, tmp_path)
    client.fail_admin = False
    client.requests.clear()

    _ensure(client, tmp_path)

    assert "CreateChannelRequest" not in client.kinds()
    assert "EditAdminRequest" in client.kinds()
    assert list(client.channels) == [500]


def test_existing_output_folder_keeps_its_chats(tmp_path):
    other = InputPeerChannel(77, 7)
    folder = DialogFilter(
        5, TextWithEntities("GleanerD", []), [], [other], [], broadcasts=True
    )
    client = FakeTelegram([folder])

    _ensure(client, tmp_path)

    (updated,) = client.filters
    assert updated.id == 5 and updated.broadcasts
    assert [p.channel_id for p in updated.include_peers] == [77, 500]


def test_without_the_bot_a_channel_waits_for_a_later_start(tmp_path):
    client = FakeTelegram()

    notes = _ensure(client, tmp_path, bot=None)

    assert "EditAdminRequest" not in client.kinds()
    assert any("waits for the service bot" in note for note in notes)
    client.requests.clear()
    _ensure(client, tmp_path)
    assert client.kinds()[:3] == [
        "GetChannelsRequest",
        "SetChatAvailableReactionsRequest",
        "EditAdminRequest",
    ]


def test_a_deleted_channel_of_a_configured_topic_is_created_again(tmp_path):
    client = FakeTelegram()
    _ensure(client, tmp_path)
    client.channels.clear()

    _ensure(client, tmp_path)

    assert list(client.channels) == [500]
    assert apply_topic_channels(_CONFIG, tmp_path).destinations == {
        "opensource": -1000000000500
    }
    assert client.kinds().count("CreateChannelRequest") == 2


def test_an_unreachable_telegram_never_creates_a_duplicate(tmp_path):
    client = FakeTelegram()
    _ensure(client, tmp_path)

    class Down(FakeTelegram):
        async def __call__(self, request):
            self.requests.append(request)
            raise FloodWaitError(request, capture=600)

    down = Down()
    down.channels = client.channels
    with pytest.raises(FloodWaitError):
        _ensure(down, tmp_path)
    assert down.kinds() == ["GetChannelsRequest"]


class _Flooded(FakeTelegram):
    """Asks for a wait before the first ``times`` requests of one kind."""

    def __init__(self, kind, seconds, times):
        super().__init__()
        self.kind, self.seconds, self.left = kind, seconds, times

    async def __call__(self, request):
        if type(request).__name__ == self.kind and self.left:
            self.left -= 1
            self.requests.append(request)
            raise FloodWaitError(request, capture=self.seconds)
        return await super().__call__(request)


def test_a_short_flood_wait_is_waited_out_and_the_request_repeated(
    tmp_path, monkeypatch
):
    from gleanerd.export import channels

    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(channels, "sleep", fake_sleep)
    client = _Flooded("SetChatAvailableReactionsRequest", 6, 1)

    _ensure(client, tmp_path)

    assert slept == [7]
    assert client.kinds().count("SetChatAvailableReactionsRequest") == 2
    assert apply_topic_channels(_CONFIG, tmp_path).destinations


def test_a_flood_wait_that_keeps_coming_is_raised_after_three_attempts(
    tmp_path, monkeypatch
):
    from gleanerd.export import channels

    async def no_sleep(seconds):
        pass

    monkeypatch.setattr(channels, "sleep", no_sleep)
    client = _Flooded("SetChatAvailableReactionsRequest", 6, 99)

    with pytest.raises(FloodWaitError):
        _ensure(client, tmp_path)

    assert client.kinds().count("SetChatAvailableReactionsRequest") == 3


def test_a_long_flood_wait_is_raised_at_once_and_setup_continues_later(
    tmp_path, monkeypatch
):
    client = _Flooded("SetChatAvailableReactionsRequest", 600, 1)

    with pytest.raises(FloodWaitError) as raised:
        _ensure(client, tmp_path)
    assert raised.value.seconds == 600
    assert client.kinds().count("SetChatAvailableReactionsRequest") == 1

    _ensure(client, tmp_path)

    assert json.loads((tmp_path / "telegram-channels.json").read_text())["opensource"][
        "ready"
    ]


def _ensure_labeling(client, tmp_path, *, bot="gleaner_bot", config=_CONFIG):
    from gleanerd.export.channels import ensure_labeling_channel

    return asyncio.run(
        ensure_labeling_channel(cast(TelegramClient, client), config, tmp_path, bot=bot)
    )


def test_labeling_channel_allows_the_three_answer_reactions(tmp_path):
    from gleanerd.export.channels import labeling_channel

    client = FakeTelegram()

    notes = _ensure_labeling(client, tmp_path)

    create, reactions, _, _, folder = cast(list, client.requests)
    assert create.title == "Labeling"
    assert reactions.reactions_limit == 1
    assert [r.emoticon for r in reactions.available_reactions.reactions] == [
        "👍",
        "👎",
        "🤔",
    ]
    assert [p.channel_id for p in folder.filter.include_peers] == [500]
    assert "Created Telegram channel 'Labeling'" in notes[0]
    assert labeling_channel(tmp_path) == -1000000000500
    assert apply_topic_channels(_CONFIG, tmp_path).destinations == {}


def test_labeling_channel_is_kept_beside_the_topic_channels(tmp_path):
    client = FakeTelegram()
    _ensure(client, tmp_path)
    _ensure_labeling(client, tmp_path)
    client.requests.clear()

    assert _ensure(client, tmp_path) == []
    assert _ensure_labeling(client, tmp_path) == []
    assert list(client.channels) == [500, 501]
    assert apply_topic_channels(_CONFIG, tmp_path).destinations == {
        "opensource": -1000000000500
    }


def test_listener_resumes_setup_after_the_wait_without_a_restart(tmp_path, monkeypatch):
    from gleanerd import app

    slept, attempts = [], []

    async def fake_sleep(seconds):
        slept.append(seconds)

    async def fake_ensure(client, config, data_dir, bot):
        attempts.append(bot)
        if len(attempts) == 1:
            raise FloodWaitError(None, capture=120)
        return ["Created Telegram channel 'IT.OpenSource' for 'opensource'."]

    monkeypatch.setattr(app.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(app, "_ensure_outputs", fake_ensure)

    asyncio.run(app._resume_outputs(object(), _CONFIG, tmp_path, "gleaner_bot", 600))

    assert slept == [601, 121]
    assert len(attempts) == 2


def test_listener_stops_resuming_after_an_error_that_a_wait_cannot_fix(
    tmp_path, monkeypatch
):
    from gleanerd import app
    from gleanerd.config import ConfigError

    attempts = []

    async def fake_sleep(seconds):
        pass

    async def fake_ensure(client, config, data_dir, bot):
        attempts.append(1)
        raise ConfigError("broken state")

    monkeypatch.setattr(app.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(app, "_ensure_outputs", fake_ensure)

    asyncio.run(app._resume_outputs(object(), _CONFIG, tmp_path, "gleaner_bot", 5))

    assert attempts == [1]


def test_topics_with_one_title_share_one_channel(tmp_path):
    config = Config(
        managed_topics={"it.misc": "misc", "misc.misc": "misc", "it.ai": "AI"},
        output_folder="GleanerD",
    )
    client = FakeTelegram()

    _ensure(client, tmp_path, config=config)

    assert [
        r.title for r in client.requests if isinstance(r, CreateChannelRequest)
    ] == [
        "misc",
        "AI",
    ]
    routed = apply_topic_channels(config, tmp_path).destinations
    assert routed["it.misc"] == routed["misc.misc"] != routed["it.ai"]


def test_a_shared_channel_reuses_the_topic_channel_that_already_exists(tmp_path):
    old = Config(managed_topics={"misc.misc": "Misc.misc"}, output_folder="GleanerD")
    client = FakeTelegram()
    _ensure(client, tmp_path, config=old)
    before = apply_topic_channels(old, tmp_path).destinations["misc.misc"]
    shared = Config(
        managed_topics={"it.misc": "misc", "misc.misc": "misc"},
        output_folder="GleanerD",
    )
    client.requests.clear()

    _ensure(client, tmp_path, config=shared)

    assert not [r for r in client.requests if isinstance(r, CreateChannelRequest)]
    routed = apply_topic_channels(shared, tmp_path).destinations
    assert routed == {"it.misc": before, "misc.misc": before}
