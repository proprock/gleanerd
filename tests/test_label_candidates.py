"""The labeling candidate script reports only disagreements of two methods (L117)."""

import runpy
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from gleanerd.config import Config, TopicChoice
from gleanerd.decisions import IGNORE_REASON
from gleanerd.model import ModelClient, ModelSettings
from gleanerd.publications import Publication
from gleanerd.storage import (
    CriterionEvaluation,
    Source,
    Story,
    StorySelection,
    open_database,
    pending_publications,
    save_criterion_evaluation,
    save_processing_result,
    save_publication,
    save_source,
    save_story_selection,
)

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts/label-candidates.py"
_NOW = datetime(2026, 12, 17, 12, tzinfo=UTC)
_TOPICS: dict[str, object] = {
    "news.games": {"title": "Games", "description": "video games"},
    "news.science": {"title": "Science", "description": "research"},
    "news.misc": {"title": "Misc", "uncertain": True},
}
_CONFIG = Config(
    sources={"news": {"processing": "local", "folder": "news"}},
    topics=_TOPICS,
    topic_folders=dict.fromkeys(_TOPICS, "news"),
    topic_choice=TopicChoice(),
)
_VECTORS = {"Games: video games": [1.0, 0.0], "Science: research": [0.0, 1.0]}


class _Model(ModelClient):
    def __init__(self, choice):
        super().__init__(
            ModelSettings("http://127.0.0.1:8080/v1", "chat", embedding="embed")
        )
        self.choice = choice

    def embed(self, texts):
        texts = [text.removeprefix("task: classification | query: ") for text in texts]
        return [_VECTORS.get(text, [0.9, 0.1]) for text in texts]

    def choose_topic(self, source, topics):
        return self.choice, "Fixture reason."


@pytest.fixture
def db(tmp_path):
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed"))
        yield db


def _story(db, name, topic, reason, *, matched=()):
    save_publication(
        db, Publication("news", name, f"Text {name}", _NOW, f"https://n.org/{name}")
    )
    item = next(
        p for p in pending_publications(db, limit=10) if p.publication.native_id == name
    )
    if matched:
        save_criterion_evaluation(
            db, item, "fixture", CriterionEvaluation("ignore", matched)
        )
    save_processing_result(
        db,
        item,
        Story(name, f"Text {name}", "", 0, 1),
        contribution="original",
        record_update=True,
    )
    save_story_selection(
        db, StorySelection(name, topic, (), 1.0, reason), number=1, profile_key="k"
    )


def _candidates(db, choice, config=_CONFIG):
    script = runpy.run_path(str(_SCRIPT))
    return script["label_candidates"](db, config, _Model(choice), scan=10)


_CRITERIA_CONFIG = replace(
    _CONFIG,
    criteria={"commercial": "Ads", "routine": "Routine news", "priority": "Important"},
    source_criteria={
        "news": {"commercial": "ignore", "routine": "ignore", "priority": "highlight"}
    },
    criteria_mode="apply",
)


def test_an_embedding_decision_the_chat_model_disputes_is_listed(db):
    _story(db, "a", "news.games", "Closest topic 'news.games' by 0.20.")

    (candidate,) = _candidates(db, "news.science")

    assert candidate["path"] == "embedding"
    assert candidate["current"]["answer"] == "news.games"
    assert candidate["alternative"] == {
        "answer": "news.science",
        "reason": "Fixture reason.",
    }
    assert candidate["options"] == ["news.games", "news.misc", "news.science", "ignore"]


def test_an_agreeing_second_decision_is_left_out(db):
    _story(db, "a", "news.games", "Closest topic 'news.games' by 0.20.")

    assert _candidates(db, "news.games") == []


def test_an_ignore_disagreement_includes_the_recorded_criterion(db):
    _story(db, "a", None, IGNORE_REASON, matched=("commercial",))

    (candidate,) = _candidates(db, "news.games", _CRITERIA_CONFIG)

    assert candidate["current"] == {
        "answer": "ignore",
        "reason": IGNORE_REASON,
        "criteria": ["commercial"],
    }
    assert candidate["alternative"]["answer"] == "news.games"
    assert candidate["options"] == [
        "news.games",
        "news.misc",
        "news.science",
        "ignore",
        "ignore:commercial",
        "ignore:routine",
    ]


def test_an_ignore_alternative_does_not_invent_a_criterion(db):
    config = replace(
        _CRITERIA_CONFIG,
        topics={k: v for k, v in _TOPICS.items() if k != "news.misc"},
    )
    _story(db, "a", "news.games", "Closest topic 'news.games' by 0.20.")

    (candidate,) = _candidates(db, None, config)

    assert candidate["alternative"] == {
        "answer": "ignore",
        "reason": "Fixture reason.",
        "criteria": [],
    }
    assert candidate["options"][-2:] == ["ignore:commercial", "ignore:routine"]


def test_a_chat_decision_is_checked_against_the_closest_embedding_topic(db):
    _story(db, "a", "news.science", "The model's reason.")

    (candidate,) = _candidates(db, None)

    assert candidate["path"] == "chat"
    assert candidate["alternative"]["answer"] == "news.games"


def test_a_routed_decision_is_not_a_candidate(db):
    _story(db, "a", "news.games", "Fixed route.")

    assert _candidates(db, "news.science") == []


def test_a_labeled_version_is_not_asked_again(db):
    _story(db, "a", "news.games", "Closest topic 'news.games' by 0.20.")
    db.execute("INSERT INTO label_batches (batch, destination) VALUES ('b', -1)")
    db.execute(
        """INSERT INTO label_questions (batch, kind, story_id, number, shown_answer,
        shown_reason, options) VALUES ('b', 'assistant', 'a', 1, 'news.games', 'r', '[]')"""
    )
    db.execute(
        """INSERT INTO labels VALUES ('a', 1, 'news.games', 'assistant_confirmed',
        1, '2026-12-17T12:00:00+00:00')"""
    )

    assert _candidates(db, "news.science") == []
