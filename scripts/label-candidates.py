"""List recent story versions whose topic a second method decides differently (L117).

The assistant reviews the report before a labeling questionnaire: it decides
obvious cases itself and publishes the rest as questions. For each recent,
unlabeled story version chosen by the model, a second decision is computed:

- an embedding decision gets a chat request with every topic of its folder;
- a chat decision gets the closest topic by embedding;
- an ignore decision gets the topic choice without ignore criteria.

Only disagreements are reported, with the owner's latest reaction on the
delivered post where there is one. Ignore answers include the recorded
matched criteria, if any, and criterion-specific answer options. Run it on a
database copy: the topic ranker caches example vectors in the database it reads.

Usage: uv run python scripts/label-candidates.py DB [--scan N] > candidates.json
"""

import argparse
import json
import sys
from contextlib import closing
from pathlib import Path
from sqlite3 import Connection

from gleanerd.config import Config, load_config, source_folder, source_processing
from gleanerd.diagnostics import log
from gleanerd.export.channels import apply_topic_channels
from gleanerd.export.labeling import (
    IGNORE,
    answer_options,
    criterion_options,
    decision_path,
)
from gleanerd.model import ModelClient, ModelError, ModelSource, configured_model
from gleanerd.preferences import (
    _EMBEDDING_PREFIX,
    _choose_topic,
    _TopicRanker,
    _uncertain_topic,
    load_profile,
)
from gleanerd.signatures import Signatures
from gleanerd.sources.telegram_folders import apply_folder_sources
from gleanerd.storage import (
    first_story_update,
    get_publication,
    open_database,
    topic_example_vectors,
)


def _recent_versions(db: Connection, scan: int) -> list[dict]:
    """Newest selected story versions without a label or an open question."""
    rows = db.execute(
        """
        SELECT s.story_id, s.update_number AS number, s.reason,
               coalesce(nullif(stories.topic, ''), '') AS topic,
               u.publication_id, u.excerpt
        FROM story_selections s
        JOIN stories ON stories.id = s.story_id
        JOIN story_updates u ON u.story_id = s.story_id AND u.number = s.update_number
        JOIN publications p ON p.id = u.publication_id
        WHERE NOT EXISTS (
            SELECT 1 FROM labels l
            WHERE l.story_id = s.story_id AND l.number = s.update_number
        ) AND NOT EXISTS (
            SELECT 1 FROM label_questions q
            WHERE q.story_id = s.story_id AND q.number = s.update_number
              AND (q.outcome IS NULL OR q.outcome <> 'returned')
        )
        ORDER BY p.retrieved_at DESC, s.story_id
        LIMIT ?
        """,
        (scan,),
    )
    return [dict(row) for row in rows]


def _returned(db: Connection, story_id: str, number: int) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM label_questions WHERE story_id = ? AND number = ?"
            " AND outcome = 'returned'",
            (story_id, number),
        ).fetchone()
        is not None
    )


def _owner_reaction(db: Connection, story_id: str, number: int) -> str | None:
    row = db.execute(
        """
        SELECT o.reaction FROM telegram_reaction_targets t
        JOIN telegram_reaction_observations o
          ON o.destination = t.destination AND o.message_id = t.message_id
        WHERE t.story_id = ? AND t.number = ? AND t.is_test = 0
        ORDER BY o.id DESC LIMIT 1
        """,
        (story_id, number),
    ).fetchone()
    return None if row is None else row[0]


def _alternative(
    db: Connection,
    config: Config,
    client: ModelClient,
    ranker: _TopicRanker,
    version: dict,
    folder: str | None,
    path: str,
) -> tuple[str, str] | None:
    """The second method's answer and reason; None when it cannot decide."""
    profile = load_profile(config, folder)
    if not profile.topics:
        return None
    first = first_story_update(db, version["story_id"])
    item = get_publication(db, version["publication_id"])
    if first is None or item is None:
        return None
    text = Signatures(db).strip(item.publication.source_id, version["excerpt"])
    uncertain = _uncertain_topic(config, folder) or IGNORE
    try:
        if path == "embedding":
            permission = source_processing(config, item.publication.source_id)
            source = ModelSource(item.id, text, permission)
            key, reason = client.choose_topic(
                source, {rule.key: rule.description for rule in profile.topics}
            )
            return key or uncertain, reason
        if path == "chat":
            ranked = ranker.rank(text, profile.topics)
            lead = ranked[0][0] - (ranked[1][0] if len(ranked) > 1 else 0.0)
            key = ranked[0][1].key
            return key, f"Closest topic '{key}' by {lead:.2f}."
        choice = _choose_topic(
            db, config, client, ranker, version["story_id"], text, profile, folder
        )
    except ModelError:
        return None
    if choice is None:
        return None
    return choice.primary_topic or IGNORE, choice.reason


def label_candidates(
    db: Connection, config: Config, client: ModelClient, *, scan: int
) -> list[dict]:
    examples = topic_example_vectors(
        db,
        config.topics,
        client.settings.embedding or "",
        lambda texts: client.embed([_EMBEDDING_PREFIX + text for text in texts]),
    )
    ranker = _TopicRanker(client, config.topic_choice, examples)
    candidates = []
    for version in _recent_versions(db, scan):
        path = decision_path(version["reason"])
        if path is None:
            continue
        current = IGNORE if path == "ignore" else version["topic"] or IGNORE
        item = get_publication(db, version["publication_id"])
        if item is None:
            continue
        source_id = item.publication.source_id
        folder = source_folder(config, source_id)
        second = _alternative(db, config, client, ranker, version, folder, path)
        if second is None or second[0] == current:
            continue
        current_answer: dict[str, object] = {
            "answer": current,
            "reason": version["reason"],
        }
        alternative: dict[str, object] = {"answer": second[0], "reason": second[1]}
        criteria = []
        if IGNORE in (current, second[0]):
            criteria, matched = criterion_options(
                db, config, item.id, (version["story_id"], version["number"])
            )
            if current == IGNORE:
                current_answer["criteria"] = matched if path == "ignore" else []
            if second[0] == IGNORE:
                # The alternative is a topic decision, not a criterion evaluation.
                alternative["criteria"] = []
        title = db.execute("SELECT title FROM sources WHERE id = ?", (source_id,))
        candidates.append(
            {
                "story_id": version["story_id"],
                "number": version["number"],
                "folder": folder,
                "source": (title.fetchone() or [source_id])[0] or source_id,
                "url": item.publication.original_url,
                "text": version["excerpt"],
                "path": path,
                "current": current_answer,
                "alternative": alternative,
                "owner_reaction": _owner_reaction(
                    db, version["story_id"], version["number"]
                ),
                "returned": _returned(db, version["story_id"], version["number"]),
                "options": answer_options(config, folder, criteria),
            }
        )
    return candidates


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("database", type=Path)
    parser.add_argument("--config", type=Path, default=Path(".local/config.toml"))
    parser.add_argument("--scan", type=int, default=60)
    args = parser.parse_args()
    data_dir = args.config.parent
    config = apply_topic_channels(
        apply_folder_sources(load_config(args.config), data_dir), data_dir
    )
    client = configured_model(config)
    if client is None or not client.settings.embedding:
        log(
            "labeling",
            "Configure a local model with an embedding model.",
            level="ERROR",
        )
        sys.exit(1)
    with closing(open_database(args.database)) as db:
        result = label_candidates(db, config, client, scan=args.scan)
    json.dump(result, sys.stdout, ensure_ascii=False, indent=1)
    log("labeling", f"{len(result)} disagreements.")


if __name__ == "__main__":
    main()
