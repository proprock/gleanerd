from datetime import datetime
from sqlite3 import Connection

from gleanerd.config import Config, source_processing
from gleanerd.model import MAX_CANDIDATES, ModelClient, ModelDecision, ModelSource
from gleanerd.processing.candidates import find_candidates
from gleanerd.storage import PendingPublication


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
) -> ModelDecision:
    candidates = {}
    for candidate in find_candidates(
        db, item.publication, now=now, settings=config.comparison
    ):
        source = model_source(config, candidate.supporting_publication)
        if client.allows(source.permission):
            candidates[candidate.story.id] = source
        if len(candidates) >= MAX_CANDIDATES:
            break
    return client.compare(model_source(config, item), candidates)
