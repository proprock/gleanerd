from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from sqlite3 import Connection
from typing import Literal
from uuid import uuid4

from gleanerd.config import (
    STORY_EXCERPT_LIMIT,
    ComparisonSettings,
    Config,
    source_processing,
)
from gleanerd.metrics import count, detail, measure, observing_cycle, queue_details
from gleanerd.model import (
    ModelClient,
    ModelError,
    ModelInputError,
    ModelResponseError,
    ModelTimeout,
    observe_model,
)
from gleanerd.processing.candidates import (
    MatchEvidence,
    StoryCandidate,
    find_candidates,
)
from gleanerd.processing.comparison import (
    compare_publication,
    model_source,
)
from gleanerd.processing.criteria import evaluate_criteria
from gleanerd.processing.diagnostics import observing_grouping, record_grouping
from gleanerd.processing.repeats import (
    comparison_key,
    group_exact_copies,
    labeled_announcement,
)
from gleanerd.storage import (
    CriterionEvaluation,
    PendingPublication,
    Story,
    StoryUpdate,
    defer_publication,
    finish_blank,
    first_story_update,
    flush_albums,
    get_publication,
    invalidate_for_highlight,
    is_retry,
    latest_story_update,
    pending_publications,
    queue_snapshot,
    recent_story_roots,
    record_comparison_failure,
    save_processing_result,
    story_for_publication,
    suppress_ignored_publications,
)

_COMPARISON_FAILURE_LIMIT = 3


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
    flush_albums(db, now)
    pending = pending_publications(db, limit=limit)
    with measure("exact_copy_batch"):
        groups = group_exact_copies(pending)
    count("exact_copy_batch", checked=len(pending), matches=len(pending) - len(groups))
    if observing_cycle():
        queue_details("grouping", queue_snapshot(db, now), attempts=len(pending))
        for item in pending:
            _count_forward_difference(db, item)

    shared: dict[tuple[str, str], CriterionEvaluation] | None = (
        {} if config.criteria_mode != "off" and config.source_criteria else None
    )
    for primary, *copies in groups:
        if not primary.publication.text.strip():
            if finish_blank(db, primary):
                detail("grouping", skipped_blank=1)
                processed += 1
            else:
                deferred += 1
            continue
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
                    record_grouping(
                        "exact_batch", publication_id=copy.id, story_id=story.id
                    )
            if saved:
                processed += 1
            else:
                defer_publication(db, copy)
                deferred += 1
    if observing_cycle():
        queue_details("grouping", queue_snapshot(db, now))
        detail("grouping", completed=processed)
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
    if prior_story and not prior_story.description.strip():
        # A story assigned before the first usable caption cannot be compared.
        prior_story = None
    group = [item, *copies]
    key = comparison_key(item.publication.text)
    exact_story = _exact_history_story(db, config, item, prior_story, key, now)
    if exact_story is not None:
        return _join_exact_story(db, config, client, group, exact_story, shared)

    limit = config.comparison.candidate_limit
    ranked = _retrieve_candidates(db, config, item, now)
    candidates, prior_support = _with_prior_story(db, prior_story, ranked[:limit])
    permitted = [
        candidate
        for candidate in candidates
        if client.allows(
            model_source(config, candidate.supporting_publication).permission
        )
    ][:limit]
    record_grouping(
        "submitted_candidates",
        publication_id=item.id,
        publication_ids=[
            candidate.supporting_publication.id for candidate in permitted
        ],
    )
    comparing = bool(permitted) and client.allows(model_source(config, item).permission)
    detail(
        "grouping", **{f"authorized_{min(5, len(permitted)) if comparing else 0}": 1}
    )
    criterion_decision = _observe_criteria(
        db, config, client, group, shared, comparing=comparing
    )
    if criterion_decision == "ignore" and _suppress_ignored(
        db, config, group, prior_story, candidates
    ):
        return "suppressed"
    if comparing:
        existing_story, contribution, supporting = _compare(
            db, config, client, item, now, prior_story, prior_support, permitted
        )
    else:
        detail("grouping", comparison_bypassed=1)
        existing_story, supporting = None, None
        contribution = "uncertain" if candidates else "original"

    story = _assign(db, config, client, item, existing_story, contribution)
    if story is None:
        return None
    record_grouping(
        "assigned", publication_id=item.id, story_id=story.id, contribution=contribution
    )
    if contribution == "comparison_fallback":
        detail("grouping", comparison_fallback=1)
    _apply_late_highlight(db, config, criterion_decision, story.id)
    if (
        contribution == "repeat"
        and supporting is not None
        and observing_cycle()
        and key != comparison_key(supporting.publication.text)
    ):
        count("model_comparison", repeats_with_changed_text=1)
    return story


def _exact_history_story(
    db: Connection,
    config: Config,
    item: PendingPublication,
    prior_story: Story | None,
    key: str,
    now: datetime,
) -> Story | None:
    """Return the recent story whose first version has the same comparison text."""
    if not key:
        return None
    since = now - timedelta(hours=config.comparison.lookback_hours)
    with measure("exact_copy_history"):
        exact_story = next(
            (
                story
                for story, existing in recent_story_roots(db, since=since)
                if (prior_story is None or prior_story.id == story.id)
                and existing.revision == 1
                and comparison_key(existing.publication.text) == key
            ),
            None,
        )
    count("exact_copy_history", checked=1)
    return exact_story


def _join_exact_story(
    db: Connection,
    config: Config,
    client: ModelClient,
    group: list[PendingPublication],
    story: Story,
    shared: dict[tuple[str, str], CriterionEvaluation] | None,
) -> Story | None:
    item = group[0]
    record_grouping("exact_history", publication_id=item.id, story_id=story.id)
    decision = _observe_criteria(db, config, client, group, shared, comparing=False)
    count("exact_copy_history", matches=1)
    if not save_processing_result(
        db,
        item,
        story,
        contribution="repeat",
        expected_story_update=story.update_number,
    ):
        return None
    _count_exact_link("exact_copy_history", item)
    _apply_late_highlight(db, config, decision, story.id)
    return story


def _retrieve_candidates(
    db: Connection, config: Config, item: PendingPublication, now: datetime
) -> list[StoryCandidate]:
    """Return ranked lexical candidates; callers submit only the configured limit."""
    settings = config.comparison
    limit = settings.candidate_limit
    if observing_cycle() and limit < 5:
        # Metrics report candidates that fall just outside the configured limit.
        settings = replace(settings, candidate_limit=5)
    with measure("candidate_retrieval"):
        ranked = find_candidates(db, item.publication, now=now, settings=settings)
    _report_retrieval(db, item, now, settings, ranked, limit)
    return ranked


def _report_retrieval(
    db: Connection,
    item: PendingPublication,
    now: datetime,
    settings: ComparisonSettings,
    ranked: list[StoryCandidate],
    limit: int,
) -> None:
    if observing_grouping() and settings.candidate_limit < 5:
        extended = find_candidates(
            db, item.publication, now=now, settings=replace(settings, candidate_limit=5)
        )
        record_grouping(
            "extended_candidates",
            publication_id=item.id,
            candidates=_candidate_scores(extended),
        )
    record_grouping(
        "candidates",
        publication_id=item.id,
        candidates=_candidate_scores(ranked),
        limit=limit,
    )
    if outside := ranked[limit:]:
        detail(
            "grouping",
            outside_limit=len(outside),
            outside_groups=1,
            outside_identifier_groups=int(any(c.evidence.identifiers for c in outside)),
            outside_link_groups=int(any(c.evidence.links for c in outside)),
            outside_name_date_groups=int(
                any(c.evidence.names and c.evidence.dates for c in outside)
            ),
        )
    candidates = ranked[:limit]
    count("candidate_retrieval", candidates=len(candidates))
    if observing_cycle():
        detail("grouping", **{f"retrieved_{min(5, len(candidates))}": 1})
        for candidate in candidates:
            e = candidate.evidence
            detail(
                "grouping",
                evidence_link=int(bool(e.links)),
                evidence_identifier=int(bool(e.identifiers)),
                evidence_name_date=int(bool(e.names and e.dates)),
                evidence_words_only=int(not e.has_event_anchor),
            )


def _candidate_scores(candidates: list[StoryCandidate]) -> list[dict[str, object]]:
    return [
        {
            "story_id": candidate.story.id,
            "publication_id": candidate.supporting_publication.id,
            "score": candidate.evidence.score,
        }
        for candidate in candidates
    ]


def _with_prior_story(
    db: Connection, prior_story: Story | None, candidates: list[StoryCandidate]
) -> tuple[list[StoryCandidate], PendingPublication | None]:
    """Put a revised publication's current story first, compared by its first version."""
    if not (
        prior_story
        and (first := first_story_update(db, prior_story.id))
        and first.excerpt.strip()
        and (support := get_publication(db, first.publication_id))
    ):
        return candidates, None
    snapshot = replace(
        support, publication=replace(support.publication, text=first.excerpt)
    )
    return [
        StoryCandidate(prior_story, snapshot, MatchEvidence()),
        *(
            candidate
            for candidate in candidates
            if candidate.story.id != prior_story.id
        ),
    ], support


def _suppress_ignored(
    db: Connection,
    config: Config,
    group: list[PendingPublication],
    prior_story: Story | None,
    candidates: list[StoryCandidate],
) -> bool:
    """Suppress an ignored group only when no story could be affected."""
    safe = not prior_story and all(
        member.revision == 1 and not member.publication.forward_reference
        for member in group
    )
    kind = "protected" if candidates or not safe else "empty"
    detail("early_criteria", **{f"ignore_{kind}": 1})
    if (
        config.criteria_mode == "apply"
        and safe
        and not candidates
        and suppress_ignored_publications(db, group)
    ):
        count("early_criteria", suppressed=len(group))
        return True
    return False


def _compare(
    db: Connection,
    config: Config,
    client: ModelClient,
    item: PendingPublication,
    now: datetime,
    prior_story: Story | None,
    prior_support: PendingPublication | None,
    permitted: list[StoryCandidate],
) -> tuple[Story | None, str, PendingPublication | None]:
    """Return the matched story, contribution and supporting publication."""
    with measure("evidenced_repeat"):
        fast_match = None
        if prior_story is None and item.revision == 1:
            fast_match = _evidenced_repeat(db, config, client, item, permitted)
        count("evidenced_repeat", **{"bypassed" if fast_match else "fallback": 1})
    if fast_match:
        record_grouping(
            "evidenced_repeat", publication_id=item.id, story_id=fast_match.story.id
        )
        return fast_match.story, "repeat", None
    try:
        with observe_model("model_comparison"):
            decision = compare_publication(
                db, config, client, item, now=now, candidates=permitted
            )
    except ModelError as error:
        _report_comparison_failure(db, item, error, permitted)
        if isinstance(error, ModelTimeout):
            reason = "timeout"
        elif isinstance(error, ModelResponseError) and not isinstance(
            error, ModelInputError
        ):
            reason = error.reason or "invalid_response"
        else:
            raise
        if record_comparison_failure(db, item, reason) < _COMPARISON_FAILURE_LIMIT:
            raise
        return prior_story, "comparison_fallback", None
    if not decision.story_id:
        return None, decision.label, None
    match = next(
        candidate for candidate in permitted if candidate.story.id == decision.story_id
    )
    supporting = match.supporting_publication
    if prior_support is not None and prior_support.id == supporting.id:
        supporting = prior_support
    return match.story, decision.label, supporting


def _report_comparison_failure(
    db: Connection,
    item: PendingPublication,
    error: ModelError,
    permitted: list[StoryCandidate],
) -> None:
    record_grouping("model_error", publication_id=item.id, error=type(error).__name__)
    if observing_cycle():
        kind = "retry" if is_retry(db, item.id) else "fresh"
        detail(
            "model_comparison",
            **{
                f"failed_{kind}": 1,
                f"failed_candidates_{min(5, len(permitted))}": 1,
            },
        )


def _assign(
    db: Connection,
    config: Config,
    client: ModelClient,
    item: PendingPublication,
    existing_story: Story | None,
    contribution: str,
) -> Story | None:
    """Save the publication as a repeat or a new story version with its announcement."""
    excerpt = item.publication.text.strip()[:STORY_EXCERPT_LIMIT]
    if existing_story is None:
        story = Story(uuid4().hex, excerpt, "", 0.0, 1)
    elif contribution == "repeat":
        story = existing_story
    else:
        story = replace(
            existing_story,
            description=excerpt,
            update_number=existing_story.update_number + 1,
        )
    announcement = None
    if contribution != "repeat":
        # Imported lazily to keep the digest's repeat helpers independent.
        from gleanerd.digest import prepare_announcement

        update = StoryUpdate(
            story.id,
            story.update_number,
            item.id,
            excerpt,
            contribution,
            item.publication.source_id,
        )
        announcement = prepare_announcement(config, client, update)
    if not save_processing_result(
        db,
        item,
        story,
        contribution=contribution,
        record_update=contribution != "repeat",
        announcement=announcement,
        expected_story_update=existing_story.update_number if existing_story else None,
    ):
        return None
    return story


def _apply_late_highlight(
    db: Connection, config: Config, decision: str, story_id: str
) -> None:
    if (
        config.criteria_mode == "apply"
        and decision == "highlight"
        and invalidate_for_highlight(db, story_id)
    ):
        detail("grouping", late_highlights=1)


def _evidenced_repeat(
    db: Connection,
    config: Config,
    client: ModelClient,
    incoming: PendingPublication,
    candidates: list[StoryCandidate],
) -> StoryCandidate | None:
    claims = labeled_announcement(incoming.publication.text)
    if not claims:
        return None
    matched = None
    for candidate in candidates:
        evidence = candidate.evidence
        if not (
            evidence.identifiers
            or any(url in claims[0].split() for url in evidence.links)
        ):
            continue
        if (
            labeled_announcement(candidate.supporting_publication.publication.text)
            != claims
        ):
            continue
        latest = latest_story_update(db, candidate.story.id)
        if not latest or not client.allows(source_processing(config, latest.source_id)):
            return None
        # A previous repeat or a truncated excerpt cannot establish the latest facts.
        original = get_publication(db, latest.publication_id)
        if (
            matched is not None
            or not original
            or original.publication.text.strip() != latest.excerpt
            or labeled_announcement(latest.excerpt) != claims
        ):
            return None
        matched = candidate
    return matched


def _observe_criteria(
    db: Connection,
    config: Config,
    client: ModelClient,
    group: list[PendingPublication],
    shared: dict[tuple[str, str], CriterionEvaluation] | None,
    *,
    comparing: bool,
) -> Literal["highlight", "ignore", "normal"]:
    if shared is None or not any(
        item.publication.source_id in config.source_criteria for item in group
    ):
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
