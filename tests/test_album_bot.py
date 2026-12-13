"""Offline Bot API checks for caption-free album copies."""

import json
from types import SimpleNamespace

import pytest

from gleanerd.export.bot import BotSender
from gleanerd.export.telegram import RejectDelivery, RetryDelivery, UncertainDelivery

_SOURCE = -1001234567890
_DESTINATION = -1009876543210


@pytest.fixture
def bot(monkeypatch):
    state = SimpleNamespace(requests=[], status=200, reply=None, method="copyMessages")

    class Connection:
        def __init__(self, host, *, timeout):
            assert host == "api.telegram.org" and timeout > 0

        def connect(self):
            pass

        def request(self, method, path, *, body, headers):
            assert method == "POST"
            assert path == f"/bot123:synthetic/{state.method}"
            assert headers == {"Content-Type": "application/json"}
            state.requests.append(json.loads(body))

        def getresponse(self):
            return SimpleNamespace(
                status=state.status, read=lambda _: json.dumps(state.reply).encode()
            )

        def close(self):
            pass

    monkeypatch.setattr("gleanerd.export.bot.HTTPSConnection", Connection)
    return BotSender("123:synthetic"), state


@pytest.mark.parametrize("ids", [(1,), (2, 4, 9), tuple(range(1, 11))])
def test_album_copy_returns_first_confirmed_id_and_removes_captions(bot, ids):
    sender, state = bot
    state.reply = {
        "ok": True,
        "result": [{"message_id": 41 + i} for i in range(len(ids))],
    }
    assert sender.copy_album(_DESTINATION, _SOURCE, ids) == 41
    assert state.requests == [
        {
            "chat_id": _DESTINATION,
            "from_chat_id": _SOURCE,
            "message_ids": list(ids),
            "remove_caption": True,
        }
    ]


@pytest.mark.parametrize(
    "ids", [(), (2, 1), (2, 2), (0,), (-1,), (True,), (1.0,), tuple(range(1, 12))]
)
def test_invalid_album_ids_rejected_before_io(bot, ids):
    sender, state = bot
    with pytest.raises(RejectDelivery):
        sender.copy_album(_DESTINATION, _SOURCE, ids)
    assert not state.requests


def test_all_album_items_inaccessible_is_a_rejection(bot):
    sender, state = bot
    state.reply = {"ok": True, "result": []}
    with pytest.raises(RejectDelivery):
        sender.copy_album(_DESTINATION, _SOURCE, (1, 2))


@pytest.mark.parametrize(
    "result",
    [
        [{"message_id": 41}],
        [{"message_id": 41}, {"message_id": False}],
        [{"message_id": 41}, {"message_id": 41}],
        [{"message_id": 41}, {"message_id": 0}],
        [{"message_id": 41}, None],
        {"message_id": 41},
        None,
    ],
)
def test_partial_or_malformed_confirmation_is_uncertain(bot, result):
    sender, state = bot
    state.reply = {"ok": True, "result": result}
    with pytest.raises(UncertainDelivery):
        sender.copy_album(_DESTINATION, _SOURCE, (1, 2))


def test_album_copy_respects_explicit_retry_delay(bot):
    sender, state = bot
    state.status = 429
    state.reply = {"ok": False, "error_code": 429, "parameters": {"retry_after": 73}}
    with pytest.raises(RetryDelivery) as error:
        sender.copy_album(_DESTINATION, _SOURCE, (1, 2))
    assert error.value.retry_after == 73


def test_delete_messages_sends_exact_ids(bot):
    sender, state = bot
    state.method = "deleteMessages"
    state.reply = {"ok": True, "result": True}
    sender.delete_messages(_DESTINATION, (41, 47, 49))
    assert state.requests == [{"chat_id": _DESTINATION, "message_ids": [41, 47, 49]}]


def test_delete_messages_requires_confirmation(bot):
    sender, state = bot
    state.method = "deleteMessages"
    state.reply = {"ok": True, "result": False}
    with pytest.raises(UncertainDelivery):
        sender.delete_messages(_DESTINATION, (41,))
