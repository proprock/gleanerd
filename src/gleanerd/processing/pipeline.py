from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from sqlite3 import Connection
from typing import Literal
from uuid import uuid4

from gleanerd.config import Config
from gleanerd.metrics import count, measure, observing_cycle
from gleanerd.model import ModelClient, ModelError, observe_model
from gleanerd.processing.candidates import (
    MatchEvidence,
    StoryCandidate,
    find_candidates,
)
from gleanerd.processing.comparison import compare_publication, model_source
from gleanerd.processing.criteria import active_criteria_keys, evaluate_criteria
from gleanerd.processing.repeats import comparison_key, group_exact_copies
from gleanerd.storage import (
    CriterionEvaluation,
    PendingPublication,
    Story,
    defer_publication,
    get_publication,
    invalidate_story_selection,
    latest_story_update,
    pending_publications,
    recent_story_publications,
    reopen_ignored_publications,
    save_processing_result,
    story_for_publication,
    suppress_ignored_publications,
)


@dataclass(frozen=True)
class ProcessingResult:
    processed: int = 0
    deferred: int = 0


def process_batch(
    db: Connection,
    config: Config,
    client: ModelClient,
    *,
    now: datetime,
    limit: int,
) -> ProcessingResult:
    """Assign a bounded pending batch to stories without keeping model I/O in SQLite transactions."""
    processed = deferred = 0
    if reopened := reopen_ignored_publications(
        db, active_criteria_keys(config, client)
    ):
        count("early_criteria", reopened=reopened)
    pending = pending_publications(db, limit=limit)
    with measure("exact_copy_batch"):
        groups = group_exact_copies(pending)
    count("exact_copy_batch", checked=len(pending), matches=len(pending) - len(groups))
    if observing_cycle():
        for item in pending:
            _count_forward_difference(db, item)

    shared: dict[tuple[str, str], CriterionEvaluation] | None = (
        {} if config.criteria_mode != "off" and config.source_criteria else None
    )
    for primary, *copies in groups:
        story = _try_process(
            db, config, client, primary, now, copies=copies, shared=shared
        )
        if story == "suppressed":
            processed += 1 + len(copies)
            continue
        if story is None:
            for item in (primary, *copies):
                defer_publication(db, item)
            deferred += 1 + len(copies)
            continue
        processed += 1
        for copy in copies:
            prior = story_for_publication(db, copy.id)
            if prior and prior.id != story.id:
                saved = _try_process(db, config, client, copy, now) is not None
            else:
                saved = save_processing_result(
                    db,
                    copy,
                    story,
                    contribution="repeat",
                    expected_story_update=story.update_number,
                )
                if saved:
                    _count_exact_link("exact_copy_batch", copy)
            if saved:
                processed += 1
            else:
                defer_publication(db, copy)
                deferred += 1
    return ProcessingResult(processed, deferred)


def _try_process(
    db: Connection,
    config: Config,
    client: ModelClient,
    item: PendingPublication,
    now: datetime,
    *,
    copies: list[PendingPublication] | None = None,
    shared: dict[tuple[str, str], CriterionEvaluation] | None = None,
) -> Story | Literal["suppressed"] | None:
    try:
        return _process_publication(db, config, client, item, now, copies or [], shared)
    except ModelError:
        return None


def _process_publication(
    db: Connection,
    config: Config,
    client: ModelClient,
    item: PendingPublication,
    now: datetime,
    copies: list[PendingPublication],
    shared: dict[tuple[str, str], CriterionEvaluation] | None,
) -> Story | Literal["suppressed"] | None:
    prior_story = story_for_publication(db, item.id)
    key = comparison_key(item.publication.text)
    if key:
        since = now - timedelta(hours=config.comparison.lookback_hours)
        with measure("exact_copy_history"):
            exact_story = next(
                (
                    story
                    for story, existing in recent_story_publications(db, since=since)
                    if (prior_story is None or prior_story.id == story.id)
                    and comparison_key(existing.publication.text) == key
                ),
                None,
            )
        count("exact_copy_history", checked=1)
        if exact_story is not None:
            decision = (
                _observe_criteria(
                    db, config, client, [item, *copies], shared, comparing=False
                )
                if shared is not None
                else "normal"
            )
            count("exact_copy_history", matches=1)
            if save_processing_result(
                db,
                item,
                exact_story,
                contribution="repeat",
                expected_story_update=exact_story.update_number,
            ):
                _count_exact_link("exact_copy_history", item)
                if config.criteria_mode == "apply" and decision == "highlight":
                    invalidate_story_selection(db, exact_story.id)
                return exact_story
            return None

    existing_story = None
    supporting = prior_support = None
    contribution = "original"
    with measure("candidate_retrieval"):
        candidates = find_candidates(
            db, item.publication, now=now, settings=config.comparison
        )
    count("candidate_retrieval", candidates=len(candidates))
    if (
        prior_story
        and (latest := latest_story_update(db, prior_story.id))
        and (support := get_publication(db, latest.publication_id))
    ):
        prior_support = support
        snapshot = replace(
            support, publication=replace(support.publication, text=latest.excerpt)
        )
        candidates = [
            StoryCandidate(prior_story, snapshot, MatchEvidence()),
            *(
                candidate
                for candidate in candidates
                if candidate.story.id != prior_story.id
            ),
        ]
    permitted = [
        candidate
        for candidate in candidates
        if client.allows(
            model_source(config, candidate.supporting_publication).permission
        )
    ]
    comparing = bool(permitted) and client.allows(model_source(config, item).permission)
    group = [item, *copies]
    criterion_decision = (
        _observe_criteria(db, config, client, group, shared, comparing=comparing)
        if shared is not None
        else "normal"
    )
    if (
        config.criteria_mode == "apply"
        and criterion_decision == "ignore"
        and not candidates
        and all(member.revision == 1 for member in group)
        and suppress_ignored_publications(db, group)
    ):
        count("early_criteria", suppressed=len(group))
        return "suppressed"
    if comparing:
        with observe_model("model_comparison"):
            decision = compare_publication(
                db, config, client, item, now=now, candidates=permitted
            )
        contribution = decision.label
        if decision.story_id:
            match = next(
                candidate
                for candidate in permitted
                if candidate.story.id == decision.story_id
            )
            existing_story = match.story
            supporting = match.supporting_publication
            if prior_support is not None and prior_support.id == supporting.id:
                supporting = prior_support
    elif candidates:
        contribution = "uncertain"

    excerpt = item.publication.text.strip()[:1200]
    story = (
        Story(uuid4().hex, excerpt, "", 0.0, 1)
        if existing_story is None
        else existing_story
    )
    if contribution in {"update", "correction"}:
        story = replace(
            story, description=excerpt, update_number=story.update_number + 1
        )
    if save_processing_result(
        db,
        item,
        story,
        contribution=contribution,
        record_update=contribution != "repeat",
        expected_story_update=existing_story.update_number if existing_story else None,
    ):
        if config.criteria_mode == "apply" and criterion_decision == "highlight":
            invalidate_story_selection(db, story.id)
        if (
            contribution == "repeat"
            and supporting is not None
            and observing_cycle()
            and key != comparison_key(supporting.publication.text)
        ):
            count("model_comparison", repeats_with_changed_text=1)
        return story
    return None


def _observe_criteria(
    db: Connection,
    config: Config,
    client: ModelClient,
    group: list[PendingPublication],
    shared: dict[tuple[str, str], CriterionEvaluation],
    *,
    comparing: bool,
) -> Literal["highlight", "ignore", "normal"]:
    if not any(item.publication.source_id in config.source_criteria for item in group):
        return "normal"
    with measure("early_criteria"):
        decisions = [
            result.decision
            if (result := evaluate_criteria(db, config, client, item, shared=shared))
            else "normal"
            for item in group
        ]
    proposed_skip = all(decision == "ignore" for decision in decisions)
    highlighted = "highlight" in decisions
    count(
        "early_criteria",
        groups=1,
        highlighted_groups=int(highlighted),
        proposed_skips=int(proposed_skip),
        potential_comparison_skips=int(proposed_skip and comparing),
    )
    if highlighted:
        return "highlight"
    return "ignore" if proposed_skip else "normal"


def _count_exact_link(stage: str, item: PendingPublication) -> None:
    if item.publication.forward_reference:
        count(stage, linked_with_forward=1)
    else:
        count(stage, linked_without_forward=1)


def _count_forward_difference(db: Connection, item: PendingPublication) -> None:
    ref = item.publication.forward_reference
    if not ref:
        return
    prefix, _, post_id = ref.rpartition("/")
    canonical_prefix, _, channel_id = prefix.rpartition("/")
    if canonical_prefix != "https://t.me/c":
        return
    original = db.execute(
        """
        SELECT publications.text
        FROM sources
        JOIN publications ON publications.source_id = sources.id
        WHERE sources.kind = 'telegram' AND sources.native_identity = ?
          AND publications.native_id = ?
        """,
        (channel_id, post_id),
    ).fetchone()
    if original is not None and comparison_key(original[0]) != comparison_key(
        item.publication.text
    ):
        count("grouping", forwards_with_changed_text=1)
