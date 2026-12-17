"""Opt-in L68 acceptance tests on private, real Telegram publications only."""

import json
import runpy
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


def test_series_collection_guard_preserves_labeled_positive_links(l68_history):
    from gleanerd.processing.repeats import repeat_conflict

    _, cases, _, publications = l68_history
    links = {link["link"]: link for link in cases[6]["links"]}
    collection = publications[links[9]["publication_id"]]["text"]
    for number in (1, 10, 11):
        episode = publications[links[number]["publication_id"]]["text"]
        assert repeat_conflict(episode, collection) == "series_conflict"
    for case in cases.values():
        primary = next(link for link in case["links"] if link["label"] == "primary")
        for link in case["links"]:
            if link["label"] in {"duplicate", "new_fact", "related"}:
                assert (
                    repeat_conflict(
                        publications[primary["publication_id"]]["text"],
                        publications[link["publication_id"]]["text"],
                    )
                    != "series_conflict"
                )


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
