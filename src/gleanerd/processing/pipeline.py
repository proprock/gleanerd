from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from sqlite3 import Connection
from uuid import uuid4

from gleanerd.config import Config
from gleanerd.model import ModelClient, ModelError
from gleanerd.processing.candidates import (
    MatchEvidence,
    StoryCandidate,
    find_candidates,
)
from gleanerd.processing.comparison import compare_publication, model_source
from gleanerd.processing.repeats import comparison_key, group_exact_copies
from gleanerd.storage import (
    PendingPublication,
    Story,
    get_publication,
    latest_story_update,
    pending_publications,
    recent_story_publications,
    save_processing_result,
    story_for_publication,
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
    for primary, *copies in group_exact_copies(pending_publications(db, limit=limit)):
        try:
            story = _process_publication(db, config, client, primary, now)
        except ModelError:
            deferred += 1 + len(copies)
            continue
        if story is None:
            deferred += 1 + len(copies)
            continue
        processed += 1
        for copy in copies:
            if save_processing_result(
                db,
                copy,
                story,
                contribution="repeat",
                expected_story_update=story.update_number,
            ):
                processed += 1
            else:
                deferred += 1
    return ProcessingResult(processed, deferred)


def _process_publication(
    db: Connection,
    config: Config,
    client: ModelClient,
    item: PendingPublication,
    now: datetime,
) -> Story | None:
    prior_story = story_for_publication(db, item.id)
    key = comparison_key(item.publication.text)
    if key:
        since = now - timedelta(hours=config.comparison.lookback_hours)
        for story, existing in recent_story_publications(db, since=since):
            if prior_story is not None and prior_story.id != story.id:
                continue
            if comparison_key(existing.publication.text) == key:
                if save_processing_result(
                    db,
                    item,
                    story,
                    contribution="repeat",
                    expected_story_update=story.update_number,
                ):
                    return story
                return None

    existing_story = None
    contribution = "original"
    candidates = find_candidates(
        db, item.publication, now=now, settings=config.comparison
    )
    if (
        prior_story
        and (latest := latest_story_update(db, prior_story.id))
        and (support := get_publication(db, latest.publication_id))
    ):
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
    if permitted and client.allows(model_source(config, item).permission):
        decision = compare_publication(
            db, config, client, item, now=now, candidates=permitted
        )
        contribution = decision.label
        if decision.story_id:
            existing_story = next(
                candidate.story
                for candidate in permitted
                if candidate.story.id == decision.story_id
            )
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
        return story
    return None
