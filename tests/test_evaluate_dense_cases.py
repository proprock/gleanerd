import runpy
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from gleanerd.config import ComparisonSettings
from gleanerd.processing.candidates import find_candidates
from gleanerd.publications import Publication
from gleanerd.storage import (
    Source,
    Story,
    open_database,
    pending_publications,
    save_processing_result,
    save_publication,
    save_source,
)

dense_cases = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "scripts" / "dense_cases.py")
)["dense_cases"]


def test_dense_replays_do_not_share_events():
    tuning, observed = (dense_cases(split) for split in ("tuning", "held-out"))
    for field in ("event", "text", "link"):
        assert {item[field] for part in tuning for item in part}.isdisjoint(
            item[field] for part in observed for item in part
        )


@pytest.mark.parametrize("split", ["tuning", "held-out"])
def test_dense_replay_preserves_arrival_order_and_late_evidence(split):
    history, cases = dense_cases(split)
    assert len(cases) == 100
    assert len({row["id"] for row in history + cases}) == len(history) + 100
    assert {row["event"] for row in history}.isdisjoint(row["event"] for row in cases)
    assert [row["phase"] for row in cases] == sorted(row["phase"] for row in cases)
    assert {row["source"] for row in cases} == {
        "synthetic",
        "highlight",
        "ignore",
        "mixed",
    }
    originals = {}
    for i, row in enumerate(cases):
        if row["role"] == "original":
            assert row["event"] not in originals
            originals[row["event"]] = row
        else:
            assert row["event"] in originals
        if row["role"] == "correction":
            assert row["phase"] > originals[row["event"]]["phase"]
        if upstream := row.get("forward_reference"):
            assert any(
                r["link"] == upstream and r["text"] == row["text"]
                for r in cases[i + 1 :]
            )
    assert any(row.get("forward_reference") for row in cases)
    assert {
        row["language"]
        for row in cases
        if row["role"] == "correction" and len(row["text"]) > 1200
    } == {"ru", "en"}


@pytest.mark.parametrize("split", ["tuning", "held-out"])
def test_matching_notice_outranks_two_higher_scoring_vendor_footers(tmp_path, split):
    history, cases = dense_cases(split)
    now = datetime(2026, 1, 15, tzinfo=UTC)
    with closing(open_database(tmp_path / "replay.sqlite3")) as db:
        save_source(db, Source("synthetic", "rss", "https://news.example.org/feed.xml"))
        for index, row in enumerate(history + cases[:2]):
            publication = Publication(
                "synthetic",
                row["id"],
                row["text"],
                now - timedelta(hours=12 * max(0, len(history) - index)),
                original_url=row["link"],
            )
            if row["role"] == "repeat":
                matches = find_candidates(
                    db, publication, now=now, settings=ComparisonSettings()
                )
                assert len(matches) == 5
                assert matches[0].story.id == row["event"]
                assert (
                    sum(c.evidence.score > matches[0].evidence.score for c in matches)
                    >= 2
                )
                break
            save_publication(db, publication)
            (item,) = pending_publications(db, limit=1)
            assert save_processing_result(
                db,
                item,
                Story(row["event"], row["text"], "", 0, 1),
                contribution="original",
            )
        else:
            pytest.fail("The first two cases must exercise the buried retelling")
