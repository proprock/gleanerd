import json
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path
from sqlite3 import Connection, Row

from gleanerd.config import ConfigError, Destination
from gleanerd.export.telegram import (
    BotAuthenticationError,
    DigestPart,
    RejectDelivery,
    RetryDelivery,
    Sender,
    StoryVersion,
    UncertainDelivery,
)
from gleanerd.reactions import register_reaction_target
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


def read_draft(db: Connection, key: str, profile_key: str) -> list[DigestPart]:
    row = db.execute(
        "SELECT parts FROM edition_drafts WHERE edition_key = ? AND profile_key = ?",
        (key, profile_key),
    ).fetchone()
    if not row:
        return []
    return [
        DigestPart(
            part["topic"],
            part["destination"],
            part["html"],
            part["text_units"],
            tuple((story, number) for story, number in part["updates"]),
        )
        for part in json.loads(row["parts"])
    ]


def save_draft(
    db: Connection, key: str, profile_key: str, parts: Sequence[DigestPart]
) -> list[DigestPart]:
    with write_transaction(db):
        existing = read_draft(db, key, profile_key)
        if existing:
            return existing
        db.execute(
            """
            INSERT INTO edition_drafts (edition_key, profile_key, parts) VALUES (?, ?, ?)
            ON CONFLICT(edition_key) DO UPDATE SET profile_key = excluded.profile_key, parts = excluded.parts
            """,
            (
                key,
                profile_key,
                json.dumps([asdict(part) for part in parts], ensure_ascii=False),
            ),
        )
    return list(parts)


def clear_draft(db: Connection, key: str, profile_key: str) -> None:
    db.execute(
        "DELETE FROM edition_drafts WHERE edition_key = ? AND profile_key = ?",
        (key, profile_key),
    )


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
    *,
    captions: bool = False,
) -> list[DigestPart]:
    """Resolve media after draft lookup so late photos require no new summary."""
    result = []
    for part in parts:
        result.append(part)
        for position, version in enumerate(part.updates, 1):
            album = media.get(version)
            if album:
                if captions:
                    if len(part.updates) != 1:
                        raise ValueError("A captioned attachment requires one article.")
                    result[-1] = replace(part, album=album)
                    continue
                label = f"Article {position} · {len(album[1])} attachment(s)"
                result.append(
                    DigestPart(
                        part.topic, part.destination, label, len(label), (), album
                    )
                )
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
        created = db.execute(
            "INSERT INTO delivery_editions VALUES (?, ?) ON CONFLICT DO NOTHING",
            (key, _timestamp(now)),
        ).rowcount
        if not created:
            return False
        parent = None
        for number, part in enumerate(parts, 1):
            part_key = f"{key}/{number}"
            db.execute(
                """
                INSERT INTO deliveries (destination, delivery_key, payload, edition_key, part_number, topic)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (str(part.destination), part_key, part.html, key, number, part.topic),
            )
            if part.album is None or part.updates:
                parent = part_key
            if part.album is not None:
                if parent is None:
                    raise ValueError("An album requires a preceding article.")
                if len(part.updates) > 1:
                    raise ValueError("A captioned attachment requires one article.")
                peer, ids = part.album
                db.execute(
                    "INSERT INTO delivery_albums VALUES (?,?,?,?,?)",
                    (str(part.destination), part_key, parent, peer, json.dumps(ids)),
                )
            db.executemany(
                "INSERT INTO delivery_updates (story_id, number, destination, delivery_key) VALUES (?, ?, ?, ?)",
                (
                    (story, version, str(part.destination), part_key)
                    for story, version in part.updates
                ),
            )
        db.execute("DELETE FROM edition_drafts WHERE edition_key = ?", (key,))
    return True


def edition_deliveries(db: Connection, key: str) -> list[Delivery]:
    rows = db.execute(
        "SELECT * FROM deliveries WHERE edition_key = ? ORDER BY part_number", (key,)
    )
    return [_delivery(row) for row in rows]


def _routes_match(row: Row, routes: Mapping[str, Destination]) -> bool:
    # Commas are excluded from configured topic keys. Old rows hold one key.
    return bool(row["topic"]) and all(
        str(routes.get(topic)) == row["destination"]
        for topic in row["topic"].split(",")
    )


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
        media_error = None
        try:
            media = db.execute(
                """
                SELECT a.peer_id,a.message_ids,a.parent_key,p.status FROM delivery_albums a
                JOIN deliveries p ON p.destination=a.destination AND p.delivery_key=a.parent_key
                WHERE a.destination=? AND a.delivery_key=?
            """,
                (str(part.destination), part.key),
            ).fetchone()
            if media is None:
                message_ids = (sender.send(part.destination, part.html),)
            elif media["parent_key"] == part.key:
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
            else:
                if media["status"] != "sent":
                    raise RejectDelivery(
                        "Album skipped because the article was not confirmed."
                    )
                copy_album = getattr(sender, "copy_album", None)
                if copy_album is None:
                    raise RejectDelivery("The sender cannot copy Telegram albums.")
                ids = tuple(json.loads(media["message_ids"]))
                check_album_copyable(db, media["peer_id"], ids)
                copy_album_messages = getattr(sender, "copy_album_messages", None)
                if copy_album_messages is None:
                    message_ids = (copy_album(part.destination, media["peer_id"], ids),)
                else:
                    message_ids = copy_album_messages(
                        part.destination, media["peer_id"], ids
                    )
                    if len(message_ids) != len(ids):
                        raise UncertainDelivery(
                            "Telegram confirmed only part of the album."
                        )
        except BotAuthenticationError as error:
            _finish(db, part, "pending", error=str(error))
            raise ConfigError(str(error)) from None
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
    return DispatchResult(sent, retried, uncertain, rejected)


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
            UPDATE deliveries SET status = ?, retry_at = ?, error = ?, message_id = ?
            WHERE destination = ? AND delivery_key = ? AND status = 'sending'
            """,
            (
                status,
                _timestamp(retry_at) if retry_at else None,
                error,
                message_ids[0] if message_ids else None,
                str(part.destination),
                part.key,
            ),
        )
        if shown_at is not None:
            versions = tuple(
                (row[0], row[1])
                for row in db.execute(
                    """
                    SELECT u.story_id, u.number FROM delivery_updates u
                    WHERE u.destination = ? AND u.delivery_key = coalesce(
                        (SELECT parent_key FROM delivery_albums WHERE destination = ? AND delivery_key = ?), ?
                    )
                    """,
                    (str(part.destination), str(part.destination), part.key, part.key),
                )
            )
            register_reaction_target(db, part.destination, message_ids, versions)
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
