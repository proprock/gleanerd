"""Telegram album membership, grouped by source and Telegram's explicit group ID."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from sqlite3 import Connection

from gleanerd.publications import Publication

_SETTLE = timedelta(seconds=5)


def install(db: Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS telegram_album_members (
            source_id TEXT NOT NULL REFERENCES sources(id),
            group_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            peer_id INTEGER NOT NULL,
            caption TEXT NOT NULL,
            original_url TEXT NOT NULL,
            published_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            retrieved_at TEXT NOT NULL,
            forward_reference TEXT,
            blocked_reason TEXT,
            anchor TEXT,
            dirty INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY(source_id, message_id)
        )
    """)
    db.execute("""CREATE INDEX IF NOT EXISTS telegram_album_group
        ON telegram_album_members(source_id, group_id, message_id)""")
    db.execute("""CREATE INDEX IF NOT EXISTS telegram_album_anchor
        ON telegram_album_members(source_id, anchor)""")
    db.execute("""
        CREATE TABLE IF NOT EXISTS delivery_albums (
            destination TEXT NOT NULL, delivery_key TEXT NOT NULL,
            parent_key TEXT NOT NULL, peer_id INTEGER NOT NULL, message_ids TEXT NOT NULL,
            PRIMARY KEY(destination, delivery_key),
            FOREIGN KEY(destination,delivery_key) REFERENCES deliveries(destination,delivery_key),
            FOREIGN KEY(destination,parent_key) REFERENCES deliveries(destination,delivery_key)
        )
    """)


def store_member(db: Connection, item: Publication, unarchived: str) -> bool:
    assert item.album and item.original_url and item.published_at
    meta = item.album
    written = db.execute(
        f"""
        INSERT INTO telegram_album_members
            (source_id,group_id,message_id,peer_id,caption,original_url,published_at,
             updated_at,retrieved_at,forward_reference,blocked_reason)
        SELECT ?,?,?,?,?,?,?,?,?,?,?
        WHERE NOT EXISTS (
            SELECT 1 FROM telegram_album_members old
            JOIN publications ON publications.source_id=old.source_id
                AND publications.native_id=old.anchor
            WHERE old.source_id=? AND old.group_id=? AND NOT ({unarchived})
        )
        ON CONFLICT(source_id,message_id) DO UPDATE SET
          caption=excluded.caption, updated_at=excluded.updated_at,
          retrieved_at=excluded.retrieved_at, blocked_reason=excluded.blocked_reason,
          dirty=1
        WHERE group_id=excluded.group_id AND updated_at<=excluded.updated_at
          AND (caption<>excluded.caption OR updated_at<>excluded.updated_at
               OR blocked_reason IS NOT excluded.blocked_reason)
    """,
        (
            item.source_id,
            meta.group_id,
            int(item.native_id),
            meta.peer_id,
            item.text,
            item.original_url,
            item.published_at.astimezone(UTC).isoformat(),
            (item.source_updated_at or item.published_at).astimezone(UTC).isoformat(),
            item.retrieved_at.astimezone(UTC).isoformat(),
            item.forward_reference,
            meta.blocked_reason,
            item.source_id,
            meta.group_id,
        ),
    ).rowcount
    if not written and meta.blocked_reason:
        # Even a frozen article must honor restrictions before a media retry.
        db.execute(
            """UPDATE telegram_album_members SET blocked_reason=?
                      WHERE source_id=? AND group_id=? AND message_id=?
                        AND blocked_reason IS NULL""",
            (meta.blocked_reason, item.source_id, meta.group_id, int(item.native_id)),
        )
    return bool(written)


def ready_publications(db: Connection, now: datetime) -> Iterator[Publication]:
    """Consume settled groups inside the caller's write transaction."""
    groups = db.execute(
        """
        SELECT source_id,group_id,max(anchor) AS anchor,max(retrieved_at) AS received
        FROM telegram_album_members GROUP BY source_id,group_id
        HAVING max(dirty)=1 AND max(retrieved_at)<=?
    """,
        ((now - _SETTLE).astimezone(UTC).isoformat(),),
    ).fetchall()
    for group in groups:
        source, gid, anchor, received = group
        rows = db.execute(
            """SELECT * FROM telegram_album_members WHERE source_id=? AND group_id=?
                              ORDER BY message_id""",
            (source, gid),
        ).fetchall()
        captions = [r for r in rows if r["caption"].strip()]
        if anchor is None and captions:
            anchor = str(captions[0]["message_id"])
        db.execute(
            """UPDATE telegram_album_members SET dirty=0,anchor=?
                      WHERE source_id=? AND group_id=?""",
            (anchor, source, gid),
        )
        if anchor is None:
            continue
        lead = next(r for r in rows if str(r["message_id"]) == anchor)
        text = "\n\n".join(dict.fromkeys(r["caption"].strip() for r in captions))
        yield Publication(
            source,
            anchor,
            text,
            datetime.fromisoformat(received),
            original_url=lead["original_url"],
            published_at=datetime.fromisoformat(lead["published_at"]),
            source_updated_at=datetime.fromisoformat(
                max(r["updated_at"] for r in rows)
            ),
            forward_reference=lead["forward_reference"],
            has_media=True,
        )


def attachments(
    db: Connection, story_id: str, number: int
) -> tuple[int, tuple[int, ...]] | None:
    """Prefer the representative album. Fall back to one exact copy."""
    rows = db.execute(
        """
        SELECT m.peer_id,m.message_id,m.blocked_reason FROM story_updates u
        JOIN publications p ON p.id=u.publication_id
        JOIN telegram_album_members m ON m.source_id=p.source_id AND m.anchor=p.native_id
        WHERE u.story_id=? AND u.number=? ORDER BY m.message_id
    """,
        (story_id, number),
    ).fetchall()
    if not rows:
        rows = db.execute(
            """
            WITH candidate AS (
                SELECT c.source_id,c.native_id FROM story_updates u
                JOIN publications p ON p.id=u.publication_id
                JOIN story_sources a ON a.story_id=u.story_id AND a.contribution='repeat'
                JOIN publications c ON c.id=a.publication_id AND c.text=p.text
                JOIN telegram_album_members m ON m.source_id=c.source_id AND m.anchor=c.native_id
                WHERE u.story_id=? AND u.number=? AND c.processing_state='processed'
                ORDER BY c.id LIMIT 1
            )
            SELECT m.peer_id,m.message_id,m.blocked_reason FROM candidate c
            JOIN telegram_album_members m ON m.source_id=c.source_id AND m.anchor=c.native_id
            ORDER BY m.message_id
            """,
            (story_id, number),
        ).fetchall()
    if not rows or any(row["blocked_reason"] == "protected" for row in rows):
        return None
    ids = tuple(row["message_id"] for row in rows if not row["blocked_reason"])
    return (rows[0]["peer_id"], ids) if ids else None
