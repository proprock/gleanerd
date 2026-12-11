"""Replay the synthetic pilot corpus without polling feeds or sending a digest."""

import argparse
import json
import sys
from collections import Counter, defaultdict
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from resource import RUSAGE_SELF, getrusage
from sqlite3 import Connection
from tempfile import TemporaryDirectory
from time import monotonic

from gleanerd.config import Config, load_config
from gleanerd.digest import build_digest_entries
from gleanerd.metrics import observe_cycle
from gleanerd.model import ModelClient, configured_model
from gleanerd.preferences import select_stories, selection_profile_key
from gleanerd.processing.candidates import find_candidates
from gleanerd.processing.pipeline import process_batch
from gleanerd.processing.repeats import comparison_key
from gleanerd.publications import Publication
from gleanerd.storage import (
    PendingPublication,
    Source,
    Story,
    get_publication,
    latest_story_update,
    mark_story_update_shown,
    open_database,
    pending_publications,
    save_processing_result,
    save_publication,
    save_source,
    stories_for_selection,
    story_for_publication,
)

_FIXTURE = (
    Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "pilot_quality.json"
)
_REPLAY_START = datetime(2026, 1, 15, 9, tzinfo=UTC)


@dataclass(frozen=True)
class Case:
    id: str
    event: str
    language: str
    role: str
    selected: bool
    phase: int
    text: str
    link: str
    source: str = "synthetic"
    forward_reference: str | None = None


def _exact_baseline(
    db: Connection, item: PendingPublication, known: dict[str, int]
) -> None:
    key = comparison_key(item.publication.text)
    previous_id = known.get(key) if key else None
    existing = story_for_publication(db, previous_id) if previous_id else None
    story = existing or Story(
        f"baseline-{item.id}", item.publication.text[:1200], "", 0.0, 1
    )
    if not save_processing_result(
        db,
        item,
        story,
        contribution="repeat" if existing else "original",
        record_update=existing is None,
    ):
        raise RuntimeError(
            f"Could not store exact-copy baseline result for item {item.id}."
        )
    if key and previous_id is None:
        known[key] = item.id


def _preview(
    db: Connection,
    config: Config,
    model: ModelClient,
    now: datetime,
) -> list[dict]:
    select_stories(db, config, client=model, limit=100)
    material = {
        (row["story_id"], row["number"]): row["native_id"]
        for row in db.execute(
            """
            SELECT story_updates.story_id, story_updates.number, publications.native_id
            FROM story_updates JOIN publications ON publications.id = publication_id
            """
        )
    }
    presented = []
    for entry in build_digest_entries(db, config, client=model, limit=100):
        presented.append(
            {
                "article": material[entry.story_id, entry.number],
                "topic": entry.topic,
                "destination": config.destinations[entry.topic],
                "description": entry.description,
                "contribution": entry.contribution,
                "source_links": [link.url for link in entry.source_links],
            }
        )
        mark_story_update_shown(db, entry.story_id, entry.number, shown_at=now)
    return presented


def _observations(db: Connection) -> dict[str, dict]:
    rows = db.execute(
        """
        SELECT p.native_id, p.processing_state, p.processing_attempts,
               s.id AS story_id, s.topic, a.contribution, selection.reason,
               criteria.decision AS criterion_decision,
               coalesce(criteria.suppressed, 0) AS criteria_suppressed
        FROM publications AS p
        LEFT JOIN story_sources AS a ON a.publication_id = p.id
        LEFT JOIN stories AS s ON s.id = a.story_id
        LEFT JOIN publication_criteria AS criteria
            ON criteria.publication_id = p.id AND criteria.revision = p.revision
        LEFT JOIN story_selections AS selection
            ON selection.story_id = s.id AND selection.update_number = s.update_number
        ORDER BY p.id
        """
    )
    return {row["native_id"]: dict(row) for row in rows}


def _summarize(
    cases: Sequence[Case], observations: dict[str, dict], presented: list[dict]
) -> dict:
    by_article = {case.id: case for case in cases}
    shown = {entry["article"] for entry in presented}
    grouped = defaultdict(list)
    for case in cases:
        if story_id := observations[case.id]["story_id"]:
            grouped[story_id].append(case.id)
    incorrect_merges = [
        members
        for members in grouped.values()
        if len({by_article[article].event for article in members}) > 1
    ]
    expected = {case.id for case in cases if case.selected and case.role != "repeat"}
    target_updates = {
        case.id for case in cases if case.selected and case.role == "correction"
    }
    unsupported = []
    for entry in presented:
        article = by_article[entry["article"]]
        text = comparison_key(entry["description"].removesuffix("…"))
        if not text or text not in comparison_key(article.text):
            unsupported.append(article.id)
    return {
        "shown": len(presented),
        "missed_important_updates": sorted(target_updates - shown),
        "incorrect_merges": incorrect_merges,
        "redundant_entries": [
            entry["article"]
            for entry in presented
            if by_article[entry["article"]].role == "repeat"
        ],
        "unsupported_claim_entries": unsupported,
        "missed_expected_entries": sorted(expected - shown),
        "shown_despite_exclusion": sorted(
            article for article in shown if not by_article[article].selected
        ),
        "pending": [
            article
            for article, state in observations.items()
            if state["processing_state"] == "pending"
        ],
        "selection_decisions": dict(
            Counter(
                "suppressed"
                if state["criteria_suppressed"]
                else "selected"
                if state["topic"]
                else "excluded"
                if state["reason"]
                else "unresolved"
                for state in observations.values()
            )
        ),
    }


def _preview_with_backlog(
    db: Connection,
    config: Config,
    model: ModelClient,
    now: datetime,
    active_phase: int,
    phases_by_id: dict[str, int],
) -> tuple[list[dict], int]:
    profile = selection_profile_key(config, model)
    backlog = 0
    for story_id, _, _ in stories_for_selection(db, profile, limit=100):
        if update := latest_story_update(db, story_id):
            item = get_publication(db, update.publication_id)
            if item and phases_by_id[item.publication.native_id] < active_phase:
                backlog += 1
    return _preview(db, config, model, now), backlog


def _replay(
    database: Path,
    config: Config,
    model: ModelClient,
    cases: Sequence[Case],
    *,
    exact_only: bool,
) -> dict:
    started = monotonic()
    presented = []
    shortlist = {}
    seen_text: dict[str, int] = {}
    phases_by_id = {case.id: case.phase for case in cases}
    selection_backlog = 0
    with observe_cycle(emit=False) as stages, closing(open_database(database)) as db:
        save_source(
            db, Source("synthetic", "rss", "https://pilot.example.org/feed.xml")
        )
        for source in sorted({case.source for case in cases} - {"synthetic"}):
            save_source(db, Source(source, "telegram", source))
        now = _REPLAY_START
        for index, case in enumerate(cases):
            if index and cases[index - 1].phase != case.phase:
                entries, backlog = _preview_with_backlog(
                    db, config, model, now, cases[index - 1].phase, phases_by_id
                )
                presented.extend(entries)
                selection_backlog += backlog
            now = _REPLAY_START + timedelta(minutes=index)
            publication = Publication(
                case.source,
                case.id,
                case.text,
                now,
                original_url=case.link,
                language=case.language,
                forward_reference=case.forward_reference,
            )
            save_publication(db, publication)
            if exact_only:
                (item,) = pending_publications(db, limit=1)
                _exact_baseline(db, item, seen_text)
            else:
                shortlist[case.id] = [
                    match.supporting_publication.publication.native_id
                    for match in find_candidates(
                        db, publication, now=now, settings=config.comparison
                    )
                ]
                process_batch(db, config, model, now=now, limit=1)
        if cases:
            entries, backlog = _preview_with_backlog(
                db, config, model, now, cases[-1].phase, phases_by_id
            )
            presented.extend(entries)
            selection_backlog += backlog
        observed = _observations(db)
    peak = getrusage(RUSAGE_SELF).ru_maxrss
    return {
        "elapsed_seconds": round(monotonic() - started, 2),
        "processed": sum(
            item["processing_state"] == "processed" for item in observed.values()
        ),
        "deferred": sum(
            item["processing_state"] == "pending" for item in observed.values()
        ),
        "model_calls": {
            name: stage.counts["requests"]
            if (stage := stages.get(f"model_{name}"))
            else 0
            for name in ("comparison", "selection", "excerpt")
        },
        "comparison_validation_errors": {
            name.removeprefix("invalid_response_"): count
            for name, count in comparison.counts.items()
            if name.startswith("invalid_response_")
        }
        if (comparison := stages.get("model_comparison"))
        else {},
        "early_criteria": observation.report()
        if (observation := stages.get("early_criteria"))
        else {},
        "model_criteria": evaluation.report()
        if (evaluation := stages.get("model_criteria"))
        else {},
        "selection_backlog_candidates": selection_backlog,
        "peak_replay_process_bytes": peak if sys.platform == "darwin" else peak * 1024,
        "metrics": _summarize(cases, observed, presented),
        "shortlists": shortlist,
        "presented": presented,
        "observations": observed,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path(".local/config.toml"))
    parser.add_argument("--mode", choices=("both", "pipeline", "exact"), default="both")
    parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Write the synthetic results as JSON.",
    )
    criteria_options = parser.add_mutually_exclusive_group()
    criteria_options.add_argument(
        "--observe-criteria",
        dest="criteria_mode",
        action="store_const",
        const="observe",
        default="off",
        help="Evaluate synthetic source criteria without applying them.",
    )
    criteria_options.add_argument(
        "--apply-criteria",
        dest="criteria_mode",
        action="store_const",
        const="apply",
        help="Apply source criteria to the synthetic stream.",
    )
    args = parser.parse_args()
    if args.criteria_mode != "off" and args.mode != "pipeline":
        parser.error("Criteria evaluation requires --mode pipeline.")
    settings = load_config(args.config)
    model = configured_model(settings)
    if model is None or not model.settings.local:
        parser.error("Configure a loopback model before running the evaluation.")
    fixture = json.loads(_FIXTURE.read_text())
    cases = [Case(**case) for case in fixture["publications"]]
    expected_stream = fixture.get("stream_expectations", {})
    if args.criteria_mode == "apply":
        cases = [
            replace(case, selected=bool(expected_stream[case.id]["filtered_topic"]))
            if case.id in expected_stream
            else case
            for case in cases
        ]
    config = replace(
        settings,
        sources={case.source: {"processing": "local"} for case in cases},
        topics=fixture["topics"],
        interests=fixture["interests"],
        destinations={
            topic: -1000000000000 - number
            for number, topic in enumerate(fixture["topics"], 1)
        },
        export_schedule=None,
        criteria_mode=args.criteria_mode,
        criteria=fixture.get("criteria", {}),
        source_criteria=fixture.get("source_criteria", {})
        if args.criteria_mode != "off"
        else {},
    )
    modes = ("exact", "pipeline") if args.mode == "both" else (args.mode,)
    result: dict[str, object] = {
        "model": model.settings.name,
        "lookback_hours": config.comparison.lookback_hours,
        "candidate_limit": config.comparison.candidate_limit,
        "timeout_seconds": model.settings.timeout,
        "criteria_mode": config.criteria_mode,
        "input_order": [case.id for case in cases],
        "stream_expectations": expected_stream,
    }
    with TemporaryDirectory(prefix="gleanerd-eval-") as directory:
        for mode in modes:
            print(f"Replaying {len(cases)} synthetic items in {mode} mode.", flush=True)
            observed = _replay(
                Path(directory) / f"{mode}.sqlite3",
                config,
                model,
                cases,
                exact_only=mode == "exact",
            )
            observed["false_proposed_exclusions"] = [
                case.id
                for case in cases
                if observed["observations"][case.id]["criterion_decision"] == "ignore"
                and bool(
                    expected_stream[case.id]["filtered_topic"]
                    if case.id in expected_stream
                    else case.selected
                )
            ]
            result[mode] = observed
            metrics = observed["metrics"]
            print(
                f"{mode}: {metrics['shown']} entries; {len(metrics['pending'])} pending.",
                flush=True,
            )
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
