"""L55: local advertising decisions on new synthetic publications."""

import json
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from gleanerd.config import Config
from gleanerd.model import ModelClient, ModelSettings
from gleanerd.processing.pipeline import process_batch
from gleanerd.publications import Publication
from gleanerd.storage import (
    Source,
    open_database,
    pending_publications,
    save_publication,
    save_source,
    story_for_publication,
)

_NOW = datetime(2026, 12, 12, 18, tzinfo=UTC)
_AD = "commercial_promotion"
_PRIORITY = "priority_open_weight_models"


class _Client(ModelClient):
    def __init__(self):
        super().__init__(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
        self.calls = []
        self.matches = []

    def _complete(self, stage, instructions, data):
        self.calls.append(stage)
        if stage == "model_criteria":
            return {"matched": self.matches, "uncertain": False}
        if stage == "model_comparison":
            candidate = data["candidates"][0]
            return {
                "decision": "update",
                "story_id": candidate["story_id"],
                "publication_ids": [
                    data["incoming"]["publication_id"],
                    candidate["publication_id"],
                ],
            }
        raise AssertionError(f"Unexpected {stage} request")


@pytest.fixture
def config():
    return Config(
        sources={"news": {"processing": "local"}},
        criteria_mode="apply",
        criteria={_AD: "Direct sales promotion.", _PRIORITY: "Open model weights."},
        erid_criterion=_AD,
        source_criteria={"news": {_AD: "ignore", _PRIORITY: "highlight"}},
    )


@pytest.fixture
def db(tmp_path):
    with closing(open_database(tmp_path / "test.sqlite3")) as connection:
        save_source(connection, Source("news", "rss", "https://example.org/feed"))
        yield connection


def _process(db, config, client, number, text):
    save_publication(db, Publication("news", str(number), text, _NOW))
    (item,) = pending_publications(db, limit=1)
    assert process_batch(db, config, client, now=_NOW, limit=1).processed == 1
    return item.id


@pytest.mark.parametrize(
    "text",
    [
        "Buy the telescope ACME-314 now! ERID: Ab1234Z8901",
        "Buy the telescope ACME-314 now! eRiD:Ab1234Z8901. Offer ends soon.",
    ],
)
def test_marker_rejects_promotion_before_it_can_become_an_update(db, config, text):
    client = _Client()
    original = _process(
        db, config, client, 1, "The telescope ACME-314 counted 25 objects."
    )
    story = story_for_publication(db, original)
    assert story is not None
    client.calls.clear()
    client.matches = [_AD]
    ad = _process(db, config, client, 2, text)
    assert client.calls == []
    assert story_for_publication(db, original) == story
    assert story_for_publication(db, ad) is None
    (decision,) = db.execute(
        "SELECT outcome, criterion_decision, matched FROM decision_log WHERE publication_id=?",
        (ad,),
    )
    assert decision["outcome"] == "rejected"
    assert decision["criterion_decision"] == "ignore"
    assert json.loads(decision["matched"]) == [_AD]


def test_observation_records_marker_without_suppressing(db, config):
    client = _Client()
    ad = _process(
        db,
        replace(config, criteria_mode="observe"),
        client,
        1,
        "Скидка на подписку! erid: Ab1234Z8901",
    )
    assert client.calls == []
    assert story_for_publication(db, ad) is not None
    row = db.execute(
        "SELECT decision, suppressed FROM publication_criteria WHERE publication_id=?",
        (ad,),
    ).fetchone()
    assert tuple(row) == ("ignore", 0)


def test_source_without_ad_rule_keeps_ordinary_criteria(db, config):
    client = _Client()
    source = replace(config, source_criteria={"news": {_PRIORITY: "highlight"}})
    item = _process(db, source, client, 1, "Buy now! erid: Ab1234Z8901")
    assert client.calls == ["model_criteria"]
    assert story_for_publication(db, item) is not None


@pytest.mark.parametrize(
    ("text", "matched"),
    [
        ("Исправление: в отчёте 45 станций, а не 54. Партнёр erid: Ab1234Z8901", []),
        (
            "The project released open weights for its language model. Sponsor erid: Ab1234Z8901",
            [_PRIORITY],
        ),
    ],
)
def test_corrections_and_open_weights_still_receive_semantic_review(
    db, config, text, matched
):
    client = _Client()
    client.matches = matched
    item = _process(db, config, client, 1, text)
    assert client.calls == ["model_criteria"]
    assert story_for_publication(db, item) is not None
    row = db.execute(
        "SELECT decision FROM publication_criteria WHERE publication_id=?", (item,)
    ).fetchone()
    assert row["decision"] == ("highlight" if matched else "normal")


def test_forward_cannot_lend_its_model_verdict_to_a_marked_original(db, config):
    from gleanerd.processing.criteria import evaluate_criteria

    client = _Client()
    text = "Buy now! erid: Ab1234Z8901"
    save_publication(
        db,
        Publication("news", "1", text, _NOW, forward_reference="https://t.me/news/2"),
    )
    save_publication(db, Publication("news", "2", text, _NOW))
    forwarded, original = pending_publications(db, limit=2)
    shared = {}
    first = evaluate_criteria(db, config, client, forwarded, shared=shared)
    second = evaluate_criteria(db, config, client, original, shared=shared)
    assert first and first.decision == "normal"
    assert second and second.decision == "ignore"
    assert client.calls == ["model_criteria"]
