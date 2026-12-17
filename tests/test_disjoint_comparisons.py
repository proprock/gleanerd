from contextlib import closing
from datetime import UTC, datetime

import pytest

from gleanerd.config import ComparisonSettings, Config
from gleanerd.model import ModelClient, ModelDecision, ModelSettings
from gleanerd.processing.pipeline import process_batch
from gleanerd.publications import Publication
from gleanerd.storage import (
    Source,
    eligible_story_updates,
    open_database,
    save_publication,
    save_source,
)

_NOW = datetime(2026, 12, 12, tzinfo=UTC)
_FIRST = "Juniper opened a robotics laboratory in district 12."
_SECOND = "Juniper opened a robotics laboratory in district 13."


def _replay(tmp_path, history, incoming, *, enabled=True, direct=False):
    calls = []

    class Model(ModelClient):
        def compare(self, incoming, candidates, **kwargs):
            calls.append({source.text for source in candidates.values()})
            return ModelDecision("unrelated", None, (incoming.id,))

    settings = (
        ComparisonSettings(candidate_limit=2, skip_disjoint_comparisons=True)
        if enabled
        else ComparisonSettings(candidate_limit=2)
    )
    config = Config(sources={"news": {}}, comparison=settings)
    model = Model(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org"))
        for i, text in enumerate([*history, incoming], 1):
            if direct and i == len(history) + 1:
                text += " https://news.example.org/1"
            article = Publication(
                "news", str(i), text, _NOW, original_url=f"https://news.example.org/{i}"
            )
            assert save_publication(db, article)
            calls.clear()
            assert process_batch(db, config, model, now=_NOW, limit=1).processed == 1
        updates = eligible_story_updates(db)
        assert (
            len(updates) == len({row.story_id for row in updates}) == len(history) + 1
        )
    return calls


@pytest.mark.parametrize(
    ("original", "incoming"),
    [
        (_FIRST, _SECOND),
        (
            "Software update for Argo Vale 5 opens new features.",
            "Software update for Argo Vale 9 opens new features.",
        ),
    ],
)
def test_disjoint_announcements_bypass_comparison(tmp_path, original, incoming):
    assert _replay(tmp_path, [original], incoming) == []


def test_default_still_compares_disjoint_announcements(tmp_path):
    assert _replay(tmp_path, [_FIRST], _SECOND, enabled=False) == [{_FIRST}]


@pytest.mark.parametrize(
    ("original", "incoming"),
    [
        (_FIRST, "Juniper opened its robotics laboratory in district 12."),
        ("AX-221 " + _FIRST, "AX-221 " + _SECOND),
        (_FIRST, "Correction. " + _SECOND),
        (
            _FIRST,
            "Juniper opened a robotics laboratory in district 13 and district 14.",
        ),
    ],
    ids=["same-district", "shared-id", "correction", "multiple-districts"],
)
def test_possible_relationships_still_reach_model(tmp_path, original, incoming):
    assert _replay(tmp_path, [original], incoming) == [{original}]


def test_direct_original_link_preserves_comparison(tmp_path):
    assert _replay(tmp_path, [_FIRST], _SECOND, direct=True) == [{_FIRST}]


def test_mixed_shortlist_keeps_viable_candidate(tmp_path):
    calls = _replay(
        tmp_path,
        [_FIRST, _SECOND],
        "Juniper opened its robotics laboratory in district 12.",
    )
    assert len(calls) == 1 and _FIRST in calls[0]


def test_reused_footer_does_not_force_inference_on_disjoint_reports(tmp_path):
    footer = " https://news.example.org/feed"

    def report(district):
        return f"Juniper opened a robotics laboratory in district {district}." + footer

    assert _replay(tmp_path, [report(i) for i in (12, 13, 14)], report(15)) == []


@pytest.mark.parametrize(
    "detail",
    [
        " https://example.org/press-release",
        " 2026-03-03",
        " Earlier reports were inaccurate.",
        " Уточнение по объекту.",
        " Another two stations were opened.",
    ],
)
def test_specific_evidence_or_revision_cue_prevents_skip(tmp_path, detail):
    assert _replay(tmp_path, [_FIRST + detail], _SECOND + detail) == [{_FIRST + detail}]
