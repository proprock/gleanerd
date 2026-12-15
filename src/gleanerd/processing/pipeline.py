from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from sqlite3 import Connection
from time import monotonic
from typing import Literal
from uuid import uuid4

from gleanerd.config import (
    STORY_EXCERPT_LIMIT,
    ComparisonSettings,
    Config,
    source_processing,
)
from gleanerd.metrics import count, measure, observing_cycle, queue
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
    SHARED_OPENING_WORDS,
    group_exact_copies,
    labeled_announcement,
    literal_repeat,
    shared_opening,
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
    forwarded_story_member,
    get_publication,
    invalidate_for_highlight,
    latest_story_update,
    pending_publications,
    queue_snapshot,
    recent_story_roots,
    record_comparison_failure,
    record_processing_time,
    save_processing_result,
    story_for_publication,
    suppress_ignored_publications,
    telegram_channel_ids,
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
    groups = group_exact_copies(pending)
    shared: dict[tuple[str, str], CriterionEvaluation] | None = (
        {} if config.criteria_mode != "off" and config.source_criteria else None
    )
    for primary, *copies in groups:
        if not primary.publication.text.strip():
            if finish_blank(db, primary):
                processed += 1
            else:
                deferred += 1
            continue
        started = monotonic()
        story = _try_process(
            db, config, client, primary, now, copies=copies, shared=shared
        )
        if story is not None:
            record_processing_time(
                db, primary.id, primary.revision, round((monotonic() - started) * 1000)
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
                    record_grouping(
                        "exact_batch", publication_id=copy.id, story_id=story.id
                    )
            if saved:
                record_processing_time(db, copy.id, copy.revision, 0)
                processed += 1
            else:
                defer_publication(db, copy)
                deferred += 1
    if observing_cycle():
        queue("grouping", queue_snapshot(db, now))
    count("grouping", completed=processed, deferred=deferred)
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
    # A zero lookback compares nothing with earlier stories.
    history = config.comparison.lookback_hours > 0
    since = now - timedelta(hours=config.comparison.lookback_hours)
    forwarded = _forwarded_candidate(db, item, prior_story, since) if history else None
    exact_story = (
        forwarded.story
        if forwarded
        and literal_repeat(
            item.publication.text, forwarded.supporting_publication.publication.text
        )
        else _exact_history_story(db, item, prior_story, since)
        if history
        else None
    )
    if exact_story is not None:
        return _join_exact_story(db, config, client, group, exact_story, shared)

    limit = config.comparison.candidate_limit
    ranked = _retrieve_candidates(db, config, item, now) if history else []
    if forwarded:
        ranked = [
            forwarded,
            *(c for c in ranked if c.story.id != forwarded.story.id),
        ]
    ranked = _without_other_series_posts(db, item, ranked)
    candidates = _with_prior_story(db, prior_story, ranked[:limit])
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
    criterion_decision = _observe_criteria(db, config, client, group, shared)
    if criterion_decision == "ignore" and _suppress_ignored(
        db, config, group, prior_story, candidates
    ):
        return "suppressed"
    if comparing:
        existing_story, contribution = _compare(
            db, config, client, item, now, prior_story, permitted
        )
    else:
        existing_story = None
        contribution = "uncertain" if candidates else "original"

    story = _assign(db, config, client, item, existing_story, contribution)
    if story is None:
        return None
    record_grouping(
        "assigned", publication_id=item.id, story_id=story.id, contribution=contribution
    )
    _apply_late_highlight(db, config, criterion_decision, story.id)
    return story


def _exact_history_story(
    db: Connection,
    item: PendingPublication,
    prior_story: Story | None,
    since: datetime,
) -> Story | None:
    """Return the recent story whose first version the post repeats word for word."""
    text = item.publication.text
    if not text.strip():
        return None
    return next(
        (
            story
            for story, existing in recent_story_roots(db, since=since)
            if (prior_story is None or prior_story.id == story.id)
            and existing.revision == 1
            and literal_repeat(text, existing.publication.text)
        ),
        None,
    )


def _forwarded_candidate(
    db: Connection,
    item: PendingPublication,
    prior_story: Story | None,
    since: datetime,
) -> StoryCandidate | None:
    """Return the story holding the forwarded post or another forward of it."""
    reference = item.publication.forward_reference
    if not reference or prior_story is not None or item.revision != 1:
        return None
    member = forwarded_story_member(db, reference, since=since)
    if member is None:
        return None
    story = story_for_publication(db, member.id)
    if story is None or not story.description.strip():
        return None
    record_grouping("forwarded_story", publication_id=item.id, story_id=story.id)
    return StoryCandidate(story, member, MatchEvidence(links=(reference,)))


def _without_other_series_posts(
    db: Connection, item: PendingPublication, ranked: list[StoryCandidate]
) -> list[StoryCandidate]:
    """Drop stories whose first report is another post of the same channel.

    Posts of one Telegram channel that share no opening words are a series,
    several angles of one theme or a roundup, not repeats of one event.
    """
    incoming = item.publication
    if incoming.source_id not in telegram_channel_ids(db):
        return ranked
    kept = []
    for candidate in ranked:
        other = candidate.supporting_publication.publication
        if (
            other.source_id == incoming.source_id
            and not incoming.forward_reference
            and not other.forward_reference
            and shared_opening(incoming.text, other.text) < SHARED_OPENING_WORDS
        ):
            record_grouping(
                "same_channel_split",
                publication_id=item.id,
                story_id=candidate.story.id,
            )
            continue
        kept.append(candidate)
    return kept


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
    decision = _observe_criteria(db, config, client, group, shared)
    if not save_processing_result(
        db,
        item,
        story,
        contribution="repeat",
        expected_story_update=story.update_number,
    ):
        return None
    _apply_late_highlight(db, config, decision, story.id)
    return story


def _retrieve_candidates(
    db: Connection, config: Config, item: PendingPublication, now: datetime
) -> list[StoryCandidate]:
    """Return ranked lexical candidates; callers submit only the configured limit."""
    settings = config.comparison
    ranked = find_candidates(db, item.publication, now=now, settings=settings)
    _report_retrieval(db, item, now, settings, ranked)
    return ranked


def _report_retrieval(
    db: Connection,
    item: PendingPublication,
    now: datetime,
    settings: ComparisonSettings,
    ranked: list[StoryCandidate],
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
        limit=settings.candidate_limit,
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
) -> list[StoryCandidate]:
    """Put a revised publication's current story first, compared by its first version."""
    if not (
        prior_story
        and (first := first_story_update(db, prior_story.id))
        and first.excerpt.strip()
        and (support := get_publication(db, first.publication_id))
    ):
        return candidates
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
    ]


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
    permitted: list[StoryCandidate],
) -> tuple[Story | None, str]:
    """Return the matched story and contribution."""
    fast_match = None
    if prior_story is None and item.revision == 1:
        fast_match = _evidenced_repeat(db, config, client, item, permitted)
    if fast_match:
        record_grouping(
            "evidenced_repeat", publication_id=item.id, story_id=fast_match.story.id
        )
        return fast_match.story, "repeat"
    try:
        with observe_model("model_comparison"):
            decision = compare_publication(
                db, config, client, item, now=now, candidates=permitted
            )
    except ModelError as error:
        record_grouping(
            "model_error", publication_id=item.id, error=type(error).__name__
        )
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
        return prior_story, "comparison_fallback"
    if not decision.story_id:
        return None, decision.label
    match = next(
        candidate for candidate in permitted if candidate.story.id == decision.story_id
    )
    return match.story, decision.label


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
    if config.criteria_mode == "apply" and decision == "highlight":
        invalidate_for_highlight(db, story_id)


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
    count("early_criteria", groups=1, highlighted_groups=int(highlighted))
    if highlighted:
        return "highlight"
    return "ignore" if proposed_skip else "normal"
