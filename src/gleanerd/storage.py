import json
import sqlite3
from collections.abc import Generator, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Literal

from gleanerd import albums
from gleanerd.decisions import (
    install_decision_history,
    prior_selection,
    upgrade_decision_history,
)
from gleanerd.publications import Publication

_FETCH_FAILURES = """
CREATE TABLE IF NOT EXISTS fetch_failures (
    source_id TEXT PRIMARY KEY NOT NULL,
    kind TEXT NOT NULL,
    error TEXT NOT NULL,
    retry_at TEXT NOT NULL
)
"""
_STORY_UPDATES = """
CREATE TABLE IF NOT EXISTS story_updates (
    story_id TEXT NOT NULL REFERENCES stories(id),
    number INTEGER NOT NULL,
    publication_id INTEGER NOT NULL REFERENCES publications(id),
    excerpt TEXT NOT NULL,
    contribution TEXT NOT NULL,
    shown_at TEXT,
    PRIMARY KEY (story_id, number)
)
"""
_STORY_SELECTIONS = """
CREATE TABLE IF NOT EXISTS story_selections (
    story_id TEXT PRIMARY KEY NOT NULL REFERENCES stories(id),
    update_number INTEGER NOT NULL,
    profile_key TEXT NOT NULL,
    secondary_tags TEXT NOT NULL,
    reason TEXT NOT NULL
)
"""
_STORY_FEEDBACK = """
CREATE TABLE IF NOT EXISTS story_feedback (
    story_id TEXT PRIMARY KEY NOT NULL REFERENCES stories(id),
    judgment TEXT NOT NULL CHECK (
        judgment IN ('interesting', 'irrelevant', 'incorrectly-grouped')
    ),
    phrase TEXT,
    phrase_key TEXT
)
"""
_DELIVERY_EDITIONS = """
CREATE TABLE IF NOT EXISTS delivery_editions (
    edition_key TEXT PRIMARY KEY NOT NULL,
    created_at TEXT NOT NULL
)
"""
_DELIVERIES = """
CREATE TABLE IF NOT EXISTS deliveries (
    destination TEXT NOT NULL,
    delivery_key TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'sending', 'sent', 'uncertain', 'rejected')),
    message_id INTEGER,
    edition_key TEXT REFERENCES delivery_editions(edition_key),
    part_number INTEGER,
    topic TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    retry_at TEXT,
    error TEXT,
    PRIMARY KEY (destination, delivery_key),
    UNIQUE (edition_key, part_number)
)
"""
_DELIVERY_UPDATES = """
CREATE TABLE IF NOT EXISTS delivery_updates (
    story_id TEXT NOT NULL,
    number INTEGER NOT NULL,
    destination TEXT NOT NULL,
    delivery_key TEXT NOT NULL,
    PRIMARY KEY (story_id, number),
    FOREIGN KEY (story_id, number) REFERENCES story_updates(story_id, number),
    FOREIGN KEY (destination, delivery_key) REFERENCES deliveries(destination, delivery_key)
)
"""
_TELEGRAM_TEST_PARTS = """
CREATE TABLE IF NOT EXISTS telegram_test_parts (
    part_number INTEGER PRIMARY KEY,
    destination INTEGER NOT NULL,
    message_ids TEXT
)
"""
_TELEGRAM_REACTION_TARGETS = """
CREATE TABLE IF NOT EXISTS telegram_reaction_targets (
    destination TEXT NOT NULL,
    message_id INTEGER NOT NULL,
    story_id TEXT NOT NULL,
    number INTEGER NOT NULL,
    is_test INTEGER NOT NULL CHECK (is_test IN (0, 1)),
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    checked_at TEXT,
    PRIMARY KEY (destination, message_id),
    FOREIGN KEY (story_id, number) REFERENCES story_updates (story_id, number)
)
"""
_TELEGRAM_REACTION_OBSERVATIONS = """
CREATE TABLE IF NOT EXISTS telegram_reaction_observations (
    id INTEGER PRIMARY KEY,
    destination TEXT NOT NULL,
    message_id INTEGER NOT NULL,
    observed_at TEXT NOT NULL,
    reactions TEXT NOT NULL,
    FOREIGN KEY (destination, message_id) REFERENCES telegram_reaction_targets
)
"""
_PUBLICATION_CRITERIA = """
CREATE TABLE IF NOT EXISTS publication_criteria (
    publication_id INTEGER PRIMARY KEY REFERENCES publications(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL,
    rules_key TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (decision IN ('highlight', 'ignore', 'normal', 'uncertain')),
    matched TEXT NOT NULL,
    suppressed INTEGER NOT NULL DEFAULT 0 CHECK (suppressed IN (0, 1))
)
"""
_SCHEMA = f"""
BEGIN IMMEDIATE;

CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY NOT NULL,
    kind TEXT NOT NULL,
    native_identity TEXT NOT NULL,
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    cursor TEXT,
    last_successful_fetch TEXT,
    UNIQUE (kind, native_identity)
);

CREATE TABLE IF NOT EXISTS publications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id TEXT NOT NULL REFERENCES sources(id),
    native_id TEXT NOT NULL,
    original_url TEXT,
    published_at TEXT,
    retrieved_at TEXT NOT NULL,
    text TEXT NOT NULL,
    text_hash TEXT NOT NULL,
    language TEXT,
    forward_reference TEXT,
    source_updated_at TEXT,
    revision INTEGER NOT NULL DEFAULT 1,
    processing_attempts INTEGER NOT NULL DEFAULT 0,
    skip_reason TEXT,
    processing_state TEXT NOT NULL DEFAULT 'pending'
        CHECK (processing_state IN ('pending', 'processed')),
    UNIQUE (source_id, native_id)
);

CREATE INDEX IF NOT EXISTS publications_pending
    ON publications (id) WHERE processing_state = 'pending';

CREATE TABLE IF NOT EXISTS stories (
    id TEXT PRIMARY KEY NOT NULL,
    description TEXT NOT NULL,
    topic TEXT NOT NULL,
    relevance REAL NOT NULL,
    update_number INTEGER NOT NULL CHECK (update_number > 0),
    selection_attempts INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS story_sources (
    publication_id INTEGER PRIMARY KEY REFERENCES publications(id),
    story_id TEXT NOT NULL REFERENCES stories(id),
    contribution TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS story_sources_story ON story_sources (story_id);

{_DELIVERY_EDITIONS};
{_DELIVERIES};
{_DELIVERY_UPDATES};
{_FETCH_FAILURES};
{_STORY_UPDATES};
{_STORY_SELECTIONS};
{_STORY_FEEDBACK};
{_PUBLICATION_CRITERIA};
PRAGMA user_version = 12;
COMMIT;
"""


@dataclass(frozen=True)
class Source:
    id: str
    kind: str
    native_identity: str
    enabled: bool = True
    cursor: str | None = None
    last_successful_fetch: datetime | None = None
    title: str | None = None


@dataclass(frozen=True)
class SourceHealth:
    id: str
    kind: str
    last_successful_fetch: datetime | None
    error: str | None
    retry_at: datetime | None
    pending: int


@dataclass(frozen=True)
class PendingPublication:
    id: int
    revision: int
    publication: Publication


@dataclass(frozen=True)
class CriterionEvaluation:
    decision: Literal["highlight", "ignore", "normal", "uncertain"]
    matched: tuple[str, ...]


@dataclass(frozen=True)
class Story:
    id: str
    description: str
    topic: str
    relevance: float
    update_number: int


@dataclass(frozen=True)
class StorySelection:
    story_id: str
    primary_topic: str | None
    secondary_tags: tuple[str, ...]
    relevance: float
    reason: str


_NEEDS_SELECTION = """
    stories.description <> '' AND (
        story_selections.story_id IS NULL OR stories.selection_attempts > 0
        OR story_selections.update_number <> stories.update_number
    ) AND NOT EXISTS (
        SELECT 1 FROM story_updates AS archived
        WHERE archived.story_id=stories.id AND archived.number=stories.update_number
          AND archived.shown_at IS NOT NULL
    )
"""


def is_retry(db: sqlite3.Connection, key: int | str) -> bool:
    sql = (
        "SELECT processing_attempts FROM publications WHERE id=?"
        if isinstance(key, int)
        else "SELECT selection_attempts FROM stories WHERE id=?"
    )
    row = db.execute(sql, (key,)).fetchone()
    return bool(row and row[0])


def queue_snapshot(
    db: sqlite3.Connection, now: datetime, *, profile_key: str | None = None
) -> tuple[int, int, int, int]:
    """Return queued count, oldest input age, retries and changed profiles."""
    if profile_key is None:
        row = db.execute("""
            SELECT COUNT(*), MIN(retrieved_at), COUNT(*) FILTER (WHERE processing_attempts > 0), 0
            FROM publications WHERE processing_state = 'pending'
        """).fetchone()
    else:
        row = db.execute(
            f"""
            SELECT COUNT(*), MIN(publications.retrieved_at),
                COUNT(*) FILTER (WHERE selection_attempts > 0),
                COUNT(*) FILTER (WHERE substr(profile_key,1,64) <> ?)
            FROM stories
            LEFT JOIN story_selections ON story_selections.story_id = stories.id
            LEFT JOIN story_updates u ON u.story_id = stories.id AND u.number = stories.update_number
            LEFT JOIN publications ON publications.id = u.publication_id
            WHERE {_NEEDS_SELECTION}
        """,
            (profile_key,),
        ).fetchone()
    age = (
        max(0, int((now - datetime.fromisoformat(row[1])).total_seconds()))
        if row[1]
        else 0
    )
    return row[0], age, row[2], row[3]


def stories_for_selection(
    db: sqlite3.Connection, profile_key: str, *, limit: int
) -> list[tuple[str, int, str, str]]:
    return [
        (row["id"], row["update_number"], row["description"], row["cause"])
        for row in db.execute(
            f"""
            SELECT stories.id, stories.update_number, stories.description,
                CASE WHEN stories.selection_attempts > 0 THEN 'retry'
                     WHEN story_selections.story_id IS NULL THEN 'unselected'
                     ELSE 'version' END AS cause
            FROM stories
            LEFT JOIN story_selections ON story_selections.story_id = stories.id
            WHERE {_NEEDS_SELECTION}
            ORDER BY stories.selection_attempts, stories.rowid LIMIT ?
            """,
            (limit,),
        )
    ]


def save_story_selection(
    db: sqlite3.Connection, selection: StorySelection, *, number: int, profile_key: str
) -> bool:
    with write_transaction(db):
        changed = db.execute(
            """
            UPDATE stories SET topic = ?, relevance = ?, selection_attempts = 0
            WHERE id = ? AND update_number = ? AND NOT EXISTS (
                SELECT 1 FROM story_updates u WHERE u.story_id=stories.id
                  AND u.number=stories.update_number AND u.shown_at IS NOT NULL
            )
            """,
            (
                selection.primary_topic or "",
                selection.relevance,
                selection.story_id,
                number,
            ),
        ).rowcount
        if not changed:
            return False
        db.execute(
            """
            INSERT INTO story_selections (story_id, update_number, profile_key, secondary_tags, reason)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (story_id) DO UPDATE SET update_number = excluded.update_number,
                profile_key = excluded.profile_key, secondary_tags = excluded.secondary_tags,
                reason = excluded.reason
            """,
            (
                selection.story_id,
                number,
                profile_key,
                json.dumps(selection.secondary_tags),
                selection.reason,
            ),
        )
    return True


def defer_story_selection(db: sqlite3.Connection, story_id: str, number: int) -> None:
    db.execute(
        """
        UPDATE stories SET selection_attempts = selection_attempts + 1
        WHERE id = ? AND update_number = ?
        """,
        (story_id, number),
    )


def story_selections(db: sqlite3.Connection) -> list[StorySelection]:
    return [
        StorySelection(
            row["id"],
            row["topic"] or None,
            tuple(json.loads(row["secondary_tags"])),
            row["relevance"],
            row["reason"],
        )
        for row in db.execute(
            """
            SELECT stories.id, topic, relevance, secondary_tags, reason
            FROM stories JOIN story_selections ON story_selections.story_id = stories.id
            WHERE stories.update_number = story_selections.update_number
            ORDER BY stories.rowid
            """
        )
    ]


@dataclass(frozen=True)
class StoryUpdate:
    story_id: str
    number: int
    publication_id: int
    excerpt: str
    contribution: str
    source_id: str
    announcement: str | None = None


def _story_updates(rows: Iterable[sqlite3.Row]) -> list[StoryUpdate]:
    return [
        StoryUpdate(
            row["story_id"],
            row["number"],
            row["publication_id"],
            row["excerpt"],
            row["contribution"],
            row["source_id"],
            row["announcement"],
        )
        for row in rows
    ]


def eligible_story_updates(db: sqlite3.Connection) -> list[StoryUpdate]:
    return _story_updates(
        db.execute(
            """
        SELECT story_updates.*, publications.source_id
        FROM story_updates JOIN publications ON publications.id = publication_id
        WHERE shown_at IS NULL ORDER BY story_updates.rowid
        """
        )
    )


def selected_story_updates(
    db: sqlite3.Connection, *, limit: int | None, topics: tuple[str, ...] | None = None
) -> Iterator[tuple[str, StoryUpdate]]:
    route_filter = ""
    if topics is not None:
        if not topics:
            return
        route_filter = "AND topic IN (" + ",".join("?" for _ in topics) + ")"
    rows = db.execute(
        f"""
        WITH eligible AS (
            SELECT u.*, p.source_id, u.rowid AS sequence,
                   CASE WHEN old.id IS NOT NULL THEN old.topic
                        WHEN v.update_number = s.update_number AND s.selection_attempts = 0
                             AND s.relevance > 0 THEN s.topic END AS topic,
                   CASE WHEN old.id IS NULL THEN s.relevance > 1
                        ELSE old.criterion_decision = 'highlight' END AS priority
            FROM story_updates u
            JOIN publications p ON p.id=u.publication_id
            JOIN stories s ON s.id=u.story_id
            LEFT JOIN story_selections v ON v.story_id=s.id
            LEFT JOIN decision_log old ON u.number < s.update_number
                AND old.id=({prior_selection("u.number")})
            WHERE u.shown_at IS NULL AND u.excerpt <> ''
              AND NOT EXISTS (
                  SELECT 1 FROM story_updates archived
                  WHERE archived.story_id=s.id AND archived.shown_at IS NOT NULL
                    AND archived.publication_id=u.publication_id
              )
              AND NOT EXISTS (
                  SELECT 1 FROM delivery_updates d
                  WHERE d.story_id=u.story_id AND d.number=u.number
              )
        )
        SELECT * FROM eligible WHERE topic <> '' {route_filter}
        ORDER BY coalesce(priority,0) DESC, sequence LIMIT ?
        """,
        (*(topics or ()), -1 if limit is None else limit),
    )
    for row in rows:
        yield (
            row["topic"],
            StoryUpdate(
                row["story_id"],
                row["number"],
                row["publication_id"],
                row["excerpt"],
                row["contribution"],
                row["source_id"],
                row["announcement"],
            ),
        )


def story_publications(
    db: sqlite3.Connection,
    story_id: str,
    *,
    processed_only: bool = False,
    unshown_only: bool = False,
    through_update: int | None = None,
) -> Iterator[tuple[PendingPublication, str]]:
    rows = db.execute(
        """
        SELECT publications.*, story_sources.contribution FROM publications
        JOIN story_sources ON story_sources.publication_id = publications.id
        WHERE story_id = ? AND (NOT ? OR processing_state = 'processed')
          AND (? IS NULL OR coalesce((
              SELECT min(u.number) FROM story_updates u
              WHERE u.story_id=story_sources.story_id AND u.publication_id=publications.id
          ), 0) <= ?)
          AND (NOT ? OR NOT EXISTS (
              SELECT 1 FROM story_updates u WHERE u.story_id=story_sources.story_id
                AND u.shown_at IS NOT NULL AND (u.publication_id=publications.id
                  OR story_sources.contribution='repeat')
          ))
        ORDER BY publications.id
        """,
        (story_id, processed_only, through_update, through_update, unshown_only),
    )
    for row in rows:
        yield (
            PendingPublication(row["id"], row["revision"], _publication(row)),
            row["contribution"],
        )


def shown_story_updates(
    db: sqlite3.Connection, story_id: str, *, limit: int
) -> list[StoryUpdate]:
    return _story_updates(
        db.execute(
            """
        SELECT story_updates.*, publications.source_id
        FROM story_updates JOIN publications ON publications.id = publication_id
        WHERE story_id = ? AND shown_at IS NOT NULL ORDER BY number DESC LIMIT ?
        """,
            (story_id, limit),
        )
    )


def latest_story_update(db: sqlite3.Connection, story_id: str) -> StoryUpdate | None:
    updates = _story_updates(
        db.execute(
            """
        SELECT story_updates.*, publications.source_id
        FROM story_updates JOIN publications ON publications.id = publication_id
        WHERE story_id = ? ORDER BY number DESC LIMIT 1
        """,
            (story_id,),
        )
    )
    return updates[0] if updates else None


def first_story_update(db: sqlite3.Connection, story_id: str) -> StoryUpdate | None:
    updates = _story_updates(
        db.execute(
            """
            SELECT story_updates.*, publications.source_id
            FROM story_updates JOIN publications ON publications.id = publication_id
            WHERE story_id = ? AND number = 1
            """,
            (story_id,),
        )
    )
    return updates[0] if updates else None


def mark_story_update_shown(
    db: sqlite3.Connection, story_id: str, number: int, *, shown_at: datetime
) -> None:
    db.execute(
        "UPDATE story_updates SET shown_at = ? WHERE story_id = ? AND number = ? AND shown_at IS NULL",
        (_as_utc(shown_at), story_id, number),
    )


def open_database(path: Path) -> sqlite3.Connection:
    """Open or initialize the application database; the caller closes it."""
    db = sqlite3.connect(path, autocommit=True)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            db.executescript(_SCHEMA)
            version = 12
        if 1 <= version <= 21:
            with write_transaction(db):
                current = db.execute("PRAGMA user_version").fetchone()[0]
                if current == 1:
                    db.execute(
                        "ALTER TABLE publications ADD COLUMN source_updated_at TEXT"
                    )
                if current in {1, 2}:
                    db.execute(_FETCH_FAILURES)
                if current in {1, 2, 3}:
                    db.execute(_STORY_UPDATES)
                if current in {1, 2, 3, 4}:
                    db.execute(_STORY_SELECTIONS)
                if current in {1, 2, 3, 4, 5}:
                    db.execute(
                        "ALTER TABLE publications ADD COLUMN processing_attempts INTEGER NOT NULL DEFAULT 0"
                    )
                    db.execute(
                        "ALTER TABLE stories ADD COLUMN selection_attempts INTEGER NOT NULL DEFAULT 0"
                    )
                if current in {1, 2, 3, 4, 5, 6}:
                    db.execute("ALTER TABLE deliveries RENAME TO legacy_deliveries")
                    db.execute(_DELIVERY_EDITIONS)
                    db.execute(_DELIVERIES)
                    db.execute(
                        """
                        INSERT INTO deliveries (destination, delivery_key, payload, status, message_id)
                        SELECT destination, delivery_key, payload, status, message_id FROM legacy_deliveries
                        """
                    )
                    db.execute("DROP TABLE legacy_deliveries")
                    db.execute(_DELIVERY_UPDATES)
                if 1 <= current <= 8:
                    db.execute(_STORY_FEEDBACK)
                if 1 <= current <= 9:
                    db.execute(_PUBLICATION_CRITERIA)
                elif current == 10:
                    db.execute(
                        "ALTER TABLE publication_criteria ADD COLUMN suppressed "
                        "INTEGER NOT NULL DEFAULT 0 CHECK (suppressed IN (0, 1))"
                    )
                if 1 <= current <= 11:
                    db.execute("ALTER TABLE publications ADD COLUMN skip_reason TEXT")
                    db.execute("""
                        UPDATE publications SET skip_reason = CASE
                            WHEN revision > 1 THEN 'caption_removed' ELSE 'no_text' END
                        WHERE processing_state = 'processed'
                          AND trim(text, char(9,10,11,12,13,32)) = ''
                    """)
                if 1 <= current <= 12:
                    install_decision_history(db)
                if 1 <= current <= 13:
                    db.execute("""
                        CREATE TABLE comparison_failures (
                            publication_id INTEGER PRIMARY KEY REFERENCES publications(id) ON DELETE CASCADE,
                            revision INTEGER NOT NULL,
                            failures INTEGER NOT NULL,
                            reason TEXT NOT NULL
                        )
                    """)
                    db.execute("PRAGMA user_version = 14")
                if 1 <= current <= 14:
                    albums.install(db)
                    db.execute("PRAGMA user_version = 15")
                if 13 <= current <= 15:
                    upgrade_decision_history(db)
                if 1 <= current <= 16:
                    db.execute(
                        "ALTER TABLE publications ADD COLUMN has_media INTEGER "
                        "CHECK (has_media IN (0, 1))"
                    )
                if 1 <= current <= 17:
                    db.execute(_TELEGRAM_TEST_PARTS)
                if 1 <= current <= 18:
                    db.execute("ALTER TABLE sources ADD COLUMN title TEXT")
                if 1 <= current <= 19:
                    db.execute("""
                        ALTER TABLE telegram_test_parts ADD COLUMN transport
                        TEXT NOT NULL DEFAULT 'bot' CHECK (transport IN ('bot', 'mtproto'))
                    """)
                if current <= 20:
                    db.execute(_TELEGRAM_REACTION_TARGETS)
                    db.execute(_TELEGRAM_REACTION_OBSERVATIONS)
                    db.execute("""
                        CREATE INDEX IF NOT EXISTS telegram_reaction_latest
                        ON telegram_reaction_observations (destination, message_id, id DESC)
                    """)
                    db.execute("""
                        INSERT OR IGNORE INTO telegram_reaction_targets
                            (destination, message_id, story_id, number, is_test)
                        SELECT d.destination, d.message_id, u.story_id, u.number, 0
                        FROM deliveries d
                        LEFT JOIN delivery_albums a USING (destination, delivery_key)
                        JOIN delivery_updates u ON d.destination = u.destination
                            AND coalesce(a.parent_key, d.delivery_key) = u.delivery_key
                        WHERE d.status = 'sent' AND d.message_id > 0
                        GROUP BY d.destination, d.message_id HAVING count(*) = 1
                    """)
                    db.execute("PRAGMA user_version = 21")
                if 1 <= current <= 21:
                    db.execute("ALTER TABLE story_updates ADD COLUMN announcement TEXT")
                    db.execute("PRAGMA user_version = 22")
        elif version != 22:
            raise sqlite3.DatabaseError(
                f"Unsupported database schema version {version}. "
                "Use a compatible version of gleanerd."
            )
    except BaseException:
        db.close()
        raise
    return db


def recent_feedback_stories(
    db: sqlite3.Connection, *, limit: int
) -> list[tuple[str, str, str | None]]:
    rows = db.execute(
        """
        SELECT stories.id, stories.description, story_feedback.judgment
        FROM stories
        LEFT JOIN story_updates
            ON story_updates.story_id = stories.id
            AND story_updates.number = stories.update_number
        LEFT JOIN publications ON publications.id = story_updates.publication_id
        LEFT JOIN story_feedback ON story_feedback.story_id = stories.id
        ORDER BY publications.retrieved_at DESC, publications.id DESC, stories.id
        LIMIT ?
        """,
        (limit,),
    )
    return [(row[0], row[1], row[2]) for row in rows]


def record_story_feedback(
    db: sqlite3.Connection,
    story_id: str,
    judgment: str,
    phrase: str | None,
    phrase_key: str | None,
) -> bool:
    result = db.execute(
        """
        INSERT INTO story_feedback (story_id, judgment, phrase, phrase_key)
        SELECT id, ?, ?, ? FROM stories WHERE id = ?
        ON CONFLICT (story_id) DO UPDATE SET
            judgment = excluded.judgment,
            phrase = excluded.phrase,
            phrase_key = excluded.phrase_key
        """,
        (judgment, phrase, phrase_key, story_id),
    )
    return result.rowcount == 1


def repeated_story_feedback(
    db: sqlite3.Connection,
) -> list[tuple[str, str, str, int]]:
    rows = db.execute(
        """
        SELECT phrase_key, MIN(phrase), MIN(judgment), COUNT(*)
        FROM story_feedback
        WHERE phrase_key IS NOT NULL AND judgment != 'incorrectly-grouped'
        GROUP BY phrase_key
        HAVING COUNT(*) >= 2 AND COUNT(DISTINCT judgment) = 1
        ORDER BY phrase_key
        """
    )
    return [(row[0], row[1], row[2], row[3]) for row in rows]


def save_source(db: sqlite3.Connection, source: Source) -> None:
    written = db.execute(
        """
        INSERT INTO sources (id, kind, native_identity, enabled, cursor, last_successful_fetch, title)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (id) DO UPDATE SET
            enabled = excluded.enabled,
            cursor = COALESCE(excluded.cursor, sources.cursor),
            last_successful_fetch = COALESCE(excluded.last_successful_fetch, sources.last_successful_fetch),
            title = COALESCE(excluded.title, sources.title)
        WHERE sources.kind = excluded.kind AND sources.native_identity = excluded.native_identity
        """,
        (
            source.id,
            source.kind,
            source.native_identity,
            source.enabled,
            source.cursor,
            _as_utc(source.last_successful_fetch),
            (source.title or "").strip() or None,
        ),
    ).rowcount
    if not written:
        raise ValueError(
            "To change a source's kind or native identity, use a new source key."
        )


def record_fetch_success(
    db: sqlite3.Connection, source_id: str, fetched_at: datetime
) -> None:
    with write_transaction(db):
        db.execute(
            "UPDATE sources SET last_successful_fetch = ? WHERE id = ?",
            (_as_utc(fetched_at), source_id),
        )
        clear_fetch_failure(db, source_id)


def record_fetch_failure(
    db: sqlite3.Connection, source_id: str, *, kind: str, error: str, retry_at: datetime
) -> None:
    db.execute(
        """
        INSERT INTO fetch_failures (source_id, kind, error, retry_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (source_id) DO UPDATE SET
            kind = excluded.kind, error = excluded.error, retry_at = excluded.retry_at
        """,
        (source_id, kind, error, _as_utc(retry_at)),
    )


def clear_fetch_failure(db: sqlite3.Connection, source_id: str) -> None:
    db.execute("DELETE FROM fetch_failures WHERE source_id = ?", (source_id,))


def source_retry_at(db: sqlite3.Connection, source_id: str) -> datetime | None:
    row = db.execute(
        "SELECT retry_at FROM fetch_failures WHERE source_id = ?", (source_id,)
    ).fetchone()
    return _parse_time(row["retry_at"]) if row else None


def source_health(db: sqlite3.Connection) -> list[SourceHealth]:
    rows = db.execute(
        """
        WITH keys AS (
            SELECT id FROM sources UNION SELECT source_id FROM fetch_failures
        )
        SELECT keys.id, COALESCE(sources.kind, fetch_failures.kind) AS kind,
               sources.last_successful_fetch, fetch_failures.error, fetch_failures.retry_at,
               COUNT(publications.id) AS pending
        FROM keys
        LEFT JOIN sources ON sources.id = keys.id
        LEFT JOIN fetch_failures ON fetch_failures.source_id = keys.id
        LEFT JOIN publications
            ON publications.source_id = keys.id AND publications.processing_state = 'pending'
        GROUP BY keys.id
        ORDER BY keys.id
        """
    )
    return [
        SourceHealth(
            id=row["id"],
            kind=row["kind"],
            last_successful_fetch=_parse_time(row["last_successful_fetch"]),
            error=row["error"],
            retry_at=_parse_time(row["retry_at"]),
            pending=row["pending"],
        )
        for row in rows
    ]


def _parse_time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value is not None else None


# Used inside both conflict updates so a concurrent send cannot be undone.
_UNARCHIVED_SOURCE = """
    NOT EXISTS (
        SELECT 1 FROM story_sources a JOIN story_updates u ON u.story_id=a.story_id
        WHERE a.publication_id=publications.id
          AND (u.shown_at IS NOT NULL OR EXISTS (
              SELECT 1 FROM delivery_updates d
              WHERE d.story_id=u.story_id AND d.number=u.number
          ))
          AND (u.publication_id=publications.id OR a.contribution='repeat')
    )
"""


def save_publication(db: sqlite3.Connection, publication: Publication) -> bool:
    """Preserve the exact text of an exported source for future comparisons."""
    if publication.album is not None:
        return albums.store_member(db, publication, _UNARCHIVED_SOURCE)
    updated_at = _as_utc(publication.source_updated_at)
    written = db.execute(
        f"""
        INSERT INTO publications (
            source_id, native_id, original_url, published_at, retrieved_at,
            text, text_hash, language, forward_reference, source_updated_at, has_media
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (source_id, native_id) DO UPDATE SET
            original_url = excluded.original_url,
            published_at = excluded.published_at,
            retrieved_at = excluded.retrieved_at,
            text = excluded.text,
            text_hash = excluded.text_hash,
            language = excluded.language,
            forward_reference = excluded.forward_reference,
            source_updated_at = excluded.source_updated_at,
            has_media = excluded.has_media,
            revision = publications.revision + 1,
            processing_attempts = 0,
            skip_reason = NULL,
            processing_state = 'pending'
        WHERE publications.text <> excluded.text AND {_UNARCHIVED_SOURCE}
          AND (publications.source_updated_at IS NULL
               OR excluded.source_updated_at >= publications.source_updated_at)
        """,
        (
            publication.source_id,
            publication.native_id,
            publication.original_url,
            _as_utc(publication.published_at),
            _as_utc(publication.retrieved_at),
            publication.text,
            sha256(publication.text.encode()).hexdigest(),
            publication.language,
            publication.forward_reference,
            updated_at,
            publication.has_media,
        ),
    ).rowcount
    if not written and updated_at is not None:
        db.execute(
            f"""
            UPDATE publications SET source_updated_at = ?, has_media = coalesce(?, has_media)
            WHERE source_id = ? AND native_id = ? AND text = ? AND {_UNARCHIVED_SOURCE}
              AND (source_updated_at IS NULL OR source_updated_at < ?)
            """,
            (
                updated_at,
                publication.has_media,
                publication.source_id,
                publication.native_id,
                publication.text,
                updated_at,
            ),
        )
    return written == 1


def flush_albums(db: sqlite3.Connection, now: datetime) -> None:
    if db.execute(
        "SELECT 1 FROM telegram_album_members WHERE dirty=1 LIMIT 1"
    ).fetchone():
        with write_transaction(db):
            for publication in albums.ready_publications(db, now):
                save_publication(db, publication)


def pending_publications(
    db: sqlite3.Connection, *, limit: int
) -> list[PendingPublication]:
    if limit < 1:
        raise ValueError("The pending publication limit must be positive.")
    rows = db.execute(
        "SELECT * FROM publications WHERE processing_state = 'pending' ORDER BY processing_attempts, id LIMIT ?",
        (limit,),
    )
    return [
        PendingPublication(row["id"], row["revision"], _publication(row))
        for row in rows
    ]


def finish_blank(db: sqlite3.Connection, item: PendingPublication) -> bool:
    """Keep earlier story evidence and the stored link, even when a caption disappears."""
    return bool(
        db.execute(
            """
        UPDATE publications SET processing_state = 'processed',
            skip_reason = CASE WHEN revision > 1 THEN 'caption_removed' ELSE 'no_text' END
        WHERE id = ? AND revision = ? AND processing_state = 'pending'
        """,
            (item.id, item.revision),
        ).rowcount
    )


def uncaptioned_forwards(
    db: sqlite3.Connection, original: PendingPublication
) -> Iterator[PendingPublication]:
    """Resolve metadata at preview time so either arrival order works."""
    for row in db.execute(
        """
        SELECT copy.* FROM publications AS copy
        JOIN sources AS origin ON origin.id = ? AND origin.kind = 'telegram'
        JOIN sources AS sender ON sender.id = copy.source_id AND sender.kind = 'telegram'
        WHERE copy.skip_reason = 'no_text'
          AND copy.forward_reference = 'https://t.me/c/' || origin.native_identity || '/' || ?
        ORDER BY copy.id
        """,
        (original.publication.source_id, original.publication.native_id),
    ):
        yield PendingPublication(row["id"], row["revision"], _publication(row))


def comparison_failures(db: sqlite3.Connection, item: PendingPublication) -> int:
    row = db.execute(
        "SELECT failures FROM comparison_failures WHERE publication_id=? AND revision=?",
        (item.id, item.revision),
    ).fetchone()
    return row[0] if row else 0


def record_comparison_failure(
    db: sqlite3.Connection, item: PendingPublication, reason: str
) -> int:
    row = db.execute(
        """
        INSERT INTO comparison_failures(publication_id,revision,failures,reason)
        SELECT id,revision,1,? FROM publications
        WHERE id=? AND revision=? AND processing_state='pending'
        ON CONFLICT(publication_id) DO UPDATE SET
            failures=CASE WHEN revision=excluded.revision THEN failures+1 ELSE 1 END,
            revision=excluded.revision, reason=excluded.reason
        RETURNING failures
    """,
        (reason, item.id, item.revision),
    ).fetchone()
    return row[0] if row else 0


def defer_publication(db: sqlite3.Connection, item: PendingPublication) -> None:
    db.execute(
        """
        UPDATE publications SET processing_attempts = processing_attempts + 1
        WHERE id = ? AND revision = ? AND processing_state = 'pending'
        """,
        (item.id, item.revision),
    )


def _publication(row: sqlite3.Row) -> Publication:
    return Publication(
        source_id=row["source_id"],
        native_id=row["native_id"],
        text=row["text"],
        original_url=row["original_url"],
        published_at=_parse_time(row["published_at"]),
        retrieved_at=datetime.fromisoformat(row["retrieved_at"]),
        language=row["language"],
        forward_reference=row["forward_reference"],
        source_updated_at=_parse_time(row["source_updated_at"]),
        has_media=None if row["has_media"] is None else bool(row["has_media"]),
    )


def get_publication(
    db: sqlite3.Connection, publication_id: int
) -> PendingPublication | None:
    row = db.execute(
        "SELECT * FROM publications WHERE id = ?", (publication_id,)
    ).fetchone()
    if row is None:
        return None
    return PendingPublication(row["id"], row["revision"], _publication(row))


def read_criterion_evaluation(
    db: sqlite3.Connection, item: PendingPublication, rules_key: str
) -> CriterionEvaluation | None:
    row = db.execute(
        """
        SELECT evaluation.decision, evaluation.matched
        FROM publication_criteria AS evaluation
        JOIN publications AS publication ON publication.id = evaluation.publication_id
        WHERE evaluation.publication_id = ? AND evaluation.revision = ?
          AND evaluation.revision = publication.revision AND evaluation.rules_key = ?
        """,
        (item.id, item.revision, rules_key),
    ).fetchone()
    if row is None:
        return None
    return CriterionEvaluation(row["decision"], tuple(json.loads(row["matched"])))


def save_criterion_evaluation(
    db: sqlite3.Connection,
    item: PendingPublication,
    rules_key: str,
    evaluation: CriterionEvaluation,
) -> None:
    db.execute(
        """
        INSERT INTO publication_criteria (publication_id, revision, rules_key, decision, matched)
        SELECT id, revision, ?, ?, ? FROM publications WHERE id = ? AND revision = ?
        ON CONFLICT (publication_id) DO UPDATE SET
            revision = excluded.revision,
            rules_key = excluded.rules_key,
            decision = excluded.decision,
            matched = excluded.matched,
            suppressed = 0
        WHERE publication_criteria.revision <> excluded.revision
           OR publication_criteria.rules_key <> excluded.rules_key
        """,
        (
            rules_key,
            evaluation.decision,
            json.dumps(evaluation.matched),
            item.id,
            item.revision,
        ),
    )


def suppress_ignored_publications(
    db: sqlite3.Connection, items: Iterable[PendingPublication]
) -> bool:
    with write_transaction(db):
        rows = [(item.id, item.revision) for item in items]
        for row in rows:
            if not db.execute(
                """
                SELECT 1 FROM publication_criteria AS evaluation
                JOIN publications AS publication ON publication.id = evaluation.publication_id
                WHERE publication.id = ? AND publication.revision = ?
                  AND evaluation.revision = publication.revision
                  AND evaluation.decision = 'ignore'
                  AND publication.processing_state = 'pending'
                  AND NOT EXISTS (
                      SELECT 1 FROM story_sources WHERE publication_id = publication.id
                  )
                """,
                row,
            ).fetchone():
                return False
        db.executemany(
            "UPDATE publications SET processing_state = 'processed' WHERE id = ? AND revision = ?",
            rows,
        )
        db.executemany(
            "UPDATE publication_criteria SET suppressed = 1 WHERE publication_id = ? AND revision = ?",
            rows,
        )
    return True


def invalidate_for_highlight(db: sqlite3.Connection, story_id: str) -> bool:
    """Only unsent versions may gain priority from a new contributor."""
    return bool(
        db.execute(
            """
        DELETE FROM story_selections WHERE story_id=? AND EXISTS(
            SELECT 1 FROM stories WHERE id=story_selections.story_id
            AND update_number=story_selections.update_number AND relevance<=1
            AND NOT EXISTS (
                SELECT 1 FROM story_updates u WHERE u.story_id=stories.id
                AND u.number=stories.update_number AND u.shown_at IS NOT NULL
            )
        )
    """,
            (story_id,),
        ).rowcount
    )


def story_for_publication(db: sqlite3.Connection, publication_id: int) -> Story | None:
    row = db.execute(
        """
        SELECT stories.* FROM stories JOIN story_sources ON story_sources.story_id = stories.id
        WHERE story_sources.publication_id = ?
        """,
        (publication_id,),
    ).fetchone()
    if row is None:
        return None
    return Story(
        row["id"],
        row["description"],
        row["topic"],
        row["relevance"],
        row["update_number"],
    )


def recent_story_roots(
    db: sqlite3.Connection, *, since: datetime
) -> Iterator[tuple[Story, PendingPublication]]:
    """Use recent activity for eligibility and only the first report for identity."""
    rows = db.execute(
        """
        WITH active_stories AS (
            SELECT DISTINCT story_sources.story_id FROM publications
            JOIN story_sources ON story_sources.publication_id = publications.id
            WHERE publications.processing_state = 'processed' AND publications.retrieved_at >= ?
              AND publications.skip_reason IS NULL
        )
        SELECT publications.*, stories.id AS story_id, description, topic, relevance,
               update_number, first.excerpt AS first_excerpt
        FROM active_stories
        JOIN stories ON stories.id = active_stories.story_id
        LEFT JOIN story_updates first ON first.story_id = stories.id AND first.number = 1
        JOIN publications ON publications.id = coalesce(first.publication_id, (
            SELECT min(story_sources.publication_id) FROM story_sources
            WHERE story_sources.story_id = stories.id
              AND story_sources.contribution NOT IN ('repeat', 'update', 'correction')
        ))
        WHERE (first.number IS NOT NULL AND trim(first.excerpt) <> '')
           OR (first.number IS NULL AND publications.processing_state = 'processed'
               AND publications.skip_reason IS NULL)
        ORDER BY publications.retrieved_at DESC, publications.id
        """,
        (_as_utc(since),),
    )
    for row in rows:
        story = Story(
            row["story_id"],
            row["description"],
            row["topic"],
            row["relevance"],
            row["update_number"],
        )
        publication = _publication(row)
        if (excerpt := row["first_excerpt"]) is not None and (
            row["revision"] != 1 or not publication.text.strip().startswith(excerpt)
        ):
            publication = replace(publication, text=excerpt)
        yield story, PendingPublication(row["id"], row["revision"], publication)


def save_processing_result(
    db: sqlite3.Connection,
    item: PendingPublication,
    story: Story,
    *,
    contribution: str,
    record_update: bool = False,
    expected_story_update: int | None = None,
    announcement: str | None = None,
) -> bool:
    """Commit a computed result, returning False if its pending revision changed."""
    with write_transaction(db):
        if expected_story_update is not None:
            current = db.execute(
                "SELECT update_number FROM stories WHERE id = ?", (story.id,)
            ).fetchone()
            if current is None or current["update_number"] != expected_story_update:
                return False
        processed = db.execute(
            """
            UPDATE publications SET processing_state = 'processed'
            WHERE id = ? AND revision = ? AND processing_state = 'pending'
            """,
            (item.id, item.revision),
        ).rowcount
        if not processed:
            return False

        db.execute(
            """
            INSERT INTO stories (id, description, topic, relevance, update_number)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (id) DO UPDATE SET
                description = excluded.description,
                topic = excluded.topic,
                relevance = excluded.relevance,
                selection_attempts = CASE WHEN stories.update_number <> excluded.update_number
                    THEN 0 ELSE stories.selection_attempts END,
                update_number = excluded.update_number
            """,
            (
                story.id,
                story.description,
                story.topic,
                story.relevance,
                story.update_number,
            ),
        )
        db.execute(
            """
            INSERT INTO story_sources (publication_id, story_id, contribution)
            VALUES (?, ?, ?)
            ON CONFLICT (publication_id) DO UPDATE SET
                story_id = excluded.story_id, contribution = excluded.contribution
            """,
            (item.id, story.id, contribution),
        )
        if record_update:
            db.execute(
                """
                INSERT INTO story_updates (story_id, number, publication_id, excerpt, contribution, announcement)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    story.id,
                    story.update_number,
                    item.id,
                    story.description,
                    contribution,
                    announcement,
                ),
            )
    return True


def telegram_channel_ids(db: sqlite3.Connection) -> dict[str, str]:
    return dict(
        db.execute("SELECT id, native_identity FROM sources WHERE kind = 'telegram'")
    )


def telegram_channel_titles(db: sqlite3.Connection) -> dict[str, str]:
    return dict(
        db.execute(
            "SELECT id, title FROM sources WHERE kind = 'telegram' AND title <> ''"
        )
    )


def telegram_story_message(
    db: sqlite3.Connection, story_id: str, number: int
) -> tuple[int, int] | None:
    """Identify the representative of a Telegram story version."""
    return _telegram_story_message(db, story_id, number, standalone_media_only=False)


def standalone_media_candidate(
    db: sqlite3.Connection, story_id: str, number: int
) -> tuple[int, int] | None:
    """Identify a standalone Telegram post whose media can be checked remotely."""
    return _telegram_story_message(db, story_id, number, standalone_media_only=True)


def _telegram_story_message(
    db: sqlite3.Connection, story_id: str, number: int, *, standalone_media_only: bool
) -> tuple[int, int] | None:
    row = db.execute(
        """
        SELECT s.native_identity, p.native_id
        FROM story_updates u
        JOIN publications p ON p.id = u.publication_id
        JOIN sources s ON s.id = p.source_id
        WHERE u.story_id = ? AND u.number = ? AND s.kind = 'telegram'
          AND (NOT ? OR (p.has_media IS NOT 0 AND NOT EXISTS (
              SELECT 1 FROM telegram_album_members m
              WHERE m.source_id = p.source_id AND m.message_id = p.native_id
          )))
        """,
        (story_id, number, standalone_media_only),
    ).fetchone()
    if row is None or any(
        len(value) > 19 or not value.isascii() or not value.isdecimal() for value in row
    ):
        return None
    channel, message = map(int, row)
    if not (0 < channel < 2**63 - 1_000_000_000_000 and 0 < message < 2**31):
        return None
    return -1_000_000_000_000 - channel, message


def read_history_cursor(db: sqlite3.Connection, source_id: str) -> int | None:
    row = db.execute(
        "SELECT cursor FROM sources WHERE id = ? AND kind = 'telegram'", (source_id,)
    ).fetchone()
    if row is None:
        raise ValueError(
            f"Register Telegram source '{source_id}' before recovering its history."
        )
    return int(row["cursor"]) if row["cursor"] is not None else None


def store_history_page(
    db: sqlite3.Connection,
    source_id: str,
    *,
    previous: int | None,
    covered_through: int,
    publications: Iterable[Publication],
) -> int:
    with write_transaction(db):
        changed = db.execute(
            "UPDATE sources SET cursor = ? WHERE id = ? AND kind = 'telegram' AND cursor IS ?",
            (
                str(covered_through),
                source_id,
                str(previous) if previous is not None else None,
            ),
        ).rowcount
        if not changed:
            raise RuntimeError(
                f"History cursor for '{source_id}' changed. Restart recovery."
            )
        return sum(save_publication(db, item) for item in publications)


@contextmanager
def write_transaction(db: sqlite3.Connection) -> Generator[None]:
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise


def _as_utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.utcoffset() is None:
        raise ValueError("Publication and source timestamps must include a time zone.")
    return value.astimezone(UTC).isoformat(timespec="microseconds")
