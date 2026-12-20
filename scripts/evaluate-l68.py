"""Replay the private, owner-labeled L68 Telegram exports and release controls."""

import argparse
import json
import sys
from collections import Counter
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from sqlite3 import Connection, Row, connect
from tempfile import TemporaryDirectory
from time import monotonic

from gleanerd.config import Config, load_config
from gleanerd.diagnostics import log
from gleanerd.digest import describe_digest_entries
from gleanerd.model import ModelClient, configured_model
from gleanerd.processing.diagnostics import observe_grouping
from gleanerd.processing.pipeline import process_batch
from gleanerd.publications import Publication
from gleanerd.sources.telegram_folders import apply_folder_sources
from gleanerd.storage import (
    Source,
    StoryUpdate,
    eligible_story_updates,
    latest_story_update,
    mark_story_update_shown,
    open_database,
    save_publication,
    save_source,
    story_for_publication,
)

sys.path.insert(0, str(Path(__file__).parent))
from model_cache import with_cache

_POSITIVE = {"duplicate", "new_fact", "related"}
_JUDGED = _POSITIVE | {"unrelated"}


def _load(data: Path, name: str):
    return json.loads((data / f"{name}.json").read_text(encoding="utf-8"))


def _load_followup(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("observations"), list):
        raise TypeError("Follow-up review must contain an observations list.")
    pairs = []
    seen = set()
    for row in data["observations"]:
        if not isinstance(row, dict):
            raise TypeError("Follow-up observations must be objects.")
        if row.get("label") in {
            "removed_from_folder",
            "publication_time_metadata_needed",
        }:
            continue
        if row.get("label") not in {"unrelated", "duplicate", "new_fact"}:
            raise ValueError("Follow-up observation has an unknown label.")
        first, second = row.get("primary_publication_id"), row.get("publication_id")
        if (
            type(first) is not int
            or type(second) is not int
            or first <= 0
            or second <= 0
            or first == second
        ):
            raise ValueError(
                "Follow-up pair requires two distinct positive publication IDs."
            )
        key = tuple(sorted((first, second)))
        if key in seen:
            raise ValueError("Follow-up review contains a duplicate pair.")
        seen.add(key)
        pairs.append(row)
    if not pairs:
        raise ValueError("Follow-up review must contain at least one labeled pair.")
    return pairs


def _evaluate_followup(db: Connection, pairs: list[dict]) -> dict:
    outcomes = []
    for pair in pairs:
        first, second = (
            db.execute(
                "SELECT story_id, contribution FROM story_sources WHERE publication_id = ?",
                (pair[key],),
            ).fetchone()
            for key in ("primary_publication_id", "publication_id")
        )
        same = bool(first and second and first["story_id"] == second["story_id"])
        material = bool(
            second
            and second["contribution"] != "repeat"
            and db.execute(
                "SELECT 1 FROM story_updates WHERE publication_id = ? AND story_id = ?",
                (pair["publication_id"], second["story_id"]),
            ).fetchone()
        )
        if not first or not second:
            status = "unassessed"
        elif pair["label"] == "unrelated":
            status = "failed" if same else "passed"
        elif pair["label"] == "duplicate":
            status = "passed" if same else "failed"
        else:
            status = "passed" if same and material else "failed"
        outcomes.append(
            {
                "primary_publication_id": pair["primary_publication_id"],
                "publication_id": pair["publication_id"],
                "label": pair["label"],
                "status": status,
                "same_story": same,
                "material_version": material,
            }
        )
    counts = Counter(row["status"] for row in outcomes)
    return {
        "counts": {key: counts[key] for key in ("passed", "failed", "unassessed")},
        "pairs": outcomes,
    }


def _followup_failures(report: dict) -> list[str]:
    if report["counts"]["failed"] or report["counts"]["unassessed"]:
        return ["Follow-up owner-labeled pairs failed or were not assessed."]
    return []


def _load_extra_publications(path: Path, originals: dict[int, dict]) -> dict[int, dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("publications"), list):
        raise TypeError("Follow-up publications must contain a publications list.")
    extra: dict[int, dict] = {}
    for row in data["publications"]:
        if (
            not isinstance(row, dict)
            or type(row.get("id")) is not int
            or row["id"] <= 0
        ):
            raise ValueError("Follow-up publication requires a positive ID.")
        if row["id"] in originals or row["id"] in extra:
            raise ValueError("Follow-up publication duplicates an archived ID.")
        extra[row["id"]] = row
    return extra


def _frozen(cases: list[dict], exports: list[dict], originals: dict[int, dict]) -> dict:
    by_position = dict(enumerate(exports, 1))
    found: Counter[str] = Counter()
    for case in cases:
        export = by_position[case["export_position"]]
        urls = export["numbered_links"]
        if (case["story_id"], case["version"]) != (
            export["story_id"],
            export["version"],
        ):
            raise ValueError(
                f"Frozen export identity mismatch in case {case['export_position']}."
            )
        if len(urls) != len(case["links"]):
            raise ValueError(
                f"Frozen link count mismatch in case {case['export_position']}."
            )
        for link in case["links"]:
            if (
                originals[link["publication_id"]]["original_url"]
                != urls[link["link"] - 1]
            ):
                raise ValueError(
                    f"Frozen link URL mismatch in case {case['export_position']}."
                )
            found[link["label"]] += 1
    return dict(found)


def _publication(row: dict) -> Publication:
    return Publication(
        row["source_id"],
        row["native_id"],
        row["text"],
        datetime.fromisoformat(row["retrieved_at"]),
        original_url=row["original_url"],
        published_at=_time(row["published_at"]),
        language=row["language"],
        forward_reference=row["forward_reference"],
        source_updated_at=_time(row["source_updated_at"]),
        has_media=row["has_media"],
        links=tuple(json.loads(row.get("links") or "[]")),
    )


def _time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _restore_publication(db: Connection, row: dict) -> None:
    # Each input is the captured current revision. Earlier texts are unavailable.
    db.execute(
        """
        INSERT INTO publications (
            id, source_id, native_id, original_url, published_at, retrieved_at,
            text, text_hash, language, forward_reference, source_updated_at, revision, has_media, links
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            row["id"],
            row["source_id"],
            row["native_id"],
            row["original_url"],
            row["published_at"],
            row["retrieved_at"],
            row["text"],
            row.get("text_hash") or sha256(row["text"].encode()).hexdigest(),
            row["language"],
            row["forward_reference"],
            row["source_updated_at"],
            row["revision"],
            row["has_media"],
            row.get("links"),
        ),
    )


def _replay(
    db: Connection,
    config: Config,
    model: ModelClient,
    publications: list[dict],
    sources: dict,
    *,
    label: str,
    diagnostics: bool = False,
) -> dict:
    source_ids = {row["source_id"] for row in publications}
    if not source_ids <= sources.keys():
        raise ValueError(f"Missing archived source metadata in {label}.")
    for source_id in sorted(source_ids):
        save_source(db, sources[source_id])
    deferred = 0
    trace = []

    def run_batch(*, now, limit):
        if not diagnostics:
            return process_batch(db, config, model, now=now, limit=limit)
        try:
            with observe_grouping() as events:
                return process_batch(db, config, model, now=now, limit=limit)
        finally:
            trace.extend(events)

    ordered = sorted(
        publications,
        key=lambda row: (datetime.fromisoformat(row["retrieved_at"]), row["id"]),
    )
    for index, row in enumerate(ordered, 1):
        _restore_publication(db, row)
        result = run_batch(now=datetime.fromisoformat(row["retrieved_at"]), limit=1)
        deferred += result.deferred
        if index % 20 == 0:
            log(
                "grouping_replay",
                f"{label}: {index}/{len(ordered)} originals replayed",
            )
    now = datetime.fromisoformat(ordered[-1]["retrieved_at"])
    for _ in range(3):
        pending = db.execute(
            "SELECT count(*) FROM publications WHERE processing_state = 'pending'"
        ).fetchone()[0]
        if pending == 0:
            break
        run_batch(now=now, limit=pending)
    result = {
        "originals": len(ordered),
        "deferred_on_initial_pass": deferred,
        "pending": db.execute(
            "SELECT count(*) FROM publications WHERE processing_state = 'pending'"
        ).fetchone()[0],
        "stories": db.execute("SELECT count(*) FROM stories").fetchone()[0],
        "updates": db.execute("SELECT count(*) FROM story_updates").fetchone()[0],
        "max_version": db.execute("SELECT max(update_number) FROM stories").fetchone()[
            0
        ],
        "contributions": dict(
            db.execute(
                "SELECT contribution, count(*) FROM story_sources GROUP BY contribution"
            )
        ),
    }
    if diagnostics:
        result["diagnostics"] = trace
    return result


def _urls(db: Connection, config: Config, update: StoryUpdate) -> set[str]:
    entries = describe_digest_entries(db, config, [("", update)], client=None)
    return {link.url for entry in entries for link in entry.source_links}


def _evaluate_cases(
    db: Connection, config: Config, cases: list[dict], originals: dict[int, dict]
) -> dict:
    report = []
    emitted: Counter[str] = Counter()
    emitted_on_story: Counter[str] = Counter()
    assigned: Counter[str] = Counter()
    for case in cases:
        position = case["export_position"]
        primary = next(
            link["publication_id"]
            for link in case["links"]
            if link["label"] == "primary"
        )
        primary_story = story_for_publication(db, primary)
        update = None
        if primary_story:
            anchor = db.execute(
                """
                SELECT story_id, number, publication_id, excerpt, contribution, source_id
                FROM story_updates JOIN publications ON publications.id = publication_id
                WHERE story_id = ? AND publication_id = ?
                ORDER BY number DESC LIMIT 1
                """,
                (primary_story.id, primary),
            ).fetchone()
            update = (
                StoryUpdate(**dict(anchor))
                if anchor
                else latest_story_update(db, primary_story.id)
            )
        urls = _urls(db, config, update) if update else set()
        story_urls = urls.copy()
        if primary_story:
            versions = db.execute(
                """
                SELECT story_id, number, publication_id, excerpt, contribution, source_id
                FROM story_updates JOIN publications ON publications.id = publication_id
                WHERE story_id = ?
                """,
                (primary_story.id,),
            )
            for version in versions:
                story_urls.update(_urls(db, config, StoryUpdate(**dict(version))))
        links = []
        memberships = {
            link["link"]: db.execute(
                "SELECT story_id, contribution FROM story_sources WHERE publication_id = ?",
                (link["publication_id"],),
            ).fetchone()
            for link in case["links"]
        }
        for link in case["links"]:
            label = link["label"]
            if label not in _JUDGED:
                continue
            publication_id = link["publication_id"]
            member = memberships[link["link"]]
            same_story = bool(
                primary_story and member and member["story_id"] == primary_story.id
            )
            url = originals[publication_id]["original_url"]
            shown = url in urls
            shown_on_story = url in story_urls
            if same_story:
                assigned[label] += 1
            if shown:
                emitted[label] += 1
            if shown_on_story:
                emitted_on_story[label] += 1
            assessment = {
                "link": link["link"],
                "label": label,
                "same_story": same_story,
                "emitted": shown,
                "emitted_on_story": shown_on_story,
                "contribution": member["contribution"] if member else None,
            }
            if label == "unrelated" and "comment" in link:
                assessment["explicit_unrelated"] = True
            if duplicate_of := link.get("duplicate_of_link"):
                other = memberships[duplicate_of]
                assessment["duplicate_of_link"] = duplicate_of
                assessment["same_story_as_duplicate"] = bool(
                    member and other and member["story_id"] == other["story_id"]
                )
            links.append(assessment)
        report.append(
            {
                "case": position,
                "original_version": case["version"],
                "replayed_version": primary_story.update_number
                if primary_story
                else None,
                "primary_link_emitted": originals[primary]["original_url"]
                in story_urls,
                "output_links": len(urls),
                "links": links,
            }
        )
    return {
        "related_links_expected": sum(
            link["label"] in _POSITIVE for case in cases for link in case["links"]
        ),
        "related_links_assigned": sum(assigned[key] for key in _POSITIVE),
        "related_links_emitted": sum(emitted_on_story[key] for key in _POSITIVE),
        "unrelated_links_assigned": assigned["unrelated"],
        "unrelated_links_emitted": emitted["unrelated"],
        "unrelated_links_emitted_on_story": emitted_on_story["unrelated"],
        "membership_by_label": dict(assigned),
        "emission_by_label": dict(emitted),
        "emission_on_story_by_label": dict(emitted_on_story),
        "cases": report,
    }


def _evaluate_historical(
    db: Connection, config: Config, cases: list[dict], originals: dict[int, dict]
) -> dict:
    report = []
    retained: Counter[str] = Counter()
    for case in cases:
        row = db.execute(
            """
            SELECT story_id, number, publication_id, excerpt, contribution, source_id
            FROM story_updates JOIN publications ON publications.id = publication_id
            WHERE story_id = ? AND number = ?
            """,
            (case["story_id"], case["version"]),
        ).fetchone()
        if row is None:
            raise ValueError(
                f"Pilot database has no frozen version for case {case['export_position']}."
            )
        urls = _urls(db, config, StoryUpdate(**dict(row)))
        missing = []
        unrelated = []
        for link in case["links"]:
            label = link["label"]
            if label not in _JUDGED | {"primary"}:
                continue
            if originals[link["publication_id"]]["original_url"] in urls:
                retained[label] += 1
                if label == "unrelated":
                    unrelated.append(link["link"])
            elif label != "unrelated":
                missing.append(link["link"])
        report.append(
            {
                "case": case["export_position"],
                "output_links": len(urls),
                "unrelated_links_retained": unrelated,
                "correct_links_missing": missing,
            }
        )
    return {
        "unrelated_links_emitted": retained["unrelated"],
        "related_links_emitted": sum(retained[key] for key in _POSITIVE),
        "primary_links_emitted": retained["primary"],
        "cases": report,
    }


def _evaluate_release(db: Connection, config: Config, expected: dict) -> dict:
    updates = eligible_story_updates(db)
    urls = {url for update in updates for url in _urls(db, config, update)}
    expected_urls = set(expected["distinct_source_links"])
    stories = list(db.execute("SELECT update_number FROM stories"))
    return {
        "passes": len(stories) == expected["story_count"]
        and len(updates) == expected["entry_count"]
        and all(row[0] == expected["story_version"] for row in stories)
        and urls == expected_urls,
        "stories": len(stories),
        "entries": len(updates),
        "max_version": max((row[0] for row in stories), default=None),
        "expected_links": len(expected_urls),
        "retained_links": len(expected_urls & urls),
        "unexpected_links": len(urls - expected_urls),
    }


def _check_archive(db: Connection, publications: list[dict]) -> dict:
    updates = eligible_story_updates(db)
    now = max(datetime.fromisoformat(row["retrieved_at"]) for row in publications)
    for update in updates:
        mark_story_update_shown(db, update.story_id, update.number, shown_at=now)
    reopened = sum(save_publication(db, _publication(row)) for row in publications)
    return {
        "shown_versions": len(updates),
        "unchanged_publications_reopened": reopened,
        "eligible_after_reingestion": len(eligible_story_updates(db)),
    }


def _failures(report: dict, max_unrelated: int) -> list[str]:
    reasons = []
    labels = report["labels"]
    if (
        max(
            labels["unrelated_links_assigned"],
            labels["unrelated_links_emitted_on_story"],
        )
        > max_unrelated
    ):
        reasons.append("Too many unrelated links or memberships.")
    if (
        not labels["related_links_expected"]
        == labels["related_links_assigned"]
        == labels["related_links_emitted"]
    ):
        reasons.append("Correct source links or memberships were lost.")
    if not all(case["primary_link_emitted"] for case in labels["cases"]):
        reasons.append("A primary link was lost.")
    if any(
        not link["same_story_as_duplicate"]
        for case in labels["cases"]
        for link in case["links"]
        if "duplicate_of_link" in link
    ):
        reasons.append("A duplicate of the competitor left its own story.")
    if any(
        link["same_story"] or link["emitted_on_story"]
        for case in labels["cases"]
        for link in case["links"]
        if link.get("explicit_unrelated")
    ):
        reasons.append("An explicitly highlighted unrelated link remained attached.")
    if any(not control["passes"] for control in report["release_controls"]):
        reasons.append("A real release control failed.")
    if report["replay"]["pending"] or any(
        control["replay"]["pending"] for control in report["release_controls"]
    ):
        reasons.append("Model processing left originals pending.")
    archive = report["archive"]
    if (
        archive["unchanged_publications_reopened"]
        or archive["eligible_after_reingestion"]
    ):
        reasons.append("Archived versions became eligible again.")
    return reasons


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path(".local/l68"))
    parser.add_argument("--config", type=Path, default=Path(".local/config.toml"))
    parser.add_argument(
        "--cases", type=int, nargs="+", help="Only these numbered review cases"
    )
    parser.add_argument(
        "--model-cache",
        type=Path,
        help="Reuse model answers for identical requests (see model_cache.py)",
    )
    parser.add_argument(
        "--diagnostics",
        action="store_true",
        help="Include private grouping identifiers and decisions in the report",
    )
    parser.add_argument(
        "--followup-review",
        type=Path,
        help="Private owner-labeled follow-up pair observations",
    )
    parser.add_argument(
        "--followup-publications",
        type=Path,
        help="Private captured publications missing from the original review",
    )
    parser.add_argument(
        "--followup-db",
        type=Path,
        help="Score follow-up pairs against a read-only rebuilt database",
    )
    parser.add_argument(
        "--check-followup",
        action="store_true",
        help="Exit unsuccessfully if a follow-up pair fails or is unassessed",
    )
    parser.add_argument(
        "--frozen-only",
        action="store_true",
        help="Score frozen links without inference",
    )
    parser.add_argument(
        "--release-only",
        action="store_true",
        help="Replay only the two release controls",
    )
    parser.add_argument(
        "--historical-db",
        type=Path,
        help="Rerender frozen versions from a read-only pilot database without inference",
    )
    parser.add_argument(
        "--save-db",
        type=Path,
        help="Copy the replayed review database here for a test export",
    )
    parser.add_argument(
        "--max-unrelated",
        type=int,
        help="Fail on more false links or memberships, missing positive links or failed controls",
    )
    args = parser.parse_args()
    if bool(args.followup_review) != bool(args.followup_publications):
        parser.error("Provide both follow-up review and publication files.")
    if (args.followup_db or args.check_followup) and not args.followup_review:
        parser.error("Follow-up database and checks require the follow-up files.")
    if args.followup_review and (args.frozen_only or args.release_only):
        parser.error("Follow-up pair checks require a replay or historical database.")
    if args.save_db and (
        args.save_db.exists()
        or args.frozen_only
        or args.release_only
        or args.historical_db
        or args.followup_db
    ):
        parser.error("--save-db needs a new file path and a review replay.")
    if args.max_unrelated is not None and (
        args.max_unrelated < 0
        or args.frozen_only
        or args.release_only
        or args.historical_db
        or args.followup_db
    ):
        parser.error("--max-unrelated needs a nonnegative limit and a review replay")
    if (
        sum(
            bool(mode)
            for mode in (
                args.frozen_only,
                args.release_only,
                args.historical_db,
                args.followup_db,
            )
        )
        > 1
    ):
        parser.error("Choose at most one replay mode.")
    started = monotonic()
    labels = _load(args.data, "labels")
    data = _load(args.data, "labeled-originals")
    releases = _load(args.data, "release-originals")["cases"]
    originals = {row["id"]: row for row in data["publications"]}
    followup = []
    if args.followup_review:
        try:
            followup = _load_followup(args.followup_review)
            originals.update(
                _load_extra_publications(args.followup_publications, originals)
            )
        except (OSError, UnicodeError, ValueError, TypeError) as error:
            parser.error(str(error))
        missing = {
            pair[key]
            for pair in followup
            for key in ("primary_publication_id", "publication_id")
            if pair[key] not in originals
        }
        if missing:
            parser.error(
                "The follow-up review refers to missing captured publications."
            )
    cases = [case for case in labels["cases"] if case["include_in_score"]]
    if args.cases:
        if unknown := set(args.cases) - {case["export_position"] for case in cases}:
            parser.error(f"Unknown or excluded review cases: {sorted(unknown)}")
        cases = [case for case in cases if case["export_position"] in args.cases]
    frozen = _frozen(cases, _load(args.data, "review-export"), originals)
    positions = {case["export_position"] for case in cases}
    report: dict = {
        "frozen_links": frozen,
        "frozen_version_checks": [
            {
                "case": version["export_position"],
                "version": version["exported_version"],
                "distinct_publications": version["distinct_publications"],
                "edited_publications": version["edited_publications"],
                "contributions": version["contributions"],
            }
            for version in labels["version_checks"]
            if version["export_position"] in positions
        ],
    }
    if args.followup_db:
        uri = args.followup_db.resolve().as_uri() + "?mode=ro"
        with closing(connect(uri, uri=True, autocommit=False)) as db:
            db.row_factory = Row
            report["followup"] = _evaluate_followup(db, followup)
    elif args.historical_db:
        config = load_config(args.config)
        uri = args.historical_db.resolve().as_uri() + "?mode=ro"
        with closing(connect(uri, uri=True, autocommit=False)) as db:
            db.row_factory = Row
            report["historical"] = _evaluate_historical(db, config, cases, originals)
            if followup:
                report["followup"] = _evaluate_followup(db, followup)
    elif not args.frozen_only:
        config = apply_folder_sources(load_config(args.config), args.config.parent)
        # Keep every usable original to measure false associations independently of selection.
        config = replace(config, criteria_mode="off")
        model = configured_model(config)
        if model is None or not model.settings.local:
            parser.error("Configure a loopback model for the private replay.")
        cache = with_cache(model, args.model_cache) if args.model_cache else None
        with TemporaryDirectory(prefix="gleanerd-l68-") as directory:
            location = Path(directory)
            if not args.release_only:
                ids = {
                    link["publication_id"] for case in cases for link in case["links"]
                }
                ids.update(
                    pair[key]
                    for pair in followup
                    for key in ("primary_publication_id", "publication_id")
                )
                publications = [originals[pid] for pid in sorted(ids)]
                sources = {row["id"]: Source(**row) for row in data["sources"]}
                with closing(open_database(location / "cases.sqlite3")) as db:
                    report["replay"] = _replay(
                        db,
                        config,
                        model,
                        publications,
                        sources,
                        label="Review cases",
                        diagnostics=args.diagnostics,
                    )
                    report["labels"] = _evaluate_cases(db, config, cases, originals)
                    if followup:
                        report["followup"] = _evaluate_followup(db, followup)
                    report["archive"] = _check_archive(db, publications)
                    if args.save_db:
                        with closing(connect(args.save_db)) as target:
                            db.backup(target)
            controls = []
            for index, case in enumerate(releases, 1):
                publications = case["publications"]
                sources = {
                    row["source_id"]: Source(
                        row["source_id"],
                        row["source_kind"],
                        row["source_native_identity"],
                    )
                    for row in publications
                }
                with closing(
                    open_database(location / f"release-{index}.sqlite3")
                ) as db:
                    result = _replay(
                        db,
                        config,
                        model,
                        publications,
                        sources,
                        label=case["id"],
                        diagnostics=args.diagnostics,
                    )
                    controls.append(
                        {
                            "release": case["id"],
                            "replay": result,
                            **_evaluate_release(db, config, case["expected"]),
                        }
                    )
            report["release_controls"] = controls
        if cache is not None:
            report.update(cache.stats())
    report["elapsed_seconds"] = round(monotonic() - started, 2)
    reasons = []
    if args.max_unrelated is not None:
        reasons = _failures(report, args.max_unrelated)
        if followup:
            reasons.extend(_followup_failures(report["followup"]))
    elif args.check_followup:
        reasons = _followup_failures(report["followup"])
    if args.max_unrelated is not None or args.check_followup:
        report["regression_failures"] = reasons
    print(json.dumps(report, indent=2))
    if reasons:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
