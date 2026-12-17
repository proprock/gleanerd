"""Rejected publications for the trash channel, so false rejections can be found."""

import json
from datetime import datetime, timedelta
from html import escape
from sqlite3 import Connection

from gleanerd.config import TRASH_TOPIC, Config
from gleanerd.decisions import IGNORE_REASON
from gleanerd.export.telegram import DigestPart, _anchor, _shorten, _units

# Visible text of one trash post; Telegram allows 4096 characters.
_TEXT_LIMIT = 700
_REASON_LIMIT = 200


def trash_parts(
    db: Connection, config: Config, *, now: datetime, limit: int
) -> list[DigestPart]:
    """One part per rejected publication not yet sent, newest window only."""
    destination = config.destinations.get(TRASH_TOPIC)
    if not config.trash or destination is None:
        return []
    since = (now - timedelta(hours=config.comparison.lookback_hours)).isoformat()
    deleted = [
        source_id
        for source_id, settings in config.sources.items()
        if isinstance(settings, dict) and settings.get("rejected") == "delete"
    ]
    rows = db.execute(
        """
        SELECT c.publication_id, c.revision, c.reason, c.matched,
               p.text, p.original_url, coalesce(s.title, p.source_id) AS source
        FROM current_decisions c
        JOIN publications p ON p.id = c.publication_id
        LEFT JOIN sources s ON s.id = p.source_id
        LEFT JOIN delivery_trash t
          ON t.publication_id = c.publication_id AND t.revision = c.revision
        WHERE c.outcome = 'rejected' AND t.publication_id IS NULL
          AND p.source_id NOT IN (SELECT value FROM json_each(?))
          AND (? = 0 OR p.retrieved_at >= ?)
        ORDER BY p.id LIMIT ?
        """,
        (json.dumps(deleted), config.comparison.lookback_hours, since, limit),
    ).fetchall()
    parts = []
    for row in rows:
        html = _render(row)
        parts.append(
            DigestPart(
                TRASH_TOPIC,
                destination,
                html,
                _units(html),
                (),
                rejected=((row["publication_id"], row["revision"]),),
            )
        )
    return parts


def _render(row) -> str:
    text = escape(_shorten(" ".join(row["text"].split()), _TEXT_LIMIT), quote=False)
    link = (
        _anchor(row["source"], row["original_url"])
        if row["original_url"]
        else escape(row["source"], quote=False)
    )
    if row["reason"] == IGNORE_REASON:
        names = ", ".join(json.loads(row["matched"]))
        reason = f"#ignore {escape(names, quote=False)}"
    else:
        detail = _shorten(" ".join(str(row["reason"]).split()), _REASON_LIMIT)
        reason = f"#rejected {escape(detail, quote=False)}"
    return f"{text}\n\n{link}\n{reason}"
