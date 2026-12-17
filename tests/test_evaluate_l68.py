"""Opt-in L68 acceptance tests on private, real Telegram publications only."""

import json
import runpy
import sqlite3
import sys
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection

import pytest

from gleanerd.config import load_config
from gleanerd.model import configured_model
from gleanerd.processing.candidates import find_candidates
from gleanerd.processing.pipeline import process_batch
from gleanerd.sources.telegram_folders import apply_folder_sources
from gleanerd.storage import (
    Source,
    open_database,
    recent_story_roots,
    save_source,
    story_for_publication,
)

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts/evaluate-l68.py"


@pytest.fixture(scope="module")
def l68_replay(l68_data):
    return runpy.run_path(str(_SCRIPT))


@pytest.fixture(scope="module")
def l68_history(l68_data, l68_replay):
    load = l68_replay["_load"]
    data = load(l68_data, "labeled-originals")
    context = load(l68_data, "historical-context")
    cases = {
        case["export_position"]: case
        for case in load(l68_data, "labels")["cases"]
        if case["include_in_score"]
    }
    sources = {row["id"]: Source(**row) for row in data["sources"]}
    publications = {row["id"]: row for row in data["publications"]}
    return context, cases, sources, publications


def _restore_processed_publications(db, restore, sources, publications):
    for source_id in sorted({row["source_id"] for row in publications}):
        save_source(db, sources[source_id])
    for row in publications:
        restore(db, row)
    db.execute("UPDATE publications SET processing_state = 'processed'")


def _restore_story(
    db: Connection, story_id: str, versions: list[dict], memberships: list[dict]
) -> None:
    latest = versions[-1]
    db.execute(
        """
        INSERT INTO stories (id, description, topic, relevance, update_number)
        VALUES (?, ?, '', 0, ?)
        """,
        (story_id, latest["excerpt"], latest["number"]),
    )
    db.executemany(
        """
        INSERT INTO story_updates (story_id, number, publication_id, excerpt, contribution, shown_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            (
                story_id,
                row["number"],
                row["publication_id"],
                row["excerpt"],
                row["contribution"],
                row["shown_at"],
            )
            for row in versions
        ),
    )
    db.executemany(
        """
        INSERT INTO story_sources (publication_id, story_id, contribution)
        VALUES (?, ?, ?)
        """,
        ((row["publication_id"], story_id, row["contribution"]) for row in memberships),
    )


def test_l68_rerenders_rated_versions_without_later_links(
    l68_data, l68_replay, l68_history, tmp_path
):
    context, cases, sources, publications = l68_history
    assert len(cases) == 15
    frozen = l68_replay["_frozen"](
        list(cases.values()),
        l68_replay["_load"](l68_data, "review-export"),
        publications,
    )
    assert frozen["unrelated"] == 335
    assert (
        sum(frozen.get(label, 0) for label in ("duplicate", "new_fact", "related")) == 5
    )
    with closing(open_database(tmp_path / "captured-stories.sqlite3")) as db:
        _restore_processed_publications(
            db,
            l68_replay["_restore_publication"],
            sources,
            publications.values(),
        )
        for story_id, versions in context["histories"].items():
            _restore_story(db, story_id, versions, context["memberships"][story_id])
        roots = {
            story.id: root.id
            for story, root in recent_story_roots(
                db,
                since=min(
                    datetime.fromisoformat(row["retrieved_at"])
                    for row in publications.values()
                ),
            )
        }
        assert roots == {
            story_id: versions[0]["publication_id"]
            for story_id, versions in context["histories"].items()
        }
        result = l68_replay["_evaluate_historical"](
            db,
            load_config(l68_data.parent / "config.toml"),
            list(cases.values()),
            publications,
        )
    assert result["unrelated_links_emitted"] <= 235
    assert result["related_links_emitted"] == 5
    assert result["primary_links_emitted"] == 15


def test_l68_replays_unrelated_updates_against_their_real_history(
    l68_data, l68_replay, l68_history, tmp_path
):
    context, cases, sources, publications = l68_history
    config_path = l68_data.parent / "config.toml"
    config = replace(
        apply_folder_sources(load_config(config_path), config_path.parent),
        criteria_mode="off",
    )
    model = configured_model(config)
    if model is None or not model.settings.local:
        pytest.fail("L68 history replay requires the configured loopback model.")
    assert len(context["probes"]) == 7
    restore = l68_replay["_restore_publication"]
    for case_number, link_number in context["probes"]:
        case = cases[case_number]
        link = next(row for row in case["links"] if row["link"] == link_number)
        assert link["label"] == "unrelated"
        story_id = case["story_id"]
        target = publications[link["publication_id"]]
        versions = context["histories"][story_id]
        stop = next(
            index
            for index, row in enumerate(versions)
            if row["publication_id"] == target["id"]
        )
        prefix = versions[:stop]
        assert len(prefix) >= 2
        primary = next(row for row in case["links"] if row["label"] == "primary")
        if prefix[0]["publication_id"] != primary["publication_id"]:
            pytest.fail(
                f"Case {case_number} did not start with the owner's primary link."
            )
        memberships = {row["publication_id"]: row for row in prefix}
        with closing(
            open_database(tmp_path / f"case-{case_number}-link-{link_number}.sqlite3")
        ) as db:
            _restore_processed_publications(
                db,
                restore,
                sources,
                [publications[pid] for pid in memberships],
            )
            save_source(db, sources[target["source_id"]])
            _restore_story(db, story_id, prefix, list(memberships.values()))
            restore(db, target)
            now = datetime.fromisoformat(target["retrieved_at"])
            candidates = find_candidates(
                db,
                l68_replay["_publication"](target),
                now=now,
                settings=config.comparison,
            )
            assert all(
                candidate.supporting_publication.id == primary["publication_id"]
                for candidate in candidates
            ), f"case {case_number}, link {link_number}"
            result = process_batch(
                db,
                config,
                model,
                now=now,
                limit=1,
            )
            attached = story_for_publication(db, target["id"])
            original_version = db.execute(
                "SELECT update_number FROM stories WHERE id = ?", (story_id,)
            ).fetchone()[0]
        location = f"case {case_number}, link {link_number}"
        assert result.processed == 1, location
        if attached is None or attached.id == story_id:
            pytest.fail(
                f"{location}: expected the unrelated original in a separate story."
            )
        assert original_version == prefix[-1]["number"], location


def test_l68_keeps_real_competing_reports_and_release_controls(
    l68_data, l68_replay, monkeypatch, capsys
):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            str(_SCRIPT),
            "--data",
            str(l68_data),
            "--config",
            str(l68_data.parent / "config.toml"),
            "--cases",
            "7",
            "9",
            "14",
            "--max-unrelated",
            "0",
        ],
    )
    try:
        l68_replay["main"]()
    except SystemExit as error:
        if error.code != 1:
            raise
    output = json.loads(capsys.readouterr().out)
    assert not output["regression_failures"]


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "evaluate-l68.py"


@pytest.fixture
def helper():
    return runpy.run_path(str(SCRIPT))


def test_followup_scores_unrelated_duplicates_and_new_facts_separately(helper):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute(
        "create table story_sources(publication_id integer, story_id text, contribution text)"
    )
    db.execute("create table story_updates(publication_id integer, story_id text)")
    db.executemany(
        "insert into story_sources values(?,?,?)",
        [
            (1, "a", "original"),
            (2, "a", "repeat"),
            (3, "b", "original"),
            (4, "c", "original"),
            (5, "d", "original"),
            (6, "d", "repeat"),
            (7, "e", "original"),
            (8, "e", "repeat"),
            (9, "f", "original"),
            (10, "f", "update"),
        ],
    )
    db.execute("insert into story_updates values(10, 'f')")
    labels = [
        {"primary_publication_id": 1, "publication_id": 2, "label": "unrelated"},
        {"primary_publication_id": 3, "publication_id": 4, "label": "unrelated"},
        {"primary_publication_id": 5, "publication_id": 6, "label": "duplicate"},
        {"primary_publication_id": 7, "publication_id": 8, "label": "new_fact"},
        {"primary_publication_id": 9, "publication_id": 10, "label": "new_fact"},
        {"primary_publication_id": 11, "publication_id": 12, "label": "unrelated"},
    ]
    report = helper["_evaluate_followup"](db, labels)
    assert [row["status"] for row in report["pairs"]] == [
        "failed",
        "passed",
        "passed",
        "failed",
        "passed",
        "unassessed",
    ]
    assert report["counts"] == {"passed": 3, "failed": 2, "unassessed": 1}
    assert helper["_followup_failures"](report)


def test_followup_rejects_malformed_or_conflicting_labels(helper, tmp_path):
    path = tmp_path / "review.json"
    pair = {"primary_publication_id": 1, "publication_id": 2, "label": "unrelated"}
    path.write_text(
        json.dumps({"observations": [pair, {**pair, "label": "duplicate"}]})
    )
    with pytest.raises(ValueError, match="duplicate"):
        helper["_load_followup"](path)
    path.write_text(json.dumps({"observations": [{**pair, "publication_id": True}]}))
    with pytest.raises(ValueError, match="publication"):
        helper["_load_followup"](path)


def test_extra_publications_never_overwrite_frozen_originals(helper, tmp_path):
    path = tmp_path / "extra.json"
    path.write_text(json.dumps({"publications": [{"id": 2}]}))
    assert helper["_load_extra_publications"](path, {1: {"id": 1}}) == {2: {"id": 2}}
    path.write_text(json.dumps({"publications": [{"id": 1}]}))
    with pytest.raises(ValueError, match="duplicates"):
        helper["_load_extra_publications"](path, {1: {"id": 1}})


def test_followup_requires_owner_labeled_pairs_but_ignores_non_pair_notes(
    helper, tmp_path
):
    path = tmp_path / "review.json"
    pair = {"primary_publication_id": 1, "publication_id": 2, "label": "duplicate"}
    path.write_text(
        json.dumps({"observations": [pair, {"label": "removed_from_folder"}]})
    )
    assert helper["_load_followup"](path) == [pair]
    path.write_text(json.dumps({"observations": [{"label": "removed_from_folder"}]}))
    with pytest.raises(ValueError, match="pair"):
        helper["_load_followup"](path)
    path.write_text(json.dumps({"observations": [pair, {**pair, "label": "duplcate"}]}))
    with pytest.raises(ValueError, match="label"):
        helper["_load_followup"](path)


def test_read_only_followup_cli_fails_until_owner_pair_is_separate(
    helper, tmp_path, monkeypatch, capsys
):
    data = tmp_path / "data"
    data.mkdir()
    first_url = "https://example.org/1"
    (data / "labels.json").write_text(
        json.dumps(
            {
                "cases": [
                    {
                        "export_position": 1,
                        "story_id": "old",
                        "version": 1,
                        "include_in_score": True,
                        "links": [{"link": 1, "publication_id": 1, "label": "primary"}],
                    }
                ],
                "version_checks": [],
            }
        )
    )
    (data / "labeled-originals.json").write_text(
        json.dumps({"publications": [{"id": 1, "original_url": first_url}]})
    )
    (data / "review-export.json").write_text(
        json.dumps([{"story_id": "old", "version": 1, "numbered_links": [first_url]}])
    )
    (data / "release-originals.json").write_text(json.dumps({"cases": []}))
    review = tmp_path / "followup.json"
    review.write_text(
        json.dumps(
            {
                "observations": [
                    {
                        "primary_publication_id": 1,
                        "publication_id": 2,
                        "label": "unrelated",
                    }
                ]
            }
        )
    )
    extra = tmp_path / "extra.json"
    extra.write_text(json.dumps({"publications": [{"id": 2}]}))
    database = tmp_path / "review.db"
    with sqlite3.connect(database) as db:
        db.execute(
            "create table story_sources(publication_id integer, story_id text, contribution text)"
        )
        db.execute("create table story_updates(publication_id integer, story_id text)")
        db.executemany(
            "insert into story_sources values(?,?,?)",
            [(1, "a", "original"), (2, "a", "repeat")],
        )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            str(SCRIPT),
            "--data",
            str(data),
            "--followup-review",
            str(review),
            "--followup-publications",
            str(extra),
            "--followup-db",
            str(database),
            "--check-followup",
        ],
    )
    with pytest.raises(SystemExit) as failed:
        helper["main"]()
    assert failed.value.code == 1
    assert json.loads(capsys.readouterr().out)["followup"]["counts"]["failed"] == 1
    with sqlite3.connect(database) as db:
        db.execute("update story_sources set story_id='b' where publication_id=2")
    helper["main"]()
    assert json.loads(capsys.readouterr().out)["followup"]["counts"]["passed"] == 1
