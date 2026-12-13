from collections.abc import Sequence
from datetime import datetime
from sqlite3 import Connection

from gleanerd.config import STORY_EXCERPT_LIMIT, Config, source_processing
from gleanerd.metrics import detail
from gleanerd.model import (
    MAX_CANDIDATES,
    SOURCE_TEXT_LIMIT,
    ModelClient,
    ModelDecision,
    ModelSource,
)
from gleanerd.processing.candidates import StoryCandidate, find_candidates
from gleanerd.storage import (
    PendingPublication,
    comparison_failures,
    first_story_update,
    latest_story_update,
    shown_story_updates,
)


def model_source(config: Config, item: PendingPublication) -> ModelSource:
    return ModelSource(
        item.id,
        item.publication.text,
        source_processing(config, item.publication.source_id),
    )


def compare_publication(
    db: Connection,
    config: Config,
    client: ModelClient,
    item: PendingPublication,
    *,
    now: datetime,
    candidates: Sequence[StoryCandidate] | None = None,
) -> ModelDecision:
    if candidates is None:
        candidates = find_candidates(
            db, item.publication, now=now, settings=config.comparison
        )
    sources = {}
    shown = {}
    current = {}
    first_reports = {}
    for candidate in candidates:
        source = model_source(config, candidate.supporting_publication)
        if not client.allows(source.permission):
            continue
        key = candidate.story.id
        sources[key] = source
        if (
            candidate.story.update_number > 1
            and (first := first_story_update(db, key))
            and first.excerpt.strip()
        ):
            permission = source_processing(config, first.source_id)
            if client.allows(permission):
                first_reports[key] = ModelSource(
                    first.publication_id, first.excerpt, permission
                )
        if latest := latest_story_update(db, key):
            latest_source = ModelSource(
                latest.publication_id,
                latest.excerpt,
                source_processing(config, latest.source_id),
            )
            if client.allows(latest_source.permission):
                current[key] = latest_source
        history = [
            ModelSource(
                update.publication_id,
                update.excerpt,
                source_processing(config, update.source_id),
            )
            for update in shown_story_updates(db, key, limit=3)
        ]
        shown[key] = [entry for entry in history if client.allows(entry.permission)]
        # Only a first revision can safely supply the longer current text.
        # Budget allocation may omit part of a prefix, so keep its separate slot.
        if (
            (excerpt := current.get(key)) is not None
            and not client.settings.bounded_comparison
            and candidate.supporting_publication.revision == 1
            and excerpt.id == source.id
            and len(excerpt.text) == STORY_EXCERPT_LIMIT
            and len(source.text) > STORY_EXCERPT_LIMIT
            and source.text[:SOURCE_TEXT_LIMIT].startswith(excerpt.text)
        ):
            current[key] = source
            shown[key] = [entry for entry in shown[key] if entry != excerpt]
            detail("model_comparison", shared_prefix_chars=len(excerpt.text))
        if len(sources) >= MAX_CANDIDATES:
            break
    return client.compare(
        model_source(config, item),
        sources,
        shown=shown,
        current=current,
        first_reports=first_reports,
        publication_aliases=comparison_failures(db, item) > 0,
    )
