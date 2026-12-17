"""Publishing a labeling questionnaire to the labeling channel (L117)."""

import asyncio
import json
from contextlib import closing
from datetime import UTC, datetime

import pytest

from gleanerd.config import Config, ConfigError
from gleanerd.export.labeling import (
    QuestionnaireItem,
    publish_questionnaire,
    read_questionnaire,
)
from gleanerd.publications import Publication
from gleanerd.storage import (
    Source,
    Story,
    StorySelection,
    open_database,
    pending_publications,
    save_processing_result,
    save_publication,
    save_source,
    save_story_selection,
)

_NOW = datetime(2026, 12, 17, 12, tzinfo=UTC)
_CHANNEL = -1000000000777
_TOPICS: dict[str, object] = {
    "news.games": {"title": "Games", "description": "video games"},
    "news.science": {"title": "Science", "description": "research"},
}
_CONFIG = Config(
    sources={"news": {"processing": "local", "folder": "news"}},
    topics=_TOPICS,
    topic_folders=dict.fromkeys(_TOPICS, "news"),
)


class _Sender:
    def __init__(self):
        self.sent = []

    def send(self, destination, html, /, *, reply_markup=None):
        self.sent.append((destination, None, html))
        return len(self.sent)

    def reply(self, destination, reply_to, html, /):
        self.sent.append((destination, reply_to, html))
        return len(self.sent)


@pytest.fixture
def db(tmp_path):
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed"))
        for name, topic in (("a", "news.games"), ("b", "news.science")):
            save_publication(
                db,
                Publication(
                    "news", name, f"Story {name}.", _NOW, f"https://n.org/{name}"
                ),
            )
            item = next(
                p
                for p in pending_publications(db, limit=10)
                if p.publication.native_id == name
            )
            save_processing_result(
                db,
                item,
                Story(name, f"Story {name}.", topic, 1.0, 1),
                contribution="original",
                record_update=True,
            )
            save_story_selection(
                db,
                StorySelection(
                    name, topic, (), 1.0, f"Closest topic '{topic}' by 0.2."
                ),
                number=1,
                profile_key="k",
            )
        yield db


def _rows(db):
    return [
        dict(row)
        for row in db.execute(
            """SELECT kind, story_id, shown_answer, alternative, options,
            message_id, news_message_ids FROM label_questions ORDER BY id"""
        )
    ]


def test_questions_come_first_and_reply_to_their_news_post(db):
    sender = _Sender()
    items = [
        QuestionnaireItem("assistant", "b", 1, "news.games", "About a game."),
        QuestionnaireItem("question", "a", 1, "news.science", "About research."),
    ]

    batch = publish_questionnaire(db, _CONFIG, sender, _CHANNEL, items, now=_NOW)

    assert batch == _NOW.isoformat()
    news, question, decision = sender.sent
    assert news[1] is None and "Story a" in news[2]
    assert question[1] == 1
    assert "Now: <b>Games</b> (embedding)" in question[2]
    assert "Alternative: <b>Science</b> — About research." in question[2]
    assert "1 Games · 2 Science · 3 ignore" in question[2]
    assert decision[1] is None and "→ <b>Games</b> — About a game." in decision[2]
    assert _rows(db) == [
        {
            "kind": "question",
            "story_id": "a",
            "shown_answer": "news.games",
            "alternative": "news.science",
            "options": json.dumps(["news.games", "news.science", "ignore"]),
            "message_id": 2,
            "news_message_ids": "[1]",
        },
        {
            "kind": "assistant",
            "story_id": "b",
            "shown_answer": "news.games",
            "alternative": None,
            "options": json.dumps(["news.games", "news.science", "ignore"]),
            "message_id": 3,
            "news_message_ids": None,
        },
    ]


def test_an_answer_outside_the_folder_sends_nothing(db):
    sender = _Sender()
    items = [
        QuestionnaireItem("question", "a", 1, "news.science", "Research."),
        QuestionnaireItem("assistant", "b", 1, "politics.front", "Wrong folder."),
    ]

    with pytest.raises(ConfigError, match="not an answer"):
        publish_questionnaire(db, _CONFIG, sender, _CHANNEL, items, now=_NOW)

    assert sender.sent == []
    assert _rows(db) == []


def test_a_questionnaire_file_with_too_many_questions_is_rejected(tmp_path):
    path = tmp_path / "q.json"
    path.write_text(
        json.dumps(
            [
                {
                    "kind": "question",
                    "story_id": str(n),
                    "number": 1,
                    "answer": "news.games",
                    "reason": "r",
                }
                for n in range(11)
            ]
        )
    )

    with pytest.raises(ConfigError, match="at most 10 questions"):
        read_questionnaire(path)


def test_a_new_questionnaire_waits_until_the_open_one_is_submitted(
    db, tmp_path, monkeypatch
):
    from gleanerd.app import export_questionnaire
    from gleanerd.export.bot import submit_keyboard
    from gleanerd.export.labeling import send_summary

    batch = publish_questionnaire(
        db,
        _CONFIG,
        _Sender(),
        _CHANNEL,
        [QuestionnaireItem("assistant", "b", 1, "news.games", "r")],
        now=_NOW,
    )
    send_summary(db, _Sender(), _CHANNEL, batch, keyboard=submit_keyboard())
    monkeypatch.setattr("gleanerd.app.labeling_channel", lambda data_dir: _CHANNEL)
    path = tmp_path / "q.json"
    path.write_text(
        json.dumps(
            [
                {
                    "kind": "assistant",
                    "story_id": "a",
                    "number": 1,
                    "answer": "news.science",
                    "reason": "r",
                }
            ]
        )
    )
    sender = _Sender()

    with pytest.raises(ConfigError, match="still open"):
        export_questionnaire(
            _CONFIG, path, data_dir=tmp_path, sender=sender, bot=_Sender()
        )

    assert sender.sent == []


def test_a_reply_number_overrides_the_reaction():
    from gleanerd.export.labeling import resolve_answer

    options = ["news.games", "news.science", "ignore"]

    result = resolve_answer("question", "news.games", "news.science", options, "👍", 3)

    assert (result.outcome, result.answer, result.origin) == (
        "replied",
        "ignore",
        "owner",
    )


@pytest.mark.parametrize(
    ("kind", "reaction", "expected"),
    [
        ("question", "👍", ("shown", "news.games", "owner")),
        ("question", "👎", ("alternative", "news.science", "owner")),
        ("question", "🤔", ("skipped", None, None)),
        ("question", None, ("returned", None, None)),
        ("assistant", None, ("shown", "news.games", "assistant_confirmed")),
        ("assistant", "👎", ("returned", None, None)),
    ],
)
def test_reactions_resolve_to_outcomes(kind, reaction, expected):
    from gleanerd.export.labeling import resolve_answer

    alternative = "news.science" if kind == "question" else None
    options = ["news.games", "news.science", "ignore"]

    result = resolve_answer(kind, "news.games", alternative, options, reaction, None)

    assert (result.outcome, result.answer, result.origin) == expected


def _message(message_id, *, reaction=None, reply_to=None, text=""):
    from telethon.tl.types import (
        Message,
        MessageReactions,
        MessageReplyHeader,
        PeerChannel,
        ReactionCount,
        ReactionEmoji,
    )

    reactions = (
        MessageReactions(
            results=[
                ReactionCount(reaction=ReactionEmoji(reaction), count=1, chosen_order=1)
            ]
        )
        if reaction
        else None
    )
    return Message(
        id=message_id,
        peer_id=PeerChannel(777),
        date=_NOW,
        message=text,
        reactions=reactions,
        reply_to=MessageReplyHeader(reply_to_msg_id=reply_to) if reply_to else None,
    )


class _Channel:
    """A fake reader client holding the labeling channel's messages."""

    def __init__(self, messages, *, flood_deletes=0):
        self.messages = messages
        self.deleted = []
        self.read = []
        self.flood_deletes = flood_deletes

    async def get_input_entity(self, peer):
        return peer

    async def __call__(self, request):
        self.read.append(request)

    async def get_messages(self, channel, *, min_id, limit):
        return [m for m in self.messages if m.id > min_id]

    async def delete_messages(self, channel, ids):
        from telethon.errors import FloodWaitError

        if self.flood_deletes:
            self.flood_deletes -= 1
            raise FloodWaitError(request=None, capture=120)
        self.deleted.append(tuple(ids))


def _published(db):
    """News 1, question 2 replying to it, assistant decision 3, summary 4."""
    from gleanerd.export.bot import submit_keyboard
    from gleanerd.export.labeling import send_summary

    items = [
        QuestionnaireItem("question", "a", 1, "news.science", "Research."),
        QuestionnaireItem("assistant", "b", 1, "news.games", "A game."),
    ]
    sender = _Sender()
    batch = publish_questionnaire(db, _CONFIG, sender, _CHANNEL, items, now=_NOW)
    assert send_summary(db, sender, _CHANNEL, batch, keyboard=submit_keyboard()) == 4
    return batch


def _submit(db, channel):
    from typing import cast

    from telethon import TelegramClient

    from gleanerd.sources.telegram_read import submit_questionnaire

    return asyncio.run(
        submit_questionnaire(
            cast(TelegramClient, channel), db, _CHANNEL, _published(db), 4
        )
    )


def _labels(db):
    return sorted(
        tuple(row) for row in db.execute("SELECT story_id, answer, origin FROM labels")
    )


def test_submit_saves_answers_then_deletes_without_marking_read(db):
    channel = _Channel(
        [
            _message(1),
            _message(2, reaction="👎", reply_to=1),
            _message(3),
            _message(4),
        ]
    )

    note = _submit(db, channel)

    assert note == "Labels saved: 2. Questionnaire deleted."
    assert _labels(db) == [
        ("a", "news.science", "owner"),
        ("b", "news.games", "assistant_confirmed"),
    ]
    assert channel.deleted == [(1, 2, 3), (4,)]
    assert channel.read == []


def test_a_reply_to_the_news_post_names_the_answer(db):
    channel = _Channel(
        [
            _message(1),
            _message(2, reaction="👍", reply_to=1),
            _message(3),
            _message(4),
            _message(5, reply_to=1, text="3"),
        ]
    )

    _submit(db, channel)

    assert _labels(db)[0] == ("a", "ignore", "owner")
    assert channel.deleted == [(1, 2, 3, 5), (4,)]


def test_an_invalid_reply_keeps_the_questionnaire(db):
    channel = _Channel(
        [_message(1), _message(2, reply_to=1), _message(3), _message(4)]
        + [_message(5, reply_to=3, text="nine")]
    )

    note = _submit(db, channel)

    assert note.startswith("Not submitted: Reply 'nine' is not a number from 1 to 3.")
    assert _labels(db) == []
    assert channel.deleted == []


def test_a_second_press_after_a_flood_wait_only_deletes(db):
    from typing import cast

    from telethon import TelegramClient

    from gleanerd.sources.telegram_read import submit_questionnaire

    channel = _Channel(
        [_message(1), _message(2, reaction="👎", reply_to=1), _message(3)]
        + [_message(4)],
        flood_deletes=1,
    )
    assert _submit(db, channel) == "Not finished: press again later."
    channel.messages[1] = _message(2, reaction="👍", reply_to=1)

    note = asyncio.run(
        submit_questionnaire(
            cast(TelegramClient, channel), db, _CHANNEL, _NOW.isoformat(), 4
        )
    )

    assert note == "Questionnaire deleted."
    assert _labels(db)[0] == ("a", "news.science", "owner")
    assert channel.deleted == [(1, 2, 3), (4,)]


class _Bot:
    def __init__(self, presses):
        self.presses = presses
        self.answers = []
        self.keyboards = []

    def button_presses(self, offset):
        if not self.presses:
            raise asyncio.CancelledError
        return [self.presses.pop(0)]

    def answer(self, callback_id, text):
        self.answers.append(text)

    def set_keyboard(self, chat_id, message_id, keyboard):
        self.keyboards.append(keyboard)


def test_the_submit_button_asks_for_confirmation_first(db):
    from typing import cast

    from telethon import TelegramClient

    from gleanerd.export.bot import BotSender, ButtonPress
    from gleanerd.sources.telegram_read import serve_read_button

    _published(db)
    channel = _Channel(
        [_message(1), _message(2, reaction="👍", reply_to=1), _message(3)]
        + [_message(4)]
    )
    bot = _Bot(
        [
            ButtonPress(1, "q1", 42, "label", _CHANNEL, 4),
            ButtonPress(2, "q2", 42, "label_confirm:1000", _CHANNEL, 4),
        ]
    )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            serve_read_button(
                cast(TelegramClient, channel),
                db,
                cast(BotSender, bot),
                42,
                clock=lambda: 1010,
            )
        )

    assert bot.answers == [
        "Confirm to submit.",
        "Labels saved: 2. Questionnaire deleted.",
    ]
    assert channel.deleted == [(1, 2, 3), (4,)]


def test_an_assistant_decision_whose_message_was_not_read_is_returned(db):
    channel = _Channel([_message(1), _message(2, reaction="👍", reply_to=1)])

    _submit(db, channel)

    assert _labels(db) == [("a", "news.games", "owner")]
    outcome = db.execute(
        "SELECT outcome FROM label_questions WHERE story_id = 'b'"
    ).fetchone()[0]
    assert outcome == "returned"


def test_a_reaction_on_the_news_post_answers_its_question(db):
    channel = _Channel(
        [_message(1, reaction="👎"), _message(2, reply_to=1), _message(3)]
        + [_message(4)]
    )

    _submit(db, channel)

    assert _labels(db)[0] == ("a", "news.science", "owner")


class _FailingSender(_Sender):
    def reply(self, destination, reply_to, html, /):
        raise ConnectionError("interrupted")


def test_an_interrupted_questionnaire_gets_its_submit_on_the_next_export(
    db, tmp_path, monkeypatch
):
    from gleanerd.app import export_questionnaire

    with pytest.raises(ConnectionError):
        publish_questionnaire(
            db,
            _CONFIG,
            _FailingSender(),
            _CHANNEL,
            [QuestionnaireItem("question", "a", 1, "news.science", "r")],
            now=_NOW,
        )
    monkeypatch.setattr("gleanerd.app.labeling_channel", lambda data_dir: _CHANNEL)
    path = tmp_path / "q.json"
    path.write_text(
        json.dumps(
            [
                {
                    "kind": "assistant",
                    "story_id": "b",
                    "number": 1,
                    "answer": "news.games",
                    "reason": "r",
                }
            ]
        )
    )
    bot = _Sender()

    with pytest.raises(ConfigError, match="was interrupted"):
        export_questionnaire(
            _CONFIG, path, data_dir=tmp_path, sender=_Sender(), bot=bot
        )

    (summary,) = bot.sent
    assert "1 questions" in summary[2]
    assert db.execute("SELECT summary_message_id FROM label_batches").fetchone()[0] == 1
