"""Publishing a labeling questionnaire to the labeling channel (L117)."""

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

    def send(self, destination, html, /):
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

    assert publish_questionnaire(db, _CONFIG, sender, _CHANNEL, items, now=_NOW) == 2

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

    publish_questionnaire(
        db,
        _CONFIG,
        _Sender(),
        _CHANNEL,
        [QuestionnaireItem("assistant", "b", 1, "news.games", "r")],
        now=_NOW,
    )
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
        export_questionnaire(_CONFIG, path, data_dir=tmp_path, sender=sender)

    assert sender.sent == []
