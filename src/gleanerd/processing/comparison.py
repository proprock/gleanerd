from collections.abc import Sequence
from datetime import datetime
from sqlite3 import Connection

from gleanerd.config import Config, source_processing
from gleanerd.model import MAX_CANDIDATES, ModelClient, ModelDecision, ModelSource
from gleanerd.processing.candidates import StoryCandidate, find_candidates
from gleanerd.storage import (
    PendingPublication,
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
    for candidate in candidates:
        source = model_source(config, candidate.supporting_publication)
        if not client.allows(source.permission):
            continue
        key = candidate.story.id
        sources[key] = source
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
        if len(sources) >= MAX_CANDIDATES:
            break
    return client.compare(
        model_source(config, item), sources, shown=shown, current=current
    )
