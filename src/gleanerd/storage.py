import sqlite3
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

from gleanerd.publications import Publication

_SCHEMA = """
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
    update_number INTEGER NOT NULL CHECK (update_number > 0)
);

CREATE TABLE IF NOT EXISTS story_sources (
    publication_id INTEGER PRIMARY KEY REFERENCES publications(id),
    story_id TEXT NOT NULL REFERENCES stories(id),
    contribution TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS story_sources_story ON story_sources (story_id);

CREATE TABLE IF NOT EXISTS deliveries (
    destination TEXT NOT NULL,
    delivery_key TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'sending', 'sent', 'uncertain')),
    message_id INTEGER,
    PRIMARY KEY (destination, delivery_key)
);

PRAGMA user_version = 2;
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


@dataclass(frozen=True)
class PendingPublication:
    id: int
    revision: int
    publication: Publication


@dataclass(frozen=True)
class Story:
    id: str
    description: str
    topic: str
    relevance: float
    update_number: int


def open_database(path: Path) -> sqlite3.Connection:
    """Open or initialize the application database; the caller closes it."""
    db = sqlite3.connect(path, autocommit=True)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            db.executescript(_SCHEMA)
        elif version == 1:
            with _write_transaction(db):
                if db.execute("PRAGMA user_version").fetchone()[0] == 1:
                    db.execute(
                        "ALTER TABLE publications ADD COLUMN source_updated_at TEXT"
                    )
                    db.execute("PRAGMA user_version = 2")
        elif version != 2:
            raise sqlite3.DatabaseError(
                f"Unsupported database schema version {version}. "
                "Use a compatible version of gleanerd."
            )
    except BaseException:
        db.close()
        raise
    return db


def save_source(db: sqlite3.Connection, source: Source) -> None:
    written = db.execute(
        """
        INSERT INTO sources (id, kind, native_identity, enabled, cursor, last_successful_fetch)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (id) DO UPDATE SET
            enabled = excluded.enabled,
            cursor = COALESCE(excluded.cursor, sources.cursor),
            last_successful_fetch = COALESCE(excluded.last_successful_fetch, sources.last_successful_fetch)
        WHERE sources.kind = excluded.kind AND sources.native_identity = excluded.native_identity
        """,
        (
            source.id,
            source.kind,
            source.native_identity,
            source.enabled,
            source.cursor,
            _as_utc(source.last_successful_fetch),
        ),
    ).rowcount
    if not written:
        raise ValueError(
            "To change a source's kind or native identity, use a new source key."
        )


def save_publication(db: sqlite3.Connection, publication: Publication) -> bool:
    """Store an incoming item and report whether it is new or changed."""
    updated_at = _as_utc(publication.source_updated_at)
    written = db.execute(
        """
        INSERT INTO publications (
            source_id, native_id, original_url, published_at, retrieved_at,
            text, text_hash, language, forward_reference, source_updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (source_id, native_id) DO UPDATE SET
            original_url = excluded.original_url,
            published_at = excluded.published_at,
            retrieved_at = excluded.retrieved_at,
            text = excluded.text,
            text_hash = excluded.text_hash,
            language = excluded.language,
            forward_reference = excluded.forward_reference,
            source_updated_at = excluded.source_updated_at,
            revision = publications.revision + 1,
            processing_state = 'pending'
        WHERE publications.text <> excluded.text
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
        ),
    ).rowcount
    if not written and updated_at is not None:
        db.execute(
            """
            UPDATE publications SET source_updated_at = ?
            WHERE source_id = ? AND native_id = ? AND text = ?
              AND (source_updated_at IS NULL OR source_updated_at < ?)
            """,
            (
                updated_at,
                publication.source_id,
                publication.native_id,
                publication.text,
                updated_at,
            ),
        )
    return written == 1


def pending_publications(
    db: sqlite3.Connection, *, limit: int
) -> list[PendingPublication]:
    if limit < 1:
        raise ValueError("The pending publication limit must be positive.")
    rows = db.execute(
        "SELECT * FROM publications WHERE processing_state = 'pending' ORDER BY id LIMIT ?",
        (limit,),
    )
    return [
        PendingPublication(
            id=row["id"],
            revision=row["revision"],
            publication=Publication(
                source_id=row["source_id"],
                native_id=row["native_id"],
                text=row["text"],
                original_url=row["original_url"],
                published_at=(
                    datetime.fromisoformat(row["published_at"])
                    if row["published_at"] is not None
                    else None
                ),
                retrieved_at=datetime.fromisoformat(row["retrieved_at"]),
                language=row["language"],
                forward_reference=row["forward_reference"],
                source_updated_at=(
                    datetime.fromisoformat(row["source_updated_at"])
                    if row["source_updated_at"] is not None
                    else None
                ),
            ),
        )
        for row in rows
    ]


def save_processing_result(
    db: sqlite3.Connection,
    item: PendingPublication,
    story: Story,
    *,
    contribution: str,
) -> bool:
    """Commit a computed result, returning False if its pending revision changed."""
    with _write_transaction(db):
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
    return True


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
    with _write_transaction(db):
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
def _write_transaction(db: sqlite3.Connection) -> Generator[None]:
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
