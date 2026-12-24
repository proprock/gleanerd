import asyncio
import json
from contextlib import closing
from datetime import UTC, datetime, timedelta
from typing import cast

import pytest
from telethon import TelegramClient
from telethon.errors import FloodWaitError
from telethon.tl.functions.channels import ReadHistoryRequest
from telethon.tl.types import (
    InputPeerChannel,
    Message,
    MessageReactions,
    PeerChannel,
    ReactionCount,
    ReactionEmoji,
)

from gleanerd.export.bot import BotSender, ButtonPress, summary_keyboard
from gleanerd.publications import Publication
from gleanerd.reactions import register_reaction_target
from gleanerd.sources.telegram_read import mark_sources_read, serve_read_button
from gleanerd.storage import (
    Source,
    Story,
    open_database,
    pending_publications,
    read_mark_targets,
    save_processing_result,
    save_publication,
    save_source,
    summary_export,
)

_NOW = datetime(2026, 12, 15, tzinfo=UTC)
_TOKEN = "123:fixture"


@pytest.fixture
def db(tmp_path):
    with closing(open_database(tmp_path / "read.db")) as db:
        save_source(db, Source("news", "telegram", "1001"))
        save_source(db, Source("blog", "telegram", "1002"))
        yield db


_CHANNEL = -100777


def _export(db, key, summary_id, channel=_CHANNEL):
    """An export to ``channel`` whose summary with the button is ``summary_id``."""
    db.execute(
        "INSERT OR IGNORE INTO delivery_editions (edition_key, created_at) VALUES (?, ?)",
        (key, _NOW.isoformat()),
    )
    db.execute(
        """INSERT INTO channel_exports (destination, export_key, finished_at,
            summary_status, summary_message_id, unread_at)
        VALUES (?, ?, ?, 'sent', ?, ?)""",
        (str(channel), key, _NOW.isoformat(), summary_id, _NOW.isoformat()),
    )


def _post(db, source, message, *, sent_to=None, story=None, export="e1", ids=None):
    """Store a post; with ``sent_to`` its story goes there in ``export`` as ``ids``."""
    save_publication(db, Publication(source, str(message), f"Post {message}", _NOW))
    item = next(
        p
        for p in pending_publications(db, limit=100)
        if p.publication.source_id == source and p.publication.native_id == str(message)
    )
    story_id = story or f"{source}{message}"
    first = story is None
    save_processing_result(
        db,
        item,
        Story(story_id, "x", "", 0, 1),
        contribution="original" if first else "repeat",
        record_update=first,
    )
    if sent_to is not None and first:
        key = f"part-{story_id}"
        ids = ids or (message + 1000,)
        db.execute(
            "INSERT OR IGNORE INTO delivery_editions (edition_key, created_at) VALUES (?, ?)",
            (export, _NOW.isoformat()),
        )
        db.execute(
            """INSERT INTO deliveries (destination, delivery_key, payload, status,
                message_id, message_ids, edition_key)
            VALUES (?, ?, '{}', 'sent', ?, ?, ?)""",
            (str(sent_to), key, ids[0], json.dumps(list(ids)), export),
        )
        db.execute(
            """INSERT INTO delivery_updates (story_id, number, destination, delivery_key)
            VALUES (?, 1, ?, ?)""",
            (story_id, str(sent_to), key),
        )
        register_reaction_target(db, sent_to, ids, ((story_id, 1),))


def test_a_source_is_marked_up_to_its_newest_original_in_the_export(db):
    _post(db, "news", 10, sent_to=_CHANNEL)
    _post(db, "news", 12, sent_to=_CHANNEL, export="e2")
    _post(db, "news", 15, sent_to=-200)
    _post(db, "news", 13)
    _post(db, "blog", 7, sent_to=-200)

    assert read_mark_targets(db, str(_CHANNEL), "e1") == {"news": (1001, 10)}
    assert read_mark_targets(db, str(_CHANNEL), "e2") == {"news": (1001, 12)}


def test_a_repeat_behind_a_sent_story_counts_as_its_original(db):
    _post(db, "news", 10, sent_to=_CHANNEL)
    _post(db, "blog", 9, story="news10")

    assert read_mark_targets(db, str(_CHANNEL), "e1") == {
        "news": (1001, 10),
        "blog": (1002, 9),
    }


def _reacted(message_id, emoji):
    reactions = MessageReactions(
        results=[ReactionCount(reaction=ReactionEmoji(emoji), count=1, chosen_order=1)]
    )
    return Message(
        id=message_id,
        peer_id=PeerChannel(100),
        date=_NOW,
        message="",
        reactions=reactions,
    )


class _Reader:
    """A fake reader client: marks sources read, reads reactions, deletes."""

    def __init__(
        self,
        flood_after=None,
        flood_deletes=0,
        reactions=None,
        *,
        flood_reads=0,
        wait=120,
    ):
        self.read = []
        self.deleted = []
        self.flood_after = flood_after
        self.flood_deletes = flood_deletes
        self.flood_reads = flood_reads
        self.reactions = reactions or {}
        # Seconds Telegram asks to wait; more than a minute is not waited out.
        self.wait = wait
        self.slept = []

    async def sleep(self, seconds):
        self.slept.append(seconds)
        self.flood_after = None

    async def get_input_entity(self, peer):
        if isinstance(peer, int):
            return peer
        return InputPeerChannel(peer.channel_id, 1)

    async def __call__(self, request):
        assert isinstance(request, ReadHistoryRequest)
        if self.flood_after is not None and len(self.read) >= self.flood_after:
            raise FloodWaitError(request=None, capture=self.wait)
        self.read.append((request.channel.channel_id, request.max_id))
        return True

    async def get_messages(self, channel, ids):
        if self.flood_reads:
            self.flood_reads -= 1
            raise FloodWaitError(request=None, capture=self.wait)
        return [
            _reacted(mid, self.reactions[mid]) for mid in ids if mid in self.reactions
        ]

    async def delete_messages(self, channel, ids):
        if self.flood_deletes:
            self.flood_deletes -= 1
            raise FloodWaitError(request=None, capture=self.wait)
        self.deleted.append((channel, tuple(ids)))


def test_marking_reads_each_source_once_and_remembers_it(db):
    _post(db, "news", 10, sent_to=_CHANNEL)
    _post(db, "blog", 4, sent_to=_CHANNEL)
    reader = cast(TelegramClient, _Reader())

    assert asyncio.run(mark_sources_read(reader, db, _CHANNEL, "e1")) == (2, 0)
    assert sorted(cast(_Reader, reader).read) == [(1001, 10), (1002, 4)]
    assert asyncio.run(mark_sources_read(reader, db, _CHANNEL, "e1")) == (0, 0)
    _post(db, "news", 11, sent_to=_CHANNEL)
    assert read_mark_targets(db, str(_CHANNEL), "e1") == {"news": (1001, 11)}


def test_a_short_wait_while_marking_read_is_waited_out(db):
    _post(db, "news", 10, sent_to=_CHANNEL)
    _post(db, "blog", 4, sent_to=_CHANNEL)
    reader = _Reader(flood_after=1, wait=20)

    assert asyncio.run(
        mark_sources_read(
            cast(TelegramClient, reader), db, _CHANNEL, "e1", sleep=reader.sleep
        )
    ) == (2, 0)
    assert reader.slept == [20]


def test_a_flood_wait_leaves_the_rest_for_a_later_press(db):
    _post(db, "news", 10, sent_to=_CHANNEL)
    _post(db, "blog", 4, sent_to=_CHANNEL)

    assert asyncio.run(
        mark_sources_read(
            cast(TelegramClient, _Reader(flood_after=1)), db, _CHANNEL, "e1"
        )
    ) == (1, 1)
    assert len(read_mark_targets(db, str(_CHANNEL), "e1")) == 1


class _Bot(BotSender):
    def __init__(self, presses):
        super().__init__(_TOKEN)
        self.presses = presses
        self.answers = []
        self.keyboards = []

    def button_presses(self, offset):
        if not self.presses:
            raise asyncio.CancelledError
        return [self.presses.pop(0)]

    def answer(self, callback_id, text):
        self.answers.append((callback_id, text))

    def set_keyboard(self, chat_id, message_id, keyboard):
        self.keyboards.append((chat_id, message_id, keyboard))


_CLOCK = 1_000_000
_TOP = "https://t.me/c/777/1"


def _serve(db, reader, presses, *, delete, clock=_CLOCK):
    """Press ``(data, summary)`` buttons; a bare summary is a confirmed delete."""
    steps = []
    for item in presses:
        if isinstance(item, int):
            steps += (
                [("read", item), (f"confirm:{_CLOCK}", item)]
                if delete
                else [("read", item)]
            )
        else:
            steps.append(item)
    bot = _Bot(
        [
            ButtonPress(n, f"q{n}", 42, data, _CHANNEL, m)
            for n, (data, m) in enumerate(steps, 1)
        ]
    )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            serve_read_button(
                cast(TelegramClient, reader),
                db,
                bot,
                42,
                delete=delete,
                clock=lambda: clock,
                sleep=reader.sleep,
            )
        )
    return bot


def _results(bot):
    """Answers other than the confirmation prompts."""
    return [
        text
        for _, text in bot.answers
        if text != "Confirm to delete this export."
        and not text.startswith("Confirm to delete ")
    ]


def test_only_the_owners_press_marks_its_export_read(db):
    _export(db, "e1", 5)
    _post(db, "news", 10, sent_to=_CHANNEL)
    reader = _Reader()
    bot = _Bot(
        [
            ButtonPress(1, "stranger", 99, "read", _CHANNEL, 5),
            ButtonPress(2, "other", 42, "something", _CHANNEL, 5),
            ButtonPress(3, "owner", 42, "read", _CHANNEL, 5),
            ButtonPress(4, "lost", 42, "read", _CHANNEL, 77),
        ]
    )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(serve_read_button(cast(TelegramClient, reader), db, bot, 42))

    assert reader.read == [(1001, 10)] and reader.deleted == []
    assert bot.answers == [
        ("stranger", "Only the owner can."),
        ("owner", "Sources marked read: 1."),
        ("lost", "Unknown export."),
    ]
    ((chat, message, keyboard),) = bot.keyboards
    (row,) = keyboard["inline_keyboard"]
    assert (chat, message) == (_CHANNEL, 5)
    assert row[0] == {"text": "⏫ Top", "url": "https://t.me/c/777/1010"}
    assert row[1]["text"].startswith("✅ Read ") and "style" not in row[1]
    assert db.execute("SELECT read_at FROM channel_exports").fetchone()[0]


def _three_exports(db):
    """Exports e1..e3 (oldest first), summaries 11, 21, 31; e2 holds an album."""
    _export(db, "e1", 11)
    _post(db, "news", 10, sent_to=_CHANNEL, export="e1", ids=(1,))
    _post(db, "blog", 4, sent_to=_CHANNEL, export="e1", ids=(2,))
    _export(db, "e2", 21)
    _post(db, "news", 20, sent_to=_CHANNEL, export="e2", ids=(12, 13, 14))
    _export(db, "e3", 31)
    _post(db, "news", 30, sent_to=_CHANNEL, export="e3", ids=(22,))
    _post(db, "blog", 8, sent_to=_CHANNEL, export="e3", ids=(23,))
    return {11: (1, 2), 21: (12, 13, 14), 31: (22, 23)}


@pytest.mark.parametrize(
    "order",
    [(31, 21, 11), (11, 21, 31), (21, 31, 11)],
    ids=["newest-first", "oldest-first", "middle-first"],
)
def test_each_press_deletes_only_its_own_export(db, order):
    exports = _three_exports(db)
    reader = _Reader()

    bot = _serve(db, reader, list(order), delete=True)

    assert reader.deleted == [
        step
        for summary in order
        for step in ((_CHANNEL, exports[summary]), (_CHANNEL, (summary,)))
    ]
    assert len(_results(bot)) == 3
    assert all(text.endswith(" Export deleted.") for text in _results(bot))
    # Telegram keeps the newest mark per source, whatever the press order.
    marks = {}
    for channel, mark in reader.read:
        assert mark > marks.get(channel, 0)
        marks[channel] = mark
    assert marks == {1001: 30, 1002: 8}
    assert all(summary_export(db, _CHANNEL, summary) is None for summary in exports)


def test_pressing_an_older_export_marks_only_its_own_originals(db):
    _three_exports(db)
    reader = _Reader()

    _serve(db, reader, [11], delete=True)

    assert sorted(reader.read) == [(1001, 10), (1002, 4)]
    assert summary_export(db, _CHANNEL, 21) == "e2"
    assert summary_export(db, _CHANNEL, 31) == "e3"


def test_the_owners_reactions_are_saved_before_the_export_is_deleted(db):
    _three_exports(db)
    reader = _Reader(reactions={12: "👍", 2: "👎"})

    _serve(db, reader, [21], delete=True)

    rows = db.execute(
        """SELECT o.message_id, o.reaction, t.active FROM telegram_reaction_observations o
        JOIN telegram_reaction_targets t USING (destination, message_id)"""
    ).fetchall()
    assert [tuple(row) for row in rows] == [(12, "👍", 0)]
    assert (
        db.execute(
            "SELECT count(*) FROM telegram_reaction_targets WHERE active = 1"
        ).fetchone()[0]
        == 4
    )


def test_a_wait_while_deleting_keeps_the_button_for_another_press(db):
    _three_exports(db)
    reader = _Reader(flood_deletes=1)

    bot = _serve(db, reader, [21, 21], delete=True)

    assert _results(bot) == [
        "Sources marked read: 1. Not deleted: press again later.",
        "Sources marked read: 0. Export deleted.",
    ]
    assert reader.deleted == [(_CHANNEL, (12, 13, 14)), (_CHANNEL, (21,))]
    assert summary_export(db, _CHANNEL, 21) is None


def test_news_control_anchor_is_deleted_last_with_problem_notice(db):
    _three_exports(db)
    db.execute(
        "UPDATE channel_exports SET summary_message_id = 14, problem_message_id = 21 WHERE export_key = 'e2'"
    )
    reader = _Reader(reactions={14: "👍"})

    _serve(db, reader, [14], delete=True)

    assert reader.deleted == [(_CHANNEL, (12, 13, 21)), (_CHANNEL, (14,))]
    assert tuple(
        db.execute(
            """SELECT o.message_id, o.reaction, t.active FROM telegram_reaction_observations o
        JOIN telegram_reaction_targets t USING (destination, message_id)"""
        ).fetchone()
    ) == (14, "👍", 0)
    assert summary_export(db, _CHANNEL, 14) is None


def test_failed_anchor_delete_preserves_the_button_and_retries_last(db):
    _three_exports(db)
    db.execute(
        "UPDATE channel_exports SET summary_message_id = 14 WHERE export_key = 'e2'"
    )

    class Limited(_Reader):
        limited = True

        async def delete_messages(self, channel, ids):
            if self.limited and 14 in ids:
                self.limited = False
                raise FloodWaitError(request=None, capture=120)
            await super().delete_messages(channel, ids)

    reader = Limited(reactions={14: "👍"})
    first = _serve(db, reader, [14], delete=True)

    assert _results(first) == [
        "Sources marked read: 1. Not deleted: press again later."
    ]
    assert reader.deleted == [(_CHANNEL, (12, 13))]
    assert summary_export(db, _CHANNEL, 14) == "e2"

    _serve(db, reader, [14], delete=True)

    assert reader.deleted == [
        (_CHANNEL, (12, 13)),
        (_CHANNEL, (12, 13)),
        (_CHANNEL, (14,)),
    ]
    assert summary_export(db, _CHANNEL, 14) is None


def test_a_short_wait_while_deleting_is_waited_out(db):
    _three_exports(db)
    reader = _Reader(flood_deletes=1, wait=20)

    bot = _serve(db, reader, [21], delete=True)

    assert _results(bot) == ["Sources marked read: 1. Export deleted."]
    assert reader.slept == [20]
    assert summary_export(db, _CHANNEL, 21) is None


def test_a_short_wait_while_saving_reactions_is_waited_out(db):
    _three_exports(db)
    reader = _Reader(reactions={12: "👍"}, flood_reads=1, wait=15)

    bot = _serve(db, reader, [21], delete=True)

    assert _results(bot) == ["Sources marked read: 1. Export deleted."]
    assert reader.slept == [15]


def test_an_export_whose_reactions_were_not_read_is_not_deleted(db):
    _three_exports(db)

    class Unconfirmed(_Reader):
        async def get_messages(self, channel, ids):
            return None

    reader = Unconfirmed(reactions={12: "👍"})
    bot = _serve(db, reader, [21], delete=True)

    assert _results(bot) == ["Sources marked read: 1. Not deleted: press again later."]
    assert reader.deleted == []
    assert summary_export(db, _CHANNEL, 21) is not None


def test_without_delete_on_read_nothing_is_deleted(db):
    _three_exports(db)
    reader = _Reader()

    _serve(db, reader, [21], delete=False)

    assert reader.deleted == []
    assert summary_export(db, _CHANNEL, 21) == "e2"


def test_a_delete_press_only_asks_for_confirmation(db):
    _three_exports(db)
    reader = _Reader()

    bot = _serve(db, reader, [("read", 21)], delete=True)

    assert reader.read == [] and reader.deleted == []
    ((_, message, keyboard),) = bot.keyboards
    assert message == 21
    assert keyboard == summary_keyboard(_TOP, confirm_stamp=_CLOCK)


def test_cancel_restores_the_buttons_and_keeps_the_export(db):
    _three_exports(db)
    reader = _Reader()

    bot = _serve(db, reader, [("read", 21), ("cancel", 21)], delete=True)

    assert reader.read == [] and reader.deleted == []
    assert bot.keyboards[-1][2] == summary_keyboard(_TOP, delete=True)
    assert _results(bot) == ["Cancelled."]


def test_a_late_confirmation_deletes_nothing(db):
    _three_exports(db)
    reader = _Reader()

    bot = _serve(db, reader, [21], delete=True, clock=_CLOCK + 31)

    assert reader.read == [] and reader.deleted == []
    assert _results(bot) == ["Expired: press again."]
    assert summary_export(db, _CHANNEL, 21) == "e2"


def test_bot_requests_carry_the_button_and_parse_presses(monkeypatch):
    calls = []

    def request(self, method, data, *, timeout=None, max_reply=None):
        calls.append((method, data, max_reply))
        if method == "getUpdates":
            return [
                {
                    "update_id": 8,
                    "callback_query": {
                        "id": "q",
                        "from": {"id": 42},
                        "data": "read",
                        "message": {"message_id": 5, "chat": {"id": -100}},
                    },
                },
                {"update_id": 9, "message": {"text": "hi"}},
            ]
        return {"message_id": 3}

    monkeypatch.setattr(BotSender, "_request", request)
    bot = BotSender(_TOKEN)

    assert bot.send(-100, "Summary", reply_markup=summary_keyboard(None)) == 3
    assert calls[0][1]["reply_markup"] == summary_keyboard(None)
    first, second = bot.button_presses(None)
    method, data, max_reply = calls[1]
    assert method == "getUpdates" and data["limit"] == 20
    assert max_reply is not None and max_reply > 32768
    assert first == ButtonPress(8, "q", 42, "read", -100, 5)
    assert second.update_id == 9 and not second.callback_id


def test_a_bot_summary_carries_the_link_and_read_buttons(db, monkeypatch):
    from gleanerd.export.summary import close_exports

    sent = []

    def request(self, method, data, *, timeout=None, max_reply=None):
        sent.append(data)
        return {"message_id": 7}

    monkeypatch.setattr(BotSender, "_request", request)
    db.execute(
        """INSERT INTO channel_exports
        (destination, export_key, finished_at, summary_html, summary_status,
         unread_at)
        VALUES ('-100123', 'k', '2026-12-15', 'Summary', 'pending', '2026-12-15')"""
    )

    class Reader:
        def mark_unread(self, destination):
            raise AssertionError("The channel was already marked unread")

    _post(db, "news", 10, sent_to=-100123, export="k")

    assert close_exports(db, Reader(), BotSender(_TOKEN), delete=True) == (7,)
    assert sent[0]["reply_markup"] == {
        "inline_keyboard": [
            [
                {"text": "⏫ Top", "url": "https://t.me/c/123/1010"},
                {
                    "text": "🗑 Read & delete all",
                    "callback_data": "read_all",
                    "style": "danger",
                },
            ]
        ]
    }
    assert summary_keyboard(None)["inline_keyboard"] == [
        [{"text": "✅ Mark read", "callback_data": "read"}]
    ]


def test_a_large_update_reply_is_still_parsed():
    from gleanerd.export.bot import _response_result

    body = json.dumps({"ok": True, "result": [{"update_id": 1, "x": "y" * 40000}]})
    assert _response_result(200, body.encode(), 1 << 20) == [
        {"update_id": 1, "x": "y" * 40000}
    ]


def _staggered_exports(db):
    """Exports e1..e3 finished an hour apart, with an older one elsewhere."""
    deleted = _three_exports(db)
    for hours, key in enumerate(("e1", "e2", "e3")):
        db.execute(
            "UPDATE channel_exports SET finished_at = ? WHERE export_key = ?",
            ((_NOW + timedelta(hours=hours)).isoformat(), key),
        )
    _export(db, "e0", 5, channel=-100888)
    db.execute(
        "UPDATE channel_exports SET finished_at = ? WHERE export_key = 'e0'",
        ((_NOW - timedelta(hours=1)).isoformat(),),
    )
    return deleted


def _delete_all(db, reader, summary, *, clock=_CLOCK):
    return _serve(
        db,
        reader,
        [("read_all", summary), (f"confirm_all:{_CLOCK}", summary)],
        delete=True,
        clock=clock,
    )


def test_all_reads_and_deletes_every_export_up_to_the_pressed_one(db):
    _staggered_exports(db)
    reader = _Reader()

    bot = _delete_all(db, reader, 21)

    confirm = bot.keyboards[0][2]["inline_keyboard"][0][0]
    assert confirm["text"] == "⚠️ Delete 2 exports" and confirm["style"] == "danger"
    assert _results(bot) == ["Read and deleted 2 of 2 exports."]
    assert reader.deleted == [
        (_CHANNEL, (1, 2)),
        (_CHANNEL, (11,)),
        (_CHANNEL, (12, 13, 14)),
        (_CHANNEL, (21,)),
    ]
    assert summary_export(db, _CHANNEL, 31) == "e3"
    assert summary_export(db, -100888, 5) == "e0"


def test_test_export_buttons_on_last_news_delete_the_entire_test_sample(db):
    _export(db, "test:fixture", 13)
    db.executemany(
        "INSERT INTO telegram_test_parts (part_number, destination, message_ids) VALUES (?, ?, ?)",
        [(1, _CHANNEL, json.dumps([11, 12])), (2, _CHANNEL, json.dumps([13]))],
    )
    reader = _Reader()

    _delete_all(db, reader, 13)

    assert reader.deleted == [(_CHANNEL, (11, 12)), (_CHANNEL, (13,))]
    assert db.execute("SELECT count(*) FROM telegram_test_parts").fetchone()[0] == 0
    assert summary_export(db, _CHANNEL, 13) is None


def test_all_stops_at_a_long_wait_and_keeps_the_rest(db):
    _staggered_exports(db)

    class Limited(_Reader):
        async def delete_messages(self, channel, ids):
            if 12 in ids:
                raise FloodWaitError(request=None, capture=120)
            await super().delete_messages(channel, ids)

    reader = Limited()
    bot = _delete_all(db, reader, 21)

    assert _results(bot) == [
        "Read and deleted 1 of 2 exports. 1 remain: press again later."
    ]
    assert summary_export(db, _CHANNEL, 11) is None
    assert summary_export(db, _CHANNEL, 21) == "e2"
    # Message 1 went with the first export; Top opens the oldest one left.
    assert bot.keyboards[-1] == (
        _CHANNEL,
        21,
        summary_keyboard("https://t.me/c/777/12", delete=True),
    )


def test_a_late_confirmation_of_all_deletes_nothing(db):
    _staggered_exports(db)
    reader = _Reader()

    bot = _delete_all(db, reader, 21, clock=_CLOCK + 31)

    assert reader.read == [] and reader.deleted == []
    assert _results(bot) == ["Expired: press again."]


_TRASH = -100999


def _trash_export(db):
    """Export t1 to the trash channel: posts 41 (news 50), 42 and 43, summary 44."""
    from gleanerd.reactions import register_rejected_target

    _export(db, "t1", 44, channel=_TRASH)
    for message, number in ((41, 50), (42, 51), (43, 52)):
        save_publication(db, Publication("news", str(number), f"Ad {number}", _NOW))
        (publication,) = db.execute(
            "SELECT id FROM publications WHERE native_id = ?", (str(number),)
        ).fetchone()
        key = f"trash-{number}"
        db.execute(
            """INSERT INTO deliveries (destination, delivery_key, payload, status,
                message_id, message_ids, edition_key)
            VALUES (?, ?, '{}', 'sent', ?, ?, 't1')""",
            (str(_TRASH), key, message, json.dumps([message])),
        )
        db.execute(
            """INSERT INTO delivery_trash
                (publication_id, revision, destination, delivery_key)
            VALUES (?, 1, ?, ?)""",
            (publication, str(_TRASH), key),
        )
        register_rejected_target(db, _TRASH, (message,), ((publication, 1),))


class _TrashReader(_Reader):
    """Returns every asked message: 42 has 👎, 43 has unreadable reactions."""

    async def get_messages(self, channel, ids):
        messages = []
        for mid in ids:
            if mid == 42:
                messages.append(_reacted(mid, "👎"))
            elif mid == 43:
                hidden = MessageReactions(results=[], min=True)
                messages.append(
                    Message(
                        id=mid,
                        peer_id=PeerChannel(100),
                        date=_NOW,
                        message="",
                        reactions=hidden,
                    )
                )
            else:
                messages.append(
                    Message(id=mid, peer_id=PeerChannel(100), date=_NOW, message="")
                )
        return messages


def _serve_trash(db, reader, presses, *, delete=True):
    bot = _Bot(
        [
            ButtonPress(n, f"q{n}", 42, data, _TRASH, 44)
            for n, data in enumerate(presses, 1)
        ]
    )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            serve_read_button(
                cast(TelegramClient, reader),
                db,
                bot,
                42,
                delete=delete,
                clock=lambda: _CLOCK,
                sleep=reader.sleep,
            )
        )


def _native(db, verdicts):
    return {
        db.execute("SELECT native_id FROM publications WHERE id = ?", (p,)).fetchone()[
            0
        ]
        for p, _ in verdicts
    }


def test_unmarked_trash_posts_agree_with_their_rejection_on_delete(db):
    from gleanerd.reactions import rejection_reactions, trash_agreements

    _trash_export(db)

    _serve_trash(db, _TrashReader(), ["read", f"confirm:{_CLOCK}"])

    assert _native(db, trash_agreements(db)) == {"50"}
    assert _native(db, rejection_reactions(db)) == {"51"}


def _label_trash_post(db, *, answer, origin):
    item = next(
        item
        for item in pending_publications(db, limit=100)
        if item.publication.native_id == "50"
    )
    save_processing_result(
        db,
        item,
        Story("labeled", "Preview", "", 0, 1),
        contribution="original",
        record_update=True,
    )
    db.execute("INSERT INTO label_batches (batch, destination) VALUES ('b', -100123)")
    question = db.execute(
        """INSERT INTO label_questions
        (batch, kind, story_id, number, shown_answer, shown_reason, options)
        VALUES ('b', 'assistant', 'labeled', 1, ?, 'reason', '[]')""",
        (answer,),
    ).lastrowid
    db.execute(
        """INSERT INTO labels (story_id, number, answer, origin, question_id, labeled_at)
        VALUES ('labeled', 1, ?, ?, ?, ?)""",
        (answer, origin, question, _NOW.isoformat()),
    )


@pytest.mark.parametrize(
    "answer,origin", [("news.topic", "owner"), ("ignore", "assistant_confirmed")]
)
def test_deleting_already_labeled_trash_does_not_record_an_agreement(
    db, answer, origin
):
    from gleanerd.reactions import rejection_reactions, trash_agreements

    _trash_export(db)
    _label_trash_post(db, answer=answer, origin=origin)
    reader = _TrashReader()

    _serve_trash(db, reader, ["read_all", f"confirm_all:{_CLOCK}"])

    assert reader.deleted == [(_TRASH, (41, 42, 43)), (_TRASH, (44,))]
    assert trash_agreements(db) == set()
    assert db.execute("SELECT count(*) FROM trash_agreements").fetchone()[0] == 0
    assert tuple(db.execute("SELECT answer, origin FROM labels").fetchone()) == (
        answer,
        origin,
    )
    assert _native(db, rejection_reactions(db)) == {"51"}


def test_later_questionnaire_label_takes_precedence_over_a_trash_agreement(db):
    from gleanerd.reactions import trash_agreements

    _trash_export(db)
    _serve_trash(db, _TrashReader(), ["read", f"confirm:{_CLOCK}"])
    assert _native(db, trash_agreements(db)) == {"50"}

    _label_trash_post(db, answer="news.topic", origin="owner")

    assert trash_agreements(db) == set()
    assert db.execute("SELECT answer FROM labels").fetchone()[0] == "news.topic"


def test_unanswered_question_does_not_prevent_a_trash_agreement(db):
    from gleanerd.reactions import trash_agreements

    _trash_export(db)
    _label_trash_post(db, answer="news.topic", origin="owner")
    db.execute("DELETE FROM labels")  # The question is still open, without an answer.

    _serve_trash(db, _TrashReader(), ["read", f"confirm:{_CLOCK}"])

    assert _native(db, trash_agreements(db)) == {"50"}


def test_a_labeled_publication_stays_labeled_after_an_edit(db):
    from gleanerd.reactions import (
        record_trash_agreements,
        register_rejected_target,
        trash_agreements,
    )

    _trash_export(db)
    _label_trash_post(db, answer="news.topic", origin="owner")
    save_publication(db, Publication("news", "50", "Edited post", _NOW))
    publication, revision = db.execute(
        "SELECT id, revision FROM publications WHERE native_id = '50'"
    ).fetchone()
    assert revision == 2
    register_rejected_target(db, _TRASH, (45,), ((publication, revision),))

    record_trash_agreements(db, _TRASH, (45,), {45: None}, _NOW.isoformat())

    assert trash_agreements(db) == set()
    assert db.execute("SELECT count(*) FROM trash_agreements").fetchone()[0] == 0


def test_marking_trash_read_without_delete_agrees_to_nothing(db):
    from gleanerd.reactions import trash_agreements

    _trash_export(db)

    _serve_trash(db, _TrashReader(), ["read"], delete=False)

    assert trash_agreements(db) == set()


def test_a_trash_export_that_was_not_deleted_agrees_to_nothing(db):
    from gleanerd.reactions import trash_agreements

    _trash_export(db)

    _serve_trash(db, _TrashReader(flood_deletes=1), ["read", f"confirm:{_CLOCK}"])

    assert trash_agreements(db) == set()
