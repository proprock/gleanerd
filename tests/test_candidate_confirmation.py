from contextlib import closing
from datetime import UTC, datetime

import pytest

from gleanerd.config import ComparisonSettings, Config
from gleanerd.model import ModelClient, ModelDecision, ModelSettings, ModelTimeout
from gleanerd.processing.pipeline import process_batch
from gleanerd.publications import Publication
from gleanerd.storage import (
    Source,
    Story,
    open_database,
    pending_publications,
    save_processing_result,
    save_publication,
    save_source,
    story_for_publication,
)

_NOW = datetime(2026, 12, 12, tzinfo=UTC)


def _process(tmp_path, *, selected, confirmation):
    class Model(ModelClient):
        def __init__(self):
            super().__init__(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
            self.calls = []

        def compare(self, incoming, candidates, **kwargs):
            self.calls.append(list(candidates))
            if len(candidates) > 1:
                key = list(candidates)[selected]
                return ModelDecision("repeat", key, (incoming.id, candidates[key].id))
            if confirmation == "timeout":
                raise ModelTimeout("synthetic timeout")
            key = next(iter(candidates))
            linked = confirmation in {"repeat", "update", "correction"}
            return ModelDecision(
                confirmation,
                key if linked else None,
                (incoming.id, candidates[key].id) if linked else (incoming.id,),
            )

    model = Model()
    config = Config(
        sources={"news": {}}, comparison=ComparisonSettings(candidate_limit=2)
    )
    with closing(open_database(tmp_path / "test.db")) as db:
        save_source(db, Source("news", "rss", "https://example.org"))
        for key, suffix in (("a", "alpha"), ("b", "beta")):
            text = f"Acme AX-221 laboratory report {suffix}"
            save_publication(db, Publication("news", key, text, _NOW))
            (pending,) = pending_publications(db, limit=1)
            assert save_processing_result(
                db, pending, Story(key, text, "", 0, 1), contribution="original"
            )
        save_publication(
            db, Publication("news", "next", "Acme AX-221 laboratory report gamma", _NOW)
        )
        (incoming,) = pending_publications(db, limit=1)
        result = process_batch(db, config, model, now=_NOW, limit=1)
        story = story_for_publication(db, incoming.id)
        contribution = db.execute(
            "select contribution from story_sources where publication_id=?",
            (incoming.id,),
        ).fetchone()
        return result, story, contribution[0] if contribution else None, model.calls


def test_lower_rank_repeat_without_confirmation_stays_separate(tmp_path):
    result, story, contribution, calls = _process(
        tmp_path, selected=1, confirmation="unrelated"
    )
    assert result.processed == 1
    assert story.id not in {"a", "b"}
    assert contribution == "uncertain"
    assert calls == [["a", "b"], ["b"]]


@pytest.mark.parametrize("confirmation", ["repeat", "uncertain"])
def test_confirmation_preserves_only_supported_lower_rank_repeat(
    tmp_path, confirmation
):
    _, story, _, calls = _process(tmp_path, selected=1, confirmation=confirmation)
    assert (story.id == "b") == (confirmation == "repeat")
    assert calls == [["a", "b"], ["b"]]


def test_top_rank_repeat_does_not_add_confirmation_call(tmp_path):
    _, story, _, calls = _process(tmp_path, selected=0, confirmation="unrelated")
    assert story.id == "a"
    assert calls == [["a", "b"]]


@pytest.mark.parametrize("confirmation", ["update", "correction"])
def test_confirmation_preserves_new_development(tmp_path, confirmation):
    _, story, contribution, _ = _process(
        tmp_path, selected=1, confirmation=confirmation
    )
    assert story.id == "b"
    assert story.update_number == 2
    assert contribution == confirmation


def test_confirmation_timeout_defers_instead_of_attaching(tmp_path):
    result, story, _, calls = _process(tmp_path, selected=1, confirmation="timeout")
    assert result.deferred == 1
    assert story is None
    assert calls == [["a", "b"], ["b"]]
