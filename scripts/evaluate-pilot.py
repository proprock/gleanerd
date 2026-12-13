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
from gleanerd.model import MAX_CANDIDATES, ModelClient, configured_model
from gleanerd.preferences import select_stories, selection_profile_key
from gleanerd.processing.candidates import find_candidates
from gleanerd.processing.pipeline import process_batch
from gleanerd.processing.repeats import comparison_key
from gleanerd.publications import Publication
from gleanerd.storage import (
    PendingPublication,
    Source,
    Story,
    StorySelection,
    get_publication,
    latest_story_update,
    mark_story_update_shown,
    open_database,
    pending_publications,
    queue_snapshot,
    save_processing_result,
    save_publication,
    save_source,
    save_story_selection,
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
    required_excerpt: str | None = None

    def publication(self, now: datetime) -> Publication:
        return Publication(
            self.source,
            self.id,
            self.text,
            now,
            original_url=self.link,
            language=self.language,
            forward_reference=self.forward_reference,
        )


def _remember_label(db: Connection, case: Case, now: datetime) -> None:
    save_publication(db, case.publication(now))
    (item,) = pending_publications(db, limit=1)
    if not save_processing_result(
        db, item, Story(case.event, case.text[:1200], "", 0, 1), contribution=case.role
    ):
        raise RuntimeError(f"Failed to store synthetic event for {case.id}.")


def _seed(db: Connection, cases: Sequence[Case], history: Sequence[Case]) -> None:
    save_source(db, Source("synthetic", "rss", "https://pilot.example.org/feed.xml"))
    for source in sorted({case.source for case in (*history, *cases)} - {"synthetic"}):
        save_source(db, Source(source, "telegram", source))
    for index, case in enumerate(history):
        _remember_label(
            db,
            case,
            _REPLAY_START
            - timedelta(hours=166 * (len(history) - index) / len(history)),
        )


def _retrieval(
    database: Path, config: Config, cases: Sequence[Case], history: Sequence[Case]
) -> list[dict]:
    """Measure retrieval against prior labels independently of model decisions."""
    rows = []
    seen = {case.event for case in history}
    with closing(open_database(database)) as db:
        _seed(db, cases, history)
        for index, case in enumerate(cases):
            now = _REPLAY_START + timedelta(minutes=index)
            matches = find_candidates(
                db, case.publication(now), now=now, settings=config.comparison
            )
            candidates = [m.story.id for m in matches[:MAX_CANDIDATES]]
            rows.append(
                {
                    "article": case.id,
                    "language": case.language,
                    "role": case.role,
                    "expected": case.event if case.event in seen else None,
                    "candidates": candidates,
                    "rank": candidates.index(case.event) + 1
                    if case.event in candidates
                    else None,
                }
            )
            _remember_label(db, case, now)
            seen.add(case.event)
    return rows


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
    select_stories(db, config, client=model, limit=100, now=now)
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
                "story_id": entry.story_id,
                "version": entry.number,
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
    missing_evidence = []
    for entry in presented:
        article = by_article[entry["article"]]
        text = comparison_key(entry["description"].removesuffix("…"))
        if (
            article.required_excerpt
            and comparison_key(article.required_excerpt) not in text
        ):
            missing_evidence.append(article.id)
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
        "missing_excerpt_evidence": missing_evidence,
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


def _grouping_diagnostics(
    cases: Sequence[Case],
    candidate_stories: dict[str, list[str]],
    observations: dict[str, dict],
    presented: list[dict],
) -> list[dict]:
    originals: dict[str, str] = {}
    diagnostics = []
    for case in cases:
        if case.role == "original":
            originals.setdefault(case.event, case.id)
            continue
        if not (original := originals.get(case.event)):
            continue
        expected_story = observations[original]["story_id"]
        observed = observations[case.id]
        actual_story = observed["story_id"]
        contribution = observed["contribution"]
        shortlist = candidate_stories.get(case.id)
        candidate_hit = (
            expected_story in shortlist
            if shortlist is not None and expected_story is not None
            else None
        )
        joined = expected_story is not None and expected_story == actual_story
        if observed["processing_state"] == "pending":
            outcome = "deferred"
        elif joined and contribution == case.role:
            outcome = "expected"
        elif candidate_hit is None:
            outcome = "unavailable"
        elif not candidate_hit:
            outcome = "candidate_miss"
        else:
            outcome = "comparison_mismatch"
        diagnostics.append(
            {
                "article": case.id,
                "expected_article": original,
                "expected_contribution": case.role,
                "candidate_hit": candidate_hit,
                "contribution": contribution,
                "joined_expected_story": joined,
                "outcome": outcome,
                "preview_versions": [
                    {
                        "article": entry["article"],
                        "version": entry["version"],
                        "source_links": entry["source_links"],
                    }
                    for entry in presented
                    if entry["story_id"] in (expected_story, actual_story)
                ],
            }
        )
    return diagnostics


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
    for story_id, _, _, _ in stories_for_selection(db, profile, limit=100):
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
    history: Sequence[Case] = (),
    retry_rounds: int = 0,
) -> dict:
    started = monotonic()
    presented = []
    shortlist = {}
    candidate_stories = {}
    seen_text: dict[str, int] = {}
    phases_by_id = {case.id: case.phase for case in cases}
    selection_backlog = 0
    with observe_cycle(emit=False) as stages, closing(open_database(database)) as db:
        _seed(db, cases, history)
        profile = selection_profile_key(config, model)
        for earlier in history:
            save_story_selection(
                db,
                StorySelection(earlier.event, None, (), 0, "Historical distractor."),
                number=1,
                profile_key=profile,
            )
        now = _REPLAY_START
        for index, case in enumerate(cases):
            if index and cases[index - 1].phase != case.phase:
                entries, backlog = _preview_with_backlog(
                    db, config, model, now, cases[index - 1].phase, phases_by_id
                )
                presented.extend(entries)
                selection_backlog += backlog
            now = _REPLAY_START + timedelta(minutes=index)
            publication = case.publication(now)
            save_publication(db, publication)
            if exact_only:
                (item,) = pending_publications(db, limit=1)
                _exact_baseline(db, item, seen_text)
            else:
                matches = find_candidates(
                    db, publication, now=now, settings=config.comparison
                )
                shortlist[case.id] = [
                    match.supporting_publication.publication.native_id
                    for match in matches
                ]
                candidate_stories[case.id] = [
                    match.story.id for match in matches[:MAX_CANDIDATES]
                ]
                process_batch(db, config, model, now=now, limit=1)
        if cases:
            entries, backlog = _preview_with_backlog(
                db, config, model, now, cases[-1].phase, phases_by_id
            )
            presented.extend(entries)
            selection_backlog += backlog
        retry_passes = []
        for _ in range(retry_rounds):
            pending = len(pending_publications(db, limit=100))
            if not pending:
                break
            before = monotonic()
            now += timedelta(minutes=5)
            result = process_batch(db, config, model, now=now, limit=100)
            recovered = _preview(db, config, model, now)
            presented.extend(recovered)
            retry_passes.append(
                {
                    "pending_before": pending,
                    "processed": result.processed,
                    "new_entries": len(recovered),
                    "elapsed_seconds": round(monotonic() - before, 2),
                }
            )
        queues = {}
        for name, key in (("grouping", None), ("selection", profile)):
            pending, age, retries, _ = queue_snapshot(db, now, profile_key=key)
            queues[name] = {"pending": pending, "oldest_s": age, "retries": retries}
        all_rows = _observations(db)
        observed = {case.id: all_rows[case.id] for case in cases}
    peak = getrusage(RUSAGE_SELF).ru_maxrss
    elapsed = monotonic() - started
    processed = sum(
        item["processing_state"] == "processed" for item in observed.values()
    )
    return {
        "elapsed_seconds": round(elapsed, 2),
        "processed": processed,
        "processed_per_hour": round(processed * 3600 / elapsed, 2) if elapsed else None,
        "queues": queues,
        "retry_passes": retry_passes,
        "model_stages": {
            name: stage.report()
            for name, stage in stages.items()
            if name.startswith("model_")
        },
        "deferred": sum(
            item["processing_state"] == "pending" for item in observed.values()
        ),
        "model_calls": {
            name: stage.counts["requests"]
            if (stage := stages.get(f"model_{name}"))
            else 0
            for name in ("criteria", "comparison", "selection", "excerpt")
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
        "evidenced_repeat": dict(stages["evidenced_repeat"].counts)
        if "evidenced_repeat" in stages
        else {},
        "stage_details": {
            name: dict(stage.details) for name, stage in stages.items() if stage.details
        },
        "joined_distractors": [
            case.id
            for case in cases
            if observed[case.id]["story_id"] in {h.event for h in history}
        ],
        "peak_replay_process_bytes": peak if sys.platform == "darwin" else peak * 1024,
        "metrics": _summarize(cases, observed, presented),
        "shortlists": shortlist,
        "grouping_diagnostics": _grouping_diagnostics(
            cases, candidate_stories, observed, presented
        ),
        "presented": presented,
        "observations": observed,
    }


def _load_fixture(sample: str = "all") -> dict:
    """Keep the original baseline and the pilot-derived cases independently replayable."""
    fixture = json.loads(_FIXTURE.read_text())
    if sample == "baseline":
        return fixture
    releases = json.loads(_FIXTURE.with_name("pilot_releases.json").read_text())[
        "publications"
    ]
    if sample == "releases":
        fixture["publications"] = []
        fixture["stream_expectations"] = {}
        fixture["criteria"] = {}
        fixture["source_criteria"] = {}
    fixture["publications"].extend(releases)
    for term in ("Unreal Engine", "Astra"):
        fixture["topics"]["technology"]["terms"].append(term)
        fixture["interests"]["include"].append(term)
    for row in releases:
        if row["role"] == "original":
            fixture["stream_expectations"][row["id"]] = {
                "criteria_matches": [],
                "baseline_topic": "technology",
                "filtered_topic": "technology",
                "source_links": [
                    item["link"] for item in releases if item["event"] == row["event"]
                ],
            }
    return fixture


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path(".local/config.toml"))
    parser.add_argument(
        "--mode", choices=("both", "pipeline", "exact", "retrieval"), default="both"
    )
    parser.add_argument(
        "--retry-rounds",
        type=int,
        choices=(0, 1, 2),
        default=0,
        help="Simulate up to two later cycles for pending comparisons.",
    )
    parser.add_argument(
        "--skip-disjoint-comparisons",
        action="store_true",
        help="Test the numbered-subject comparison bypass.",
    )
    samples = parser.add_mutually_exclusive_group()
    samples.add_argument(
        "--sample",
        choices=("all", "baseline", "releases"),
        help="All 39 items (default), the original 30, or nine release reports.",
    )
    samples.add_argument(
        "--dense",
        choices=("tuning", "held-out"),
        help="Use 100 labeled items with a populated history.",
    )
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
    if (
        args.retry_rounds or args.skip_disjoint_comparisons
    ) and args.mode != "pipeline":
        parser.error("Comparison experiments require --mode pipeline.")
    settings = load_config(args.config)
    if args.skip_disjoint_comparisons:
        settings = replace(
            settings,
            comparison=replace(settings.comparison, skip_disjoint_comparisons=True),
        )
    fixture = _load_fixture("baseline" if args.dense else args.sample or "all")
    history = []
    if args.dense:
        from dense_cases import dense_cases

        previous, fixture["publications"] = dense_cases(args.dense)
        history = [Case(**item) for item in previous]
        fixture["criteria"] = {
            "weights": "A language model is released with publicly downloadable weights.",
            "promotion": "The main purpose is explicit commercial promotion.",
        }
        fixture["source_criteria"] = {
            "ignore": {"promotion": "ignore"},
            "highlight": {"weights": "highlight"},
            "mixed": {"weights": "highlight", "promotion": "ignore"},
        }
        fixture["stream_expectations"] = {}
    cases = [Case(**case) for case in fixture["publications"]]
    expected_stream = fixture.get("stream_expectations", {})
    if args.criteria_mode == "apply":
        cases = [
            replace(case, selected=bool(expected_stream[case.id]["filtered_topic"]))
            if case.id in expected_stream
            else replace(case, selected=True)
            if args.dense and case.source == "mixed"
            else case
            for case in cases
        ]
    config = replace(
        settings,
        sources={case.source: {"processing": "local"} for case in (*history, *cases)},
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
    if args.mode == "retrieval":
        with TemporaryDirectory(prefix="gleanerd-eval-") as directory:
            rows = _retrieval(
                Path(directory) / "labels.sqlite3", config, cases, history
            )
        args.output.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n")
        return
    model = configured_model(settings)
    if model is None or not model.settings.local:
        parser.error("Configure a loopback model before running the evaluation.")
    modes = ("exact", "pipeline") if args.mode == "both" else (args.mode,)
    result: dict[str, object] = {
        "model": model.settings.name,
        "lookback_hours": config.comparison.lookback_hours,
        "candidate_limit": config.comparison.candidate_limit,
        "adaptive_candidates": config.comparison.adaptive_candidates,
        "skip_disjoint_comparisons": config.comparison.skip_disjoint_comparisons,
        "retry_rounds": args.retry_rounds,
        "timeout_seconds": model.settings.timeout,
        "criteria_mode": config.criteria_mode,
        "direct_excerpts": config.direct_excerpts,
        "direct_excerpt_max_chars": config.direct_excerpt_max_chars,
        "indexed_excerpts": config.indexed_excerpts,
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
                history=history,
                retry_rounds=args.retry_rounds,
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
