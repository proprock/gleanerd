from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path
from sqlite3 import Connection, Row

from gleanerd.config import ConfigError, Destination
from gleanerd.export.telegram import (
    DigestPart,
    RejectDelivery,
    RetryDelivery,
    Sender,
    UncertainDelivery,
)
from gleanerd.storage import write_transaction


@dataclass(frozen=True)
class Delivery:
    destination: Destination
    key: str
    topic: str
    html: str
    status: str
    message_id: int | None
    attempts: int
    error: str | None


@dataclass(frozen=True)
class DispatchResult:
    sent: int = 0
    retried: int = 0
    uncertain: int = 0
    rejected: int = 0


@contextmanager
def export_lock(data_dir: Path) -> Generator[None]:
    # The OS releases the lock if the sending process exits.
    with (data_dir / "telegram-export.lock").open("a") as lock:
        try:
            flock(lock, LOCK_EX | LOCK_NB)
        except BlockingIOError:
            raise ConfigError(
                "Another process is already exporting to Telegram."
            ) from None
        yield


def edition_exists(db: Connection, key: str) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM delivery_editions WHERE edition_key = ?", (key,)
        ).fetchone()
        is not None
    )


def stage_edition(
    db: Connection, key: str, parts: Sequence[DigestPart], *, now: datetime
) -> bool:
    with write_transaction(db):
        created = db.execute(
            "INSERT INTO delivery_editions VALUES (?, ?) ON CONFLICT DO NOTHING",
            (key, _timestamp(now)),
        ).rowcount
        if not created:
            return False
        for number, part in enumerate(parts, 1):
            part_key = f"{key}/{number}"
            db.execute(
                """
                INSERT INTO deliveries (destination, delivery_key, payload, edition_key, part_number, topic)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (str(part.destination), part_key, part.html, key, number, part.topic),
            )
            db.executemany(
                "INSERT INTO delivery_updates (story_id, number, destination, delivery_key) VALUES (?, ?, ?, ?)",
                (
                    (story, version, str(part.destination), part_key)
                    for story, version in part.updates
                ),
            )
    return True


def edition_deliveries(db: Connection, key: str) -> list[Delivery]:
    rows = db.execute(
        "SELECT * FROM deliveries WHERE edition_key = ? ORDER BY part_number", (key,)
    )
    return [_delivery(row) for row in rows]


def _delivery(row: Row) -> Delivery:
    dest = row["destination"]
    destination = dest if dest.startswith("@") else int(dest)
    return Delivery(
        destination,
        row["delivery_key"],
        row["topic"],
        row["payload"],
        row["status"],
        row["message_id"],
        row["attempts"],
        row["error"],
    )


def recover_inflight(db: Connection) -> int:
    """Recover interrupted sends while holding the exclusive export lock."""
    return db.execute(
        """
        UPDATE deliveries SET status = 'uncertain', error = 'Interrupted while sending.'
        WHERE status = 'sending' AND edition_key IS NOT NULL
        """
    ).rowcount


def delivery_status(db: Connection) -> tuple[dict[str, int], list[Delivery]]:
    counts = dict(db.execute("SELECT status, COUNT(*) FROM deliveries GROUP BY status"))
    issues = [
        _delivery(row)
        for row in db.execute("""
            SELECT * FROM deliveries WHERE status IN ('uncertain', 'rejected')
            AND edition_key IS NOT NULL ORDER BY rowid
        """)
    ]
    return counts, issues


def _next_delivery(db: Connection, now: datetime) -> Row | None:
    return db.execute(
        """
        SELECT part.rowid, part.* FROM deliveries AS part
        WHERE part.edition_key IS NOT NULL AND part.status = 'pending'
          AND (part.retry_at IS NULL OR part.retry_at <= ?)
          AND NOT EXISTS (
              SELECT 1 FROM deliveries AS earlier
              WHERE earlier.destination = part.destination AND earlier.rowid < part.rowid
                AND earlier.edition_key IS NOT NULL AND earlier.status IN ('pending', 'sending')
          )
        ORDER BY part.rowid LIMIT 1
        """,
        (_timestamp(now),),
    ).fetchone()


def ready_to_send(db: Connection, now: datetime) -> bool:
    return _next_delivery(db, now) is not None


def dispatch_pending(
    db: Connection, sender: Sender, *, clock: Callable[[], datetime], limit: int = 100
) -> DispatchResult:
    """Drain ready parts while holding the exclusive export lock."""
    sent = retried = uncertain = rejected = 0
    for _ in range(limit):
        with write_transaction(db):
            row = _next_delivery(db, clock())
            if row is None:
                break
            db.execute(
                "UPDATE deliveries SET status = 'sending', attempts = attempts + 1 WHERE rowid = ?",
                (row["rowid"],),
            )
        part = _delivery(row)
        try:
            message_id = sender.send(part.destination, part.html)
        except RetryDelivery as error:
            seconds = min(60 * 2 ** min(part.attempts, 6), 3600)
            retry_at = clock() + timedelta(seconds=max(seconds, error.retry_after))
            _finish(db, part, "pending", error=str(error), retry_at=retry_at)
            retried += 1
        except RejectDelivery as error:
            _finish(db, part, "rejected", error=str(error))
            rejected += 1
        except UncertainDelivery as error:
            _finish(db, part, "uncertain", error=str(error))
            uncertain += 1
        else:
            _finish(db, part, "sent", message_id=message_id, shown_at=clock())
            sent += 1
    return DispatchResult(sent, retried, uncertain, rejected)


def _finish(
    db: Connection,
    part: Delivery,
    status: str,
    *,
    error: str | None = None,
    retry_at: datetime | None = None,
    message_id: int | None = None,
    shown_at: datetime | None = None,
) -> None:
    with write_transaction(db):
        db.execute(
            """
            UPDATE deliveries SET status = ?, retry_at = ?, error = ?, message_id = ?
            WHERE destination = ? AND delivery_key = ? AND status = 'sending'
            """,
            (
                status,
                _timestamp(retry_at) if retry_at else None,
                error,
                message_id,
                str(part.destination),
                part.key,
            ),
        )
        if shown_at is not None:
            db.execute(
                """
                UPDATE story_updates SET shown_at = ? WHERE shown_at IS NULL AND (story_id, number) IN (
                    SELECT story_id, number FROM delivery_updates WHERE destination = ? AND delivery_key = ?
                )
                """,
                (_timestamp(shown_at), str(part.destination), part.key),
            )


def _timestamp(value: datetime) -> str:
    if value.utcoffset() is None:
        raise ValueError("Delivery timestamps must include a time zone.")
    return value.astimezone(UTC).isoformat(timespec="microseconds")
