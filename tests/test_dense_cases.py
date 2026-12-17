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


def test_long_correction_preview_keeps_the_revised_claim_and_source(tmp_path):
    from gleanerd.config import Config
    from gleanerd.digest import build_digest_entries, prepare_announcement
    from gleanerd.preferences import select_stories
    from gleanerd.storage import StoryUpdate

    _, cases = dense_cases("held-out")
    now = datetime(2026, 12, 12, tzinfo=UTC)
    config = Config(
        topics={"tech": {"terms": ["sensor network", "сеть датчиков"]}},
        direct_excerpt_max_chars=0,
    )
    with closing(open_database(tmp_path / "preview")) as db:
        save_source(db, Source("synthetic", "rss", "https://example.org"))
        expected = {}
        for case in cases:
            if case["role"] != "correction":
                continue
            text = case["text"]
            publication = Publication(
                "synthetic",
                case["id"],
                text,
                now,
                original_url=case["link"],
                language=case["language"],
            )
            save_publication(db, publication)
            (item,) = pending_publications(db, limit=1)
            story = Story(case["id"], text[:1200], "", 0, 2)
            update = StoryUpdate(
                story.id, 2, item.id, story.description, "correction", "synthetic"
            )
            assert save_processing_result(
                db,
                item,
                story,
                contribution="correction",
                record_update=True,
                announcement=prepare_announcement(config, None, update, item),
            )
            expected[case["id"]] = case
        assert select_stories(db, config, client=None, limit=20) == 10
        entries = build_digest_entries(db, config, client=None)
        assert len(entries) == 10
        for entry in entries:
            case = expected[entry.story_id]
            assert entry.description.endswith(
                ". ".join(case["text"].rsplit(". ", 2)[-2:])
            )
            assert len(entry.description) <= 280 and entry.description in case["text"]
            assert entry.source_links[0].url == case["link"]
