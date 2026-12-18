import json
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path
from sqlite3 import Connection, Row

from gleanerd.config import ConfigError, Destination
from gleanerd.diagnostics import log
from gleanerd.export.telegram import (
    DigestPart,
    RejectDelivery,
    RetryDelivery,
    Sender,
    StoryVersion,
    TelegramAuthenticationError,
    UncertainDelivery,
)
from gleanerd.reactions import register_reaction_target, register_rejected_target
from gleanerd.storage import record_problem, write_transaction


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
    # Seconds Telegram asked to wait; the run stopped there.
    wait: int = 0

    def __add__(self, other: DispatchResult) -> DispatchResult:
        return DispatchResult(
            self.sent + other.sent,
            self.retried + other.retried,
            self.uncertain + other.uncertain,
            self.rejected + other.rejected,
            max(self.wait, other.wait),
        )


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


def with_attachments(
    media: Mapping[StoryVersion, tuple[int, tuple[int, ...]]],
    parts: Sequence[DigestPart],
) -> list[DigestPart]:
    """Attach available media to their article so the article becomes the caption."""
    result = []
    for part in parts:
        albums = [media[version] for version in part.updates if version in media]
        if albums and len(part.updates) != 1:
            raise ValueError("A captioned attachment requires one article.")
        result.append(replace(part, album=albums[0]) if albums else part)
    return result


def stage_edition(
    db: Connection, key: str, parts: Sequence[DigestPart], *, now: datetime
) -> bool:
    with write_transaction(db):
        # A stale preview must not reserve an archived or already staged version.
        for part in parts:
            for version in part.updates:
                if db.execute(
                    """
                    SELECT 1 FROM story_updates u LEFT JOIN delivery_updates d
                    USING (story_id, number)
                    WHERE u.story_id=? AND u.number=?
                      AND (u.shown_at IS NOT NULL OR d.delivery_key IS NOT NULL)
                    """,
                    version,
                ).fetchone():
                    return False
            for publication in part.rejected:
                if db.execute(
                    "SELECT 1 FROM delivery_trash WHERE publication_id=? AND revision=?",
                    publication,
                ).fetchone():
                    return False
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
            if part.album is not None:
                if len(part.updates) != 1:
                    raise ValueError("A captioned attachment requires one article.")
                peer, ids = part.album
                db.execute(
                    "INSERT INTO delivery_albums VALUES (?,?,?,?)",
                    (str(part.destination), part_key, peer, json.dumps(ids)),
                )
            db.executemany(
                "INSERT INTO delivery_trash VALUES (?, ?, ?, ?)",
                (
                    (publication, revision, str(part.destination), part_key)
                    for publication, revision in part.rejected
                ),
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


def _routes_match(row: Row, routes: Mapping[str, Destination]) -> bool:
    return bool(row["topic"]) and str(routes.get(row["topic"])) == row["destination"]


def preview_pending_deliveries(
    db: Connection, now: datetime, routes: Mapping[str, Destination]
) -> list[Delivery]:
    rows = db.execute(
        """
        SELECT part.* FROM deliveries AS part
        WHERE part.edition_key IS NOT NULL AND part.status = 'pending'
          AND (part.retry_at IS NULL OR part.retry_at <= ?)
          AND NOT EXISTS (
              SELECT 1 FROM deliveries AS earlier
              WHERE earlier.destination = part.destination AND earlier.rowid < part.rowid
                AND earlier.edition_key IS NOT NULL AND earlier.status = 'pending'
                AND earlier.retry_at > ?
          )
        ORDER BY part.rowid LIMIT 100
        """,
        (_timestamp(now), _timestamp(now)),
    )
    return [_delivery(row) for row in rows if _routes_match(row, routes)]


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


def reject_changed_routes(db: Connection, routes: Mapping[str, Destination]) -> int:
    rejected = 0
    with write_transaction(db):
        rows = list(
            db.execute("""
            SELECT DISTINCT topic, destination FROM deliveries
            WHERE status = 'pending' AND edition_key IS NOT NULL
        """)
        )
        for row in rows:
            if not _routes_match(row, routes):
                rejected += db.execute(
                    """
                    UPDATE deliveries SET status = 'rejected', retry_at = NULL,
                        error = 'The configured Telegram destination changed.'
                    WHERE topic = ? AND destination = ? AND status = 'pending' AND edition_key IS NOT NULL
                    """,
                    (row["topic"], row["destination"]),
                ).rowcount
    return rejected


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


def _next_delivery(
    db: Connection, now: datetime, *, after_summaries: bool = False
) -> Row | None:
    """The next part to send, in order per channel.

    With ``after_summaries`` a new export to a channel also waits until the
    previous export's summary is in place, so a summary stays below its news.
    """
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
          AND NOT (? AND EXISTS (
              SELECT 1 FROM deliveries AS earlier
              WHERE earlier.destination = part.destination AND earlier.rowid < part.rowid
                AND earlier.edition_key IS NOT NULL
                AND earlier.edition_key != part.edition_key
                AND earlier.status = 'sent'
                AND NOT EXISTS (
                    SELECT 1 FROM channel_exports AS closed
                    WHERE closed.destination = earlier.destination
                      AND closed.export_key = earlier.edition_key
                      AND (closed.summary_status != 'pending' OR closed.deleted_at IS NOT NULL)
                )
          ))
        ORDER BY part.rowid LIMIT 1
        """,
        (_timestamp(now), after_summaries),
    ).fetchone()


def ready_to_send(
    db: Connection, now: datetime, *, after_summaries: bool = False
) -> bool:
    return _next_delivery(db, now, after_summaries=after_summaries) is not None


def check_album_copyable(
    db: Connection, peer_id: int, message_ids: tuple[int, ...]
) -> None:
    if db.execute(
        """SELECT 1 FROM telegram_album_members
        WHERE peer_id=? AND message_id IN (SELECT value FROM json_each(?))
          AND blocked_reason IS NOT NULL""",
        (peer_id, json.dumps(message_ids)),
    ).fetchone():
        raise RejectDelivery("Album media is no longer available for copying.")


def send_captioned_part(
    db: Connection,
    sender: Sender,
    destination: Destination,
    html: str,
    album: tuple[int, tuple[int, ...]],
) -> tuple[tuple[int, ...], str | None]:
    """Send an article as a media caption, falling back only on rejection."""
    peer, ids = album
    try:
        check_album_copyable(db, peer, ids)
        send_captioned_media = getattr(sender, "send_captioned_media", None)
        if send_captioned_media is None:
            raise RejectDelivery("The sender cannot send captioned media.")
        return send_captioned_media(destination, peer, ids, html), None
    except RejectDelivery:
        return (
            sender.send(destination, html),
        ), "Media rejected. Article sent as text."


def dispatch_pending(
    db: Connection,
    sender: Sender,
    *,
    clock: Callable[[], datetime],
    limit: int = 100,
    after_summaries: bool = False,
    sleep: Callable[[float], None] | None = None,
    title_for: Callable[[Destination], str | None] | None = None,
) -> DispatchResult:
    """Drain up to ``limit`` ready parts while holding the exclusive export lock.

    A Telegram wait limits the whole account: with ``sleep`` the run waits
    exactly as long as Telegram asks and goes on with the same part; without
    it the run stops there and the part waits for a later run. Failures
    without a stated wait back off longer with each attempt.
    """
    sent = retried = uncertain = rejected = wait = handled = 0
    while handled < limit:
        with write_transaction(db):
            row = _next_delivery(db, clock(), after_summaries=after_summaries)
            if row is None:
                break
            db.execute(
                "UPDATE deliveries SET status = 'sending', attempts = attempts + 1 WHERE rowid = ?",
                (row["rowid"],),
            )
        part = _delivery(row)
        media_error = None
        try:
            media = db.execute(
                """SELECT peer_id, message_ids FROM delivery_albums
                WHERE destination=? AND delivery_key=?""",
                (str(part.destination), part.key),
            ).fetchone()
            if media is None:
                message_ids = (sender.send(part.destination, part.html),)
            else:
                source_ids = tuple(json.loads(media["message_ids"]))
                ids, media_error = send_captioned_part(
                    db,
                    sender,
                    part.destination,
                    part.html,
                    (media["peer_id"], source_ids),
                )
                if media_error is None and len(ids) != len(source_ids):
                    raise UncertainDelivery(
                        "Telegram confirmed only part of the captioned media."
                    )
                message_ids = ids
        except TelegramAuthenticationError as error:
            _finish(db, part, "pending", error=str(error))
            raise ConfigError(str(error)) from None
        except RetryDelivery as error:
            seconds = error.retry_after or min(60 * 2 ** min(part.attempts, 6), 3600)
            retry_at = clock() + timedelta(seconds=seconds)
            _finish(db, part, "pending", error=str(error), retry_at=retry_at)
            if error.retry_after:
                wait += error.retry_after
                if sleep is None:
                    retried += 1
                    break
                log(
                    "export_delivery",
                    f"Telegram asked to wait {error.retry_after} s sending part "
                    f"'{part.key}' to channel {part.destination}; the export goes "
                    f"on after it. {error}",
                    level="WARN",
                    source_id=part.destination,
                    source_title=title_for(part.destination) if title_for else None,
                )
                sleep(error.retry_after)
                continue
            retried += 1
            with write_transaction(db):
                record_problem(
                    db,
                    "send_backoff",
                    f"Part '{part.key}': {error} Attempt {part.attempts + 1}, "
                    f"next try in {seconds // 60} min.",
                    occurred_at=clock(),
                    destination=int(part.destination),
                )
        except RejectDelivery as error:
            _finish(db, part, "rejected", error=str(error))
            log(
                "export_delivery",
                f"Part '{part.key}' for channel {part.destination} was rejected "
                f"and will not be retried. {error}",
                level="ERROR",
                source_id=part.destination,
                source_title=title_for(part.destination) if title_for else None,
            )
            rejected += 1
        except UncertainDelivery as error:
            _finish(db, part, "uncertain", error=str(error))
            log(
                "export_delivery",
                f"Part '{part.key}' for channel {part.destination} may or may not "
                f"have been sent; check the channel. {error}",
                level="ERROR",
                source_id=part.destination,
                source_title=title_for(part.destination) if title_for else None,
            )
            uncertain += 1
        else:
            _finish(
                db,
                part,
                "sent",
                error=media_error,
                message_ids=message_ids,
                shown_at=clock(),
            )
            sent += 1
            rejected += media_error is not None
        handled += 1
    return DispatchResult(sent, retried, uncertain, rejected, wait)


def _finish(
    db: Connection,
    part: Delivery,
    status: str,
    *,
    error: str | None = None,
    retry_at: datetime | None = None,
    message_ids: tuple[int, ...] = (),
    shown_at: datetime | None = None,
) -> None:
    with write_transaction(db):
        db.execute(
            """
            UPDATE deliveries
            SET status = ?, retry_at = ?, error = ?, message_id = ?, message_ids = ?
            WHERE destination = ? AND delivery_key = ? AND status = 'sending'
            """,
            (
                status,
                _timestamp(retry_at) if retry_at else None,
                error,
                message_ids[0] if message_ids else None,
                json.dumps(list(message_ids)) if message_ids else None,
                str(part.destination),
                part.key,
            ),
        )
        if shown_at is not None:
            versions = tuple(
                (row[0], row[1])
                for row in db.execute(
                    """
                    SELECT story_id, number FROM delivery_updates
                    WHERE destination = ? AND delivery_key = ?
                    """,
                    (str(part.destination), part.key),
                )
            )
            register_reaction_target(db, part.destination, message_ids, versions)
            rejected = tuple(
                (row[0], row[1])
                for row in db.execute(
                    """
                    SELECT publication_id, revision FROM delivery_trash
                    WHERE destination = ? AND delivery_key = ?
                    """,
                    (str(part.destination), part.key),
                )
            )
            register_rejected_target(db, part.destination, message_ids, rejected)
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
