"""Replay the synthetic pilot corpus without polling feeds or sending a digest."""

import argparse
import json
from collections import Counter, defaultdict
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from sqlite3 import Connection
from tempfile import TemporaryDirectory
from time import monotonic

from gleanerd.config import Config, load_config
from gleanerd.digest import build_digest_entries
from gleanerd.model import ModelClient, configured_model
from gleanerd.preferences import select_stories
from gleanerd.processing.candidates import find_candidates
from gleanerd.processing.pipeline import process_batch
from gleanerd.processing.repeats import comparison_key
from gleanerd.publications import Publication
from gleanerd.storage import (
    PendingPublication,
    Source,
    Story,
    mark_story_update_shown,
    open_database,
    pending_publications,
    save_processing_result,
    save_publication,
    save_source,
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
               s.id AS story_id, s.topic, a.contribution, selection.reason
        FROM publications AS p
        LEFT JOIN story_sources AS a ON a.publication_id = p.id
        LEFT JOIN stories AS s ON s.id = a.story_id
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
                "selected"
                if state["topic"]
                else "excluded"
                if state["reason"]
                else "unresolved"
                for state in observations.values()
            )
        ),
    }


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
    with closing(open_database(database)) as db:
        save_source(
            db, Source("synthetic", "rss", "https://pilot.example.org/feed.xml")
        )
        now = _REPLAY_START
        for index, case in enumerate(cases):
            if index and cases[index - 1].phase != case.phase:
                presented.extend(_preview(db, config, model, now))
            now = _REPLAY_START + timedelta(minutes=index)
            publication = Publication(
                "synthetic",
                case.id,
                case.text,
                now,
                original_url=case.link,
                language=case.language,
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
        presented.extend(_preview(db, config, model, now))
        observed = _observations(db)
    return {
        "elapsed_seconds": round(monotonic() - started, 2),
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
    args = parser.parse_args()
    settings = load_config(args.config)
    model = configured_model(settings)
    if model is None or not model.settings.local:
        parser.error("Configure a loopback model before running the evaluation.")
    fixture = json.loads(_FIXTURE.read_text())
    cases = [Case(**case) for case in fixture["publications"]]
    config = replace(
        settings,
        sources={"synthetic": {"processing": "local"}},
        topics=fixture["topics"],
        interests=fixture["interests"],
        destinations={
            topic: -1000000000000 - number
            for number, topic in enumerate(fixture["topics"], 1)
        },
        export_schedule=None,
    )
    modes = ("exact", "pipeline") if args.mode == "both" else (args.mode,)
    result: dict[str, object] = {
        "model": model.settings.name,
        "lookback_hours": config.comparison.lookback_hours,
        "candidate_limit": config.comparison.candidate_limit,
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
            result[mode] = observed
            metrics = observed["metrics"]
            print(
                f"{mode}: {metrics['shown']} entries; {len(metrics['pending'])} pending.",
                flush=True,
            )
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
