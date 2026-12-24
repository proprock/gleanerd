import json
import sqlite3
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Literal

from gleanerd import albums, decisions
from gleanerd.decisions import prior_selection
from gleanerd.diagnostics import log
from gleanerd.hashtags import make_tag
from gleanerd.publications import Publication

# Bump when the schema changes. During development an older database is
# recreated rather than migrated (see AGENTS.md).
SCHEMA_VERSION = 46
DATABASE_BUSY_TIMEOUT = 5.0

_TABLES = """
CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY NOT NULL,
    kind TEXT NOT NULL,
    native_identity TEXT NOT NULL,
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    cursor TEXT,
    last_successful_fetch TEXT,
    title TEXT,
    -- Hashtag naming the source in exported posts; the owner may rename it.
    tag TEXT,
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
    has_media INTEGER CHECK (has_media IN (0, 1)),
    forward_title TEXT,
    links TEXT,
    UNIQUE (source_id, native_id)
);

CREATE INDEX IF NOT EXISTS publications_pending
    ON publications (id) WHERE processing_state = 'pending';

CREATE INDEX IF NOT EXISTS publications_retrieved ON publications (retrieved_at);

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

-- Age of each story a first revision was compared with or joined, measured
-- from the story's first publication (L121). No publication text.
CREATE TABLE IF NOT EXISTS candidate_ages (
    publication_id INTEGER NOT NULL REFERENCES publications(id),
    story_id TEXT NOT NULL REFERENCES stories(id),
    role TEXT NOT NULL CHECK (role IN ('submitted', 'joined')),
    retrieved_age_seconds INTEGER NOT NULL,
    published_age_seconds INTEGER,
    PRIMARY KEY (publication_id, role, story_id)
);

CREATE TABLE IF NOT EXISTS story_updates (
    story_id TEXT NOT NULL REFERENCES stories(id),
    number INTEGER NOT NULL,
    publication_id INTEGER NOT NULL REFERENCES publications(id),
    excerpt TEXT NOT NULL,
    contribution TEXT NOT NULL,
    shown_at TEXT,
    announcement TEXT,
    PRIMARY KEY (story_id, number)
);

CREATE TABLE IF NOT EXISTS story_selections (
    story_id TEXT PRIMARY KEY NOT NULL REFERENCES stories(id),
    update_number INTEGER NOT NULL,
    profile_key TEXT NOT NULL,
    secondary_tags TEXT NOT NULL,
    reason TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fetch_failures (
    source_id TEXT PRIMARY KEY NOT NULL,
    kind TEXT NOT NULL,
    error TEXT NOT NULL,
    retry_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS publication_criteria (
    publication_id INTEGER PRIMARY KEY REFERENCES publications(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL,
    rules_key TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (decision IN ('highlight', 'ignore', 'normal', 'uncertain')),
    matched TEXT NOT NULL
);

-- Wall time of grouping one publication, model calls included; an exact
-- copy processed with its group records zero.
CREATE TABLE IF NOT EXISTS processing_times (
    publication_id INTEGER NOT NULL REFERENCES publications(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL,
    finished_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    elapsed_ms INTEGER NOT NULL,
    PRIMARY KEY (publication_id, revision)
);

CREATE TABLE IF NOT EXISTS comparison_failures (
    publication_id INTEGER PRIMARY KEY REFERENCES publications(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL,
    failures INTEGER NOT NULL,
    reason TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS delivery_editions (
    edition_key TEXT PRIMARY KEY NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS deliveries (
    destination TEXT NOT NULL,
    delivery_key TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'sending', 'sent', 'uncertain', 'rejected')),
    message_id INTEGER,
    -- Every message of a sent part as a JSON array; an album has several.
    message_ids TEXT,
    edition_key TEXT REFERENCES delivery_editions(edition_key),
    part_number INTEGER,
    topic TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    retry_at TEXT,
    error TEXT,
    PRIMARY KEY (destination, delivery_key),
    UNIQUE (edition_key, part_number)
);

-- The newest message of each Telegram source marked read in the reader's account.
CREATE TABLE IF NOT EXISTS telegram_read_marks (
    source_id TEXT PRIMARY KEY NOT NULL REFERENCES sources(id),
    message_id INTEGER NOT NULL CHECK (message_id > 0),
    marked_at TEXT NOT NULL
);

-- Posts that show what a topic is about: a story version the owner marked 👍
-- in the topic's channel, or an imported labeled text. The vector caches the
-- example's embedding for the named model.
CREATE TABLE IF NOT EXISTS topic_examples (
    id INTEGER PRIMARY KEY,
    topic TEXT NOT NULL,
    text TEXT NOT NULL,
    origin TEXT NOT NULL CHECK (origin IN ('reaction', 'import')),
    story_id TEXT,
    number INTEGER,
    embedding_model TEXT,
    vector TEXT,
    UNIQUE (topic, story_id, number),
    CHECK ((origin = 'reaction') = (story_id IS NOT NULL AND number IS NOT NULL))
);

-- Telegram commands handed to the running listener, which owns the session.
CREATE TABLE IF NOT EXISTS telegram_requests (
    id INTEGER PRIMARY KEY,
    command TEXT NOT NULL,
    arguments TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'running', 'done', 'failed')),
    exit_code INTEGER,
    output TEXT,
    created_at TEXT NOT NULL,
    finished_at TEXT
);

-- Rejected publications sent to the trash channel, at most once per revision.
CREATE TABLE IF NOT EXISTS delivery_trash (
    publication_id INTEGER NOT NULL REFERENCES publications(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL,
    destination TEXT NOT NULL,
    delivery_key TEXT NOT NULL,
    PRIMARY KEY (publication_id, revision),
    FOREIGN KEY (destination, delivery_key) REFERENCES deliveries(destination, delivery_key)
);

CREATE TABLE IF NOT EXISTS delivery_updates (
    story_id TEXT NOT NULL,
    number INTEGER NOT NULL,
    destination TEXT NOT NULL,
    delivery_key TEXT NOT NULL,
    PRIMARY KEY (story_id, number),
    FOREIGN KEY (story_id, number) REFERENCES story_updates(story_id, number),
    FOREIGN KEY (destination, delivery_key) REFERENCES deliveries(destination, delivery_key)
);

CREATE TABLE IF NOT EXISTS channel_exports (
    destination TEXT NOT NULL,
    export_key TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    summary_html TEXT,
    summary_status TEXT NOT NULL
        CHECK (summary_status IN ('disabled', 'pending', 'sent', 'uncertain', 'rejected')),
    summary_message_id INTEGER,
    -- A problem-only notice is separate when controls are attached to news.
    problem_html TEXT,
    problem_status TEXT CHECK (problem_status IN ('pending', 'sent', 'uncertain', 'rejected')),
    problem_message_id INTEGER,
    unread_at TEXT,
    -- Set when the reader's button marked this export read.
    read_at TEXT,
    -- Set when the reader's button removed this export from its channel.
    deleted_at TEXT,
    PRIMARY KEY (destination, export_key)
);

-- Operational problems for the owner, such as retries with growing pauses.
-- A problem of one output channel goes to that channel's next summary; one
-- without a channel goes to the next summary of any channel.
CREATE TABLE IF NOT EXISTS problems (
    id INTEGER PRIMARY KEY,
    occurred_at TEXT NOT NULL,
    destination TEXT,
    kind TEXT NOT NULL,
    message TEXT NOT NULL,
    reported_at TEXT
);

CREATE TABLE IF NOT EXISTS telegram_test_parts (
    part_number INTEGER PRIMARY KEY,
    destination INTEGER NOT NULL,
    message_ids TEXT
);

-- A message whose owner reaction is read: a story version, or a rejected
-- publication revision shown in the trash channel.
CREATE TABLE IF NOT EXISTS telegram_reaction_targets (
    destination TEXT NOT NULL,
    message_id INTEGER NOT NULL,
    story_id TEXT,
    number INTEGER,
    publication_id INTEGER REFERENCES publications(id) ON DELETE CASCADE,
    revision INTEGER,
    is_test INTEGER NOT NULL CHECK (is_test IN (0, 1)),
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    checked_at TEXT,
    PRIMARY KEY (destination, message_id),
    FOREIGN KEY (story_id, number) REFERENCES story_updates (story_id, number),
    CHECK ((story_id IS NOT NULL AND number IS NOT NULL
            AND publication_id IS NULL AND revision IS NULL)
        OR (story_id IS NULL AND number IS NULL
            AND publication_id IS NOT NULL AND revision IS NOT NULL))
);

-- Questionnaire items in the labeling channel (L117). A question shows the
-- current decision and an alternative; an assistant item shows a decision
-- the owner only confirms or corrects. Answers are topic keys or 'ignore';
-- options lists them in the order the owner's numbered reply uses.
-- One questionnaire: its bot summary with «Submit», when the answers were
-- stored and when its messages were deleted.
CREATE TABLE IF NOT EXISTS label_batches (
    batch TEXT PRIMARY KEY NOT NULL,
    destination INTEGER NOT NULL,
    summary_message_id INTEGER,
    submitted_at TEXT,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS label_questions (
    id INTEGER PRIMARY KEY,
    batch TEXT NOT NULL REFERENCES label_batches (batch),
    kind TEXT NOT NULL CHECK (kind IN ('question', 'assistant')),
    story_id TEXT NOT NULL,
    number INTEGER NOT NULL,
    shown_answer TEXT NOT NULL,
    shown_reason TEXT NOT NULL,
    shown_criteria TEXT NOT NULL DEFAULT '[]',
    alternative TEXT,
    alternative_reason TEXT,
    alternative_criteria TEXT NOT NULL DEFAULT '[]',
    options TEXT NOT NULL,
    destination INTEGER,
    message_id INTEGER,
    news_message_ids TEXT,
    owner_comment TEXT,
    outcome TEXT CHECK (
        outcome IN ('shown', 'alternative', 'skipped', 'returned', 'replied')
    ),
    FOREIGN KEY (story_id, number) REFERENCES story_updates (story_id, number),
    CHECK ((kind = 'question') = (alternative IS NOT NULL))
);

-- Accepted labels of story versions: the owner's answers and the
-- assistant's decisions the owner left uncorrected.
CREATE TABLE IF NOT EXISTS labels (
    story_id TEXT NOT NULL,
    number INTEGER NOT NULL,
    answer TEXT NOT NULL,
    origin TEXT NOT NULL CHECK (origin IN ('owner', 'assistant_confirmed')),
    question_id INTEGER NOT NULL REFERENCES label_questions (id),
    labeled_at TEXT NOT NULL,
    PRIMARY KEY (story_id, number),
    FOREIGN KEY (story_id, number) REFERENCES story_updates (story_id, number)
);

CREATE TABLE IF NOT EXISTS criterion_labels (
    story_id TEXT NOT NULL,
    number INTEGER NOT NULL,
    criterion TEXT NOT NULL,
    matched INTEGER NOT NULL CHECK (matched IN (0, 1)),
    origin TEXT NOT NULL CHECK (origin IN ('owner', 'assistant_confirmed')),
    question_id INTEGER NOT NULL REFERENCES label_questions (id),
    labeled_at TEXT NOT NULL,
    PRIMARY KEY (story_id, number, criterion),
    FOREIGN KEY (story_id, number) REFERENCES labels (story_id, number)
);

CREATE TABLE IF NOT EXISTS telegram_reaction_observations (
    id INTEGER PRIMARY KEY,
    destination TEXT NOT NULL,
    message_id INTEGER NOT NULL,
    observed_at TEXT NOT NULL,
    -- The owner's reaction symbol, or NULL when the post has none.
    reaction TEXT,
    FOREIGN KEY (destination, message_id) REFERENCES telegram_reaction_targets
);

CREATE INDEX IF NOT EXISTS telegram_reaction_latest
    ON telegram_reaction_observations (destination, message_id, id DESC);

-- A trash post the owner's button deleted without a reaction: the owner
-- agrees with its rejection. A reaction observed later still wins.
CREATE TABLE IF NOT EXISTS trash_agreements (
    destination TEXT NOT NULL,
    message_id INTEGER NOT NULL,
    agreed_at TEXT NOT NULL,
    PRIMARY KEY (destination, message_id),
    FOREIGN KEY (destination, message_id) REFERENCES telegram_reaction_targets
);
"""


def _schema_script() -> str:
    return (
        "BEGIN IMMEDIATE;\n"
        + _TABLES
        + albums.SCHEMA
        + decisions.schema()
        + f"PRAGMA user_version = {SCHEMA_VERSION};\nCOMMIT;\n"
    )


@dataclass(frozen=True)
class Source:
    id: str
    kind: str
    native_identity: str
    enabled: bool = True
    cursor: str | None = None
    last_successful_fetch: datetime | None = None
    title: str | None = None


def default_source_tag(source_id: str, title: str | None) -> str | None:
    """The tag a new source receives: from its title, else from its key."""
    return make_tag(title or "") or make_tag(source_id)


@dataclass(frozen=True)
class SourceHealth:
    id: str
    kind: str
    last_successful_fetch: datetime | None
    error: str | None
    retry_at: datetime | None
    pending: int
    tag: str | None = None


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
    db: sqlite3.Connection, now: datetime, *, selection: bool = False
) -> tuple[int, int, int]:
    """Return queued count, oldest input age and retries."""
    if not selection:
        row = db.execute("""
            SELECT COUNT(*), MIN(retrieved_at), COUNT(*) FILTER (WHERE processing_attempts > 0)
            FROM publications WHERE processing_state = 'pending'
        """).fetchone()
    else:
        row = db.execute(f"""
            SELECT COUNT(*), MIN(publications.retrieved_at),
                COUNT(*) FILTER (WHERE selection_attempts > 0)
            FROM stories
            LEFT JOIN story_selections ON story_selections.story_id = stories.id
            LEFT JOIN story_updates u ON u.story_id = stories.id AND u.number = stories.update_number
            LEFT JOIN publications ON publications.id = u.publication_id
            WHERE {_NEEDS_SELECTION}
        """).fetchone()
    age = (
        max(0, int((now - datetime.fromisoformat(row[1])).total_seconds()))
        if row[1]
        else 0
    )
    return row[0], age, row[2]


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
    db = sqlite3.connect(path, timeout=DATABASE_BUSY_TIMEOUT, autocommit=True)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            # IF NOT EXISTS keeps concurrent first opens safe.
            db.executescript(_schema_script())
        elif version != SCHEMA_VERSION:
            raise sqlite3.DatabaseError(
                f"Database schema version {version} is not supported; this "
                f"version of gleanerd uses {SCHEMA_VERSION}. Move {path} aside "
                "and start again to create a new database."
            )
    except BaseException:
        db.close()
        raise
    return db


def save_source(db: sqlite3.Connection, source: Source) -> None:
    written = db.execute(
        """
        INSERT INTO sources (id, kind, native_identity, enabled, cursor, last_successful_fetch, title, tag)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (id) DO UPDATE SET
            enabled = excluded.enabled,
            cursor = COALESCE(excluded.cursor, sources.cursor),
            last_successful_fetch = COALESCE(excluded.last_successful_fetch, sources.last_successful_fetch),
            title = COALESCE(excluded.title, sources.title),
            -- A saved tag stays, so a renamed channel keeps the owner's tag.
            tag = COALESCE(sources.tag, excluded.tag)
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
            default_source_tag(source.id, source.title),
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
               sources.last_successful_fetch, sources.tag, fetch_failures.error, fetch_failures.retry_at,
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
            tag=row["tag"],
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


def _links_json(links: tuple[str, ...]) -> str | None:
    return json.dumps(list(links)) if links else None


def save_publication(db: sqlite3.Connection, publication: Publication) -> bool:
    """Preserve the exact text of an exported source for future comparisons."""
    if publication.album is not None:
        return albums.store_member(db, publication, _UNARCHIVED_SOURCE)
    updated_at = _as_utc(publication.source_updated_at)
    written = db.execute(
        f"""
        INSERT INTO publications (
            source_id, native_id, original_url, published_at, retrieved_at,
            text, text_hash, language, forward_reference, source_updated_at, has_media,
            forward_title, links
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (source_id, native_id) DO UPDATE SET
            original_url = excluded.original_url,
            published_at = excluded.published_at,
            retrieved_at = excluded.retrieved_at,
            text = excluded.text,
            text_hash = excluded.text_hash,
            language = excluded.language,
            forward_reference = excluded.forward_reference,
            forward_title = excluded.forward_title,
            links = excluded.links,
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
            publication.forward_title,
            _links_json(publication.links),
        ),
    ).rowcount
    if not written:
        # A re-read of the same text fills in the links without a new revision.
        db.execute(
            f"""
            UPDATE publications SET links = ?
            WHERE source_id = ? AND native_id = ? AND text = ? AND links IS NOT ?
              AND {_UNARCHIVED_SOURCE}
            """,
            (
                links := _links_json(publication.links),
                publication.source_id,
                publication.native_id,
                publication.text,
                links,
            ),
        )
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
        forward_title=row["forward_title"],
        source_updated_at=_parse_time(row["source_updated_at"]),
        has_media=None if row["has_media"] is None else bool(row["has_media"]),
        links=tuple(json.loads(row["links"] or "[]")),
    )


def record_candidate_age(
    db: sqlite3.Connection, item: PendingPublication, story_id: str, role: str
) -> None:
    """Record how old a story was when a first revision was compared with or joined it.

    Edits are compared with their own story whatever the lookback, so only
    first revisions count. A story without a first version is not measured.
    """
    if item.revision != 1:
        return
    first = first_story_update(db, story_id)
    root = get_publication(db, first.publication_id) if first else None
    if root is None:
        return
    incoming, origin = item.publication, root.publication
    published = (
        int((incoming.published_at - origin.published_at).total_seconds())
        if incoming.published_at and origin.published_at
        else None
    )
    db.execute(
        """
        INSERT OR REPLACE INTO candidate_ages (
            publication_id, story_id, role, retrieved_age_seconds,
            published_age_seconds
        ) VALUES (?, ?, ?, ?, ?)
        """,
        (
            item.id,
            story_id,
            role,
            int((incoming.retrieved_at - origin.retrieved_at).total_seconds()),
            published,
        ),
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
            matched = excluded.matched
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


def record_processing_time(
    db: sqlite3.Connection, publication_id: int, revision: int, elapsed_ms: int
) -> None:
    with write_transaction(db):
        db.execute(
            """INSERT OR REPLACE INTO processing_times
            (publication_id, revision, elapsed_ms) VALUES (?, ?, ?)""",
            (publication_id, revision, elapsed_ms),
        )


def forward_related_member(
    db: sqlite3.Connection,
    *,
    forwarded: str | None,
    own_link: str | None,
    since: datetime,
) -> PendingPublication | None:
    """Return a recent story member that Telegram marks as the same post.

    It is the post a publication forwards, another forward of that post, or a
    forward of the publication itself.
    """
    row = db.execute(
        """
        SELECT p.* FROM publications p
        JOIN story_sources s ON s.publication_id = p.id
        LEFT JOIN sources origin ON origin.id = p.source_id AND origin.kind = 'telegram'
        WHERE p.processing_state = 'processed' AND p.skip_reason IS NULL
          AND p.retrieved_at >= :since
          AND (p.forward_reference IN (:forwarded, :own_link)
               OR 'https://t.me/c/' || origin.native_identity || '/' || p.native_id
                  = :forwarded)
        ORDER BY p.id LIMIT 1
        """,
        {"since": _as_utc(since), "forwarded": forwarded, "own_link": own_link},
    ).fetchone()
    if row is None:
        return None
    return PendingPublication(row["id"], row["revision"], _publication(row))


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


def source_tags(db: sqlite3.Connection) -> dict[str, str]:
    return dict(db.execute("SELECT id, tag FROM sources WHERE tag IS NOT NULL"))


def set_source_tag(db: sqlite3.Connection, source_id: str, tag: str) -> None:
    """Rename a source's hashtag; the tag must already be normalized."""
    with write_transaction(db):
        if not db.execute(
            "UPDATE sources SET tag = ? WHERE id = ?", (tag, source_id)
        ).rowcount:
            raise ValueError(
                f"Unknown source '{source_id}'. Run --status to list source keys."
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


def read_mark_targets(
    db: sqlite3.Connection, destination: str, export_key: str
) -> dict[str, tuple[int, int]]:
    """Telegram sources to mark read for one export to an output channel.

    Maps a source to its channel ID and the newest of its posts behind any
    story or rejected publication of that export, album members included. Sources already marked that far are left out. Telegram marks a
    channel read up to one post, as opening the newest original would.
    """
    rows = db.execute(
        """
        WITH sent AS (
            SELECT ss.publication_id
            FROM delivery_updates du
            JOIN deliveries d
              ON d.destination = du.destination AND d.delivery_key = du.delivery_key
            JOIN story_sources ss ON ss.story_id = du.story_id
            WHERE d.destination = :destination AND d.status = 'sent'
              AND d.edition_key = :export
            UNION
            SELECT dt.publication_id
            FROM delivery_trash dt
            JOIN deliveries d
              ON d.destination = dt.destination AND d.delivery_key = dt.delivery_key
            WHERE d.destination = :destination AND d.status = 'sent'
              AND d.edition_key = :export
        ),
        posts AS (
            SELECT p.source_id, CAST(p.native_id AS INTEGER) AS message_id
            FROM sent JOIN publications p ON p.id = sent.publication_id
            UNION ALL
            SELECT m.source_id, m.message_id
            FROM sent
            JOIN publications p ON p.id = sent.publication_id
            JOIN telegram_album_members m
              ON m.source_id = p.source_id AND m.anchor = p.native_id
        )
        SELECT posts.source_id, s.native_identity, max(posts.message_id) AS mark
        FROM posts
        JOIN sources s ON s.id = posts.source_id AND s.kind = 'telegram'
        LEFT JOIN telegram_read_marks r ON r.source_id = posts.source_id
        GROUP BY posts.source_id
        HAVING mark > 0 AND (max(r.message_id) IS NULL OR mark > max(r.message_id))
        """,
        {"destination": destination, "export": export_key},
    )
    return {
        source_id: (int(channel), int(mark))
        for source_id, channel, mark in rows
        if str(channel).isdecimal()
    }


def summary_export(
    db: sqlite3.Connection, destination: int, summary_message_id: int
) -> str | None:
    """The export whose summary is this message; None once it was deleted."""
    row = db.execute(
        """SELECT export_key FROM channel_exports
        WHERE destination = ? AND summary_message_id = ? AND deleted_at IS NULL""",
        (str(destination), summary_message_id),
    ).fetchone()
    return row[0] if row else None


def exports_through(
    db: sqlite3.Connection, destination: int, summary_message_id: int
) -> list[tuple[str, int]]:
    """Undeleted exports of a channel finished no later than this summary's.

    Each export with its summary message, oldest first and this one last.
    """
    return [
        (row[0], row[1])
        for row in db.execute(
            """SELECT c.export_key, c.summary_message_id
            FROM channel_exports c JOIN channel_exports p
              ON p.destination = c.destination AND p.summary_message_id = :summary
            WHERE c.destination = :destination AND p.deleted_at IS NULL
              AND c.deleted_at IS NULL AND c.summary_message_id IS NOT NULL
              AND c.finished_at <= p.finished_at
            ORDER BY c.summary_message_id = :summary, c.finished_at, c.rowid""",
            {"destination": str(destination), "summary": summary_message_id},
        )
    ]


def mark_export_read(
    db: sqlite3.Connection, destination: int, export_key: str, read_at: str
) -> None:
    with write_transaction(db):
        db.execute(
            """UPDATE channel_exports SET read_at = coalesce(read_at, ?)
            WHERE destination = ? AND export_key = ?""",
            (read_at, str(destination), export_key),
        )


def export_message_ids(
    db: sqlite3.Connection, destination: int, export_key: str
) -> tuple[int, ...]:
    """The output messages of one export, album members included."""
    if export_key.startswith("test:"):
        return tuple(
            sorted(
                {
                    message_id
                    for (message_ids,) in db.execute(
                        """SELECT message_ids FROM telegram_test_parts
                WHERE destination = ? AND message_ids IS NOT NULL""",
                        (str(destination),),
                    )
                    for message_id in json.loads(message_ids)
                }
            )
        )
    ids: set[int] = set()
    for message_ids, message_id in db.execute(
        """SELECT message_ids, message_id FROM deliveries
        WHERE destination = ? AND edition_key = ? AND status = 'sent'""",
        (str(destination), export_key),
    ):
        ids.update(json.loads(message_ids) if message_ids else ())
        if message_id is not None:
            ids.add(message_id)
    return tuple(sorted(ids))


def first_message_id(db: sqlite3.Connection, destination: int) -> int | None:
    """The oldest news message in a channel's exports that are not deleted."""
    exports = db.execute(
        """SELECT export_key FROM channel_exports
        WHERE destination = ? AND deleted_at IS NULL""",
        (str(destination),),
    ).fetchall()
    return min(
        (
            message_id
            for (export_key,) in exports
            for message_id in export_message_ids(db, destination, export_key)
        ),
        default=None,
    )


def mark_export_deleted(
    db: sqlite3.Connection,
    destination: int,
    export_key: str,
    message_ids: Iterable[int],
    deleted_at: str,
) -> None:
    """Record a removed export; its reactions stay, but are no longer read."""
    with write_transaction(db):
        db.execute(
            """UPDATE channel_exports SET deleted_at = ?
            WHERE destination = ? AND export_key = ?""",
            (deleted_at, str(destination), export_key),
        )
        db.executemany(
            """UPDATE telegram_reaction_targets SET active = 0
            WHERE destination = ? AND message_id = ?""",
            ((str(destination), mid) for mid in message_ids),
        )
        if export_key.startswith("test:"):
            db.execute(
                "DELETE FROM telegram_test_parts WHERE destination = ?",
                (str(destination),),
            )
            db.execute(
                "DELETE FROM channel_exports WHERE destination = ? AND export_key = ?",
                (str(destination), export_key),
            )


def record_problem(
    db: sqlite3.Connection,
    kind: str,
    message: str,
    *,
    occurred_at: datetime,
    destination: int | None = None,
) -> None:
    """Journal a problem for the owner; it is also printed to the log."""
    where = f" in channel {destination}" if destination is not None else ""
    log(
        kind, f"Problem ({kind}){where}: {message}", level="WARN", source_id=destination
    )
    db.execute(
        """INSERT INTO problems (occurred_at, destination, kind, message)
        VALUES (?, ?, ?, ?)""",
        (
            occurred_at.astimezone(UTC).isoformat(),
            None if destination is None else str(destination),
            kind,
            message,
        ),
    )


def claim_problems(
    db: sqlite3.Connection, destination: int, *, reported_at: datetime
) -> list[tuple[str, int, str]]:
    """Unreported problems for a channel's summary, grouped by kind.

    Returns ``(kind, count, latest message)`` and marks them reported.
    """
    key = str(destination)
    rows = db.execute(
        """SELECT kind, count(*), (
               SELECT message FROM problems q
               WHERE q.kind = p.kind AND q.reported_at IS NULL
                 AND (q.destination IS NULL OR q.destination = ?)
               ORDER BY q.id DESC LIMIT 1)
        FROM problems p
        WHERE reported_at IS NULL AND (destination IS NULL OR destination = ?)
        GROUP BY kind ORDER BY min(id)""",
        (key, key),
    ).fetchall()
    db.execute(
        """UPDATE problems SET reported_at = ?
        WHERE reported_at IS NULL AND (destination IS NULL OR destination = ?)""",
        (reported_at.astimezone(UTC).isoformat(), key),
    )
    return [(kind, count, message) for kind, count, message in rows]


def save_read_mark(
    db: sqlite3.Connection, source_id: str, message_id: int, marked_at: str
) -> None:
    with write_transaction(db):
        db.execute(
            """INSERT INTO telegram_read_marks (source_id, message_id, marked_at)
            VALUES (?, ?, ?)
            ON CONFLICT (source_id) DO UPDATE SET
                message_id = max(message_id, excluded.message_id),
                marked_at = excluded.marked_at""",
            (source_id, message_id, marked_at),
        )


def refresh_reaction_examples(
    db: sqlite3.Connection, destinations: Mapping[str, object]
) -> None:
    """Keep one example per story version the owner marked 👍 in its topic's channel.

    An example whose latest reaction is no longer 👍 is dropped.
    """
    rows = db.execute(
        """
        SELECT t.destination, t.story_id, t.number, u.excerpt,
               s.topic AS primary_topic, o.reaction
        FROM telegram_reaction_targets t
        JOIN story_updates u ON u.story_id = t.story_id AND u.number = t.number
        JOIN stories s ON s.id = t.story_id
        JOIN telegram_reaction_observations o ON o.id = (
            SELECT max(id) FROM telegram_reaction_observations
            WHERE destination = t.destination AND message_id = t.message_id
        )
        WHERE t.story_id IS NOT NULL AND t.is_test = 0
        """
    ).fetchall()
    liked = {
        (row["primary_topic"], row["story_id"], row["number"]): row["excerpt"]
        for row in rows
        if row["reaction"] == "👍"
        and str(destinations.get(row["primary_topic"])) == row["destination"]
    }
    with write_transaction(db):
        for topic, story_id, number in [
            tuple(row)
            for row in db.execute(
                """SELECT topic, story_id, number FROM topic_examples
                WHERE origin = 'reaction'"""
            )
        ]:
            if (topic, story_id, number) not in liked:
                db.execute(
                    """DELETE FROM topic_examples
                    WHERE topic = ? AND story_id = ? AND number = ?""",
                    (topic, story_id, number),
                )
        db.executemany(
            """INSERT INTO topic_examples (topic, text, origin, story_id, number)
            VALUES (?, ?, 'reaction', ?, ?) ON CONFLICT DO NOTHING""",
            (
                (topic, text, story_id, number)
                for (topic, story_id, number), text in liked.items()
            ),
        )


def topic_example_vectors(
    db: sqlite3.Connection,
    topics: Iterable[str],
    model: str,
    embed: Callable[[list[str]], list[list[float]]],
) -> dict[str, list[list[float]]]:
    """Example vectors by topic, embedding and caching the ones still missing."""
    wanted = tuple(topics)
    if not wanted:
        return {}
    marks = ",".join("?" * len(wanted))
    rows = db.execute(
        f"""SELECT id, topic, text, embedding_model, vector FROM topic_examples
        WHERE topic IN ({marks}) ORDER BY id""",
        wanted,
    ).fetchall()
    missing = [
        row for row in rows if row["embedding_model"] != model or not row["vector"]
    ]
    if missing:
        vectors = embed([row["text"] for row in missing])
        with write_transaction(db):
            db.executemany(
                "UPDATE topic_examples SET embedding_model = ?, vector = ? WHERE id = ?",
                (
                    (model, json.dumps(vector), row["id"])
                    for row, vector in zip(missing, vectors, strict=True)
                ),
            )
        fresh = {
            row["id"]: vector for row, vector in zip(missing, vectors, strict=True)
        }
    else:
        fresh = {}
    examples: dict[str, list[list[float]]] = {}
    for row in rows:
        vector = fresh.get(row["id"]) or json.loads(row["vector"])
        examples.setdefault(row["topic"], []).append(vector)
    return examples
