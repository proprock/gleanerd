"""Close a finished channel export: bot summary, then a manual unread mark.

A post published through the reader's own session does not raise the reader's
unread counter, so every nonempty export ends with Telegram's manual unread
mark on the channel. An optional bot summary below the news gives counts since
the previous export to the same channel and how much of the channel is still
unread; its buttons link to the first news message and mark the export read.
"""

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from html import escape
from sqlite3 import Connection
from typing import Protocol, runtime_checkable

from gleanerd.config import Destination
from gleanerd.diagnostics import log
from gleanerd.export.bot import BotSender, summary_keyboard
from gleanerd.export.telegram import (
    RejectDelivery,
    RetryDelivery,
    Sender,
    TelegramAuthenticationError,
    UncertainDelivery,
)
from gleanerd.storage import (
    claim_problems,
    export_message_ids,
    first_message_id,
    write_transaction,
)


@runtime_checkable
class UnreadMarker(Protocol):
    def mark_unread(self, destination: Destination, /) -> None: ...


@runtime_checkable
class KeyboardSetter(Protocol):
    def set_keyboard(
        self, chat_id: int, message_id: int, keyboard: dict[str, object]
    ) -> None: ...


def _timestamp(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


def message_link(destination: Destination, message_id: int) -> str:
    channel = str(destination).removeprefix("-100")
    return f"https://t.me/c/{channel}/{message_id}"


def top_link(db: Connection, destination: int) -> str | None:
    """A link to the oldest news message still in the channel, if there is one.

    Telegram does not open a link to message 1, the channel-creation notice.
    Buttons already posted keep their link after its message is deleted; the
    next export brings a current one.
    """
    first = first_message_id(db, destination)
    return None if first is None else message_link(destination, first)


def summary_html(
    db: Connection,
    destination: Destination,
    topics: tuple[str, ...] | None,
    *,
    now: datetime,
    exported: int,
    problems: bool = False,
) -> str:
    """Count decisions since the previous export to this channel.

    Counts cover the channel's topics; None (a test export) counts every topic
    and leaves out the unread line.
    """
    previous = db.execute(
        "SELECT max(finished_at) FROM channel_exports WHERE destination = ?",
        (str(destination),),
    ).fetchone()[0]
    window = (previous or "0001-01-01T00:00:00+00:00", _timestamp(now))
    # Repeats carry no topic of their own; they count under their story's topic.
    scope = (
        ""
        if topics is None
        else (f"AND coalesce(d.topic, s.topic) IN ({', '.join('?' * len(topics))})")
    )
    counts = dict(
        db.execute(
            f"""SELECT 'input', count(DISTINCT d.publication_id) FROM decision_log d
            LEFT JOIN stories s ON s.id = d.story_id
            WHERE julianday(d.recorded_at) > julianday(?)
              AND julianday(d.recorded_at) <= julianday(?) {scope}
            UNION ALL
            SELECT d.outcome, count(DISTINCT d.publication_id) FROM decision_log d
            LEFT JOIN stories s ON s.id = d.story_id
            WHERE d.outcome IN ('duplicate', 'rejected')
              AND julianday(d.recorded_at) > julianday(?)
              AND julianday(d.recorded_at) <= julianday(?) {scope}
            GROUP BY d.outcome""",
            (*window, *(topics or ()), *window, *(topics or ())),
        )
    )
    # Grouping runs before topics are chosen, so time covers every topic.
    processed, total_ms, longest_ms = db.execute(
        """SELECT count(*), coalesce(sum(elapsed_ms), 0), coalesce(max(elapsed_ms), 0)
        FROM processing_times
        WHERE julianday(finished_at) > julianday(?)
          AND julianday(finished_at) <= julianday(?)""",
        window,
    ).fetchone()
    # A zero count says nothing; only lines with content are printed.
    lines = ["<b>Export summary</b>"] + [
        f"{label}: {value}"
        for label, value in (
            ("Input", counts.get("input", 0)),
            ("Duplicates", counts.get("duplicate", 0)),
            ("Rejected", counts.get("rejected", 0)),
            ("Exported", exported),
        )
        if value
    ]
    if processed:
        lines.append(
            f"Processing: {processed} publications in {_duration(total_ms)}, "
            f"{_duration(total_ms / processed)} each, longest {_duration(longest_ms)}"
        )
    text = "\n".join(lines)
    if problems and (notice := _problem_html(db, destination, now)):
        text += "\n\n" + notice
    if topics is not None:
        text += "\n\n" + _unread_line(db, destination)
    return text


_PROBLEMS = {"send_backoff": "Sending retried with a growing pause"}


def _problem_html(
    db: Connection, destination: Destination, now: datetime
) -> str | None:
    found = claim_problems(db, int(destination), reported_at=now)
    if not found:
        return None
    return "<b>Problems</b>\n" + "\n".join(
        escape(f"{_PROBLEMS.get(kind, kind)} ×{count}. Last: {message}", quote=False)
        for kind, count, message in found
    )


def _unread_line(db: Connection, destination: Destination) -> str:
    """News messages of exports not yet marked read, of all sent to the channel.

    Run before this export is journaled, so it counts as unread.
    """
    unread, total, batches = db.execute(
        """SELECT
            coalesce(sum(CASE WHEN c.export_key IS NULL OR
                (c.read_at IS NULL AND c.deleted_at IS NULL) THEN n END), 0),
            coalesce(sum(n), 0),
            count(DISTINCT CASE WHEN c.export_key IS NULL OR
                (c.read_at IS NULL AND c.deleted_at IS NULL) THEN d.edition_key END)
        FROM (SELECT edition_key,
                     coalesce(json_array_length(message_ids), 1) AS n
              FROM deliveries
              WHERE destination = ? AND status = 'sent' AND edition_key IS NOT NULL
             ) AS d
        LEFT JOIN channel_exports c
          ON c.destination = ? AND c.export_key = d.edition_key""",
        (str(destination), str(destination)),
    ).fetchone()
    noun = "batch" if batches == 1 else "batches"
    return f"Unread: {unread} of {total} ({batches} {noun})"


def _duration(milliseconds: float) -> str:
    seconds = milliseconds / 1000
    if seconds < 60:
        return f"{seconds:.1f} s".replace(".0 s", " s")
    minutes, seconds = divmod(round(seconds), 60)
    if minutes < 60:
        return f"{minutes} min {seconds} s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min"


def record_export(
    db: Connection,
    destination: Destination,
    export_key: str,
    topics: tuple[str, ...] | None,
    *,
    now: datetime,
    exported: int,
    summary: bool,
    problems: bool = False,
    last_message_id: int | None = None,
) -> None:
    """Journal a finished export once, before any summary or mark is sent."""
    html = (
        summary_html(
            db, destination, topics, now=now, exported=exported, problems=problems
        )
        if summary
        else None
    )
    if not summary and last_message_id is None:
        last_message_id = max(
            export_message_ids(db, int(destination), export_key), default=None
        )
    problem = (
        _problem_html(db, destination, now)
        if problems and not summary and last_message_id is not None
        else None
    )
    db.execute(
        """INSERT OR IGNORE INTO channel_exports
        (destination, export_key, finished_at, summary_html, summary_status,
         summary_message_id, problem_html, problem_status)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            str(destination),
            export_key,
            _timestamp(now),
            html,
            "pending" if summary or last_message_id is not None else "disabled",
            last_message_id if not summary else None,
            problem,
            "pending" if problem else None,
        ),
    )


def record_finished_editions(
    db: Connection,
    destinations: Mapping[str, Destination],
    *,
    now: datetime,
    summary: bool,
    problems: bool = False,
) -> None:
    """Journal each edition whose parts for a channel are all settled.

    With ``problems`` each summary also reports the problems not yet shown.
    """
    rows = db.execute(
        """
        SELECT d.edition_key, d.destination,
               (SELECT count(*) FROM delivery_updates u JOIN deliveries s
                  ON s.destination = u.destination AND s.delivery_key = u.delivery_key
                WHERE s.edition_key = d.edition_key AND s.destination = d.destination
                  AND s.status = 'sent') AS exported
        FROM deliveries d
        WHERE d.edition_key IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM channel_exports c
              WHERE c.destination = d.destination AND c.export_key = d.edition_key)
        GROUP BY d.edition_key, d.destination
        HAVING sum(d.status IN ('pending', 'sending')) = 0
           AND sum(d.status = 'sent') > 0
        ORDER BY min(d.rowid)
        """
    ).fetchall()
    for edition_key, destination, exported in rows:
        with write_transaction(db):
            record_export(
                db,
                int(destination),
                edition_key,
                tuple(
                    topic
                    for topic, target in destinations.items()
                    if str(target) == destination
                ),
                now=now,
                exported=exported,
                summary=summary,
                problems=problems,
            )


def close_exports(
    db: Connection,
    reader: UnreadMarker,
    bot: Sender | None,
    *,
    delete: bool = False,
    title_for: Callable[[Destination], str | None] | None = None,
) -> tuple[int, ...]:
    """Send pending summaries, then mark each exported channel unread.

    The unread mark does not wait for a summary: news in a channel is enough.

    Returns the message IDs of standalone summaries sent now.
    """
    sent: list[int] = []
    pending = db.execute(
        """SELECT destination, export_key, summary_html, summary_message_id,
               problem_html, problem_status
        FROM channel_exports
        WHERE summary_status = 'pending' AND deleted_at IS NULL ORDER BY finished_at"""
    ).fetchall()
    for destination, export_key, html, anchor, problem, problem_status in pending:
        if bot is None:
            log(
                "export_summary",
                f"{len(pending)} export controls are waiting: set "
                "GLEANERD_TELEGRAM_BOT_TOKEN.",
                level="WARN",
            )
            break
        if html is None:
            # A notice is sent before the buttons so it can be journaled and
            # deleted with the export before an owner can press those buttons.
            if problem_status == "pending":
                try:
                    notice_id = bot.send(int(destination), problem)
                except (RetryDelivery, TelegramAuthenticationError) as error:
                    log(
                        "export_summary",
                        f"Problem notice for export '{export_key}' will be retried. {error}",
                        level="WARN",
                        source_id=destination,
                        source_title=title_for(destination) if title_for else None,
                    )
                    break
                except (RejectDelivery, UncertainDelivery) as error:
                    status = (
                        "rejected" if isinstance(error, RejectDelivery) else "uncertain"
                    )
                    _set(db, destination, export_key, problem_status=status)
                    log(
                        "export_summary",
                        f"Problem notice for export '{export_key}' {status}. {error}",
                        level="ERROR",
                        source_id=destination,
                        source_title=title_for(destination) if title_for else None,
                    )
                else:
                    _set(
                        db,
                        destination,
                        export_key,
                        problem_status="sent",
                        problem_message_id=notice_id,
                    )
            if not isinstance(bot, KeyboardSetter):
                log(
                    "export_summary",
                    f"Export '{export_key}' requires a bot capable of attaching buttons.",
                    level="WARN",
                    source_id=destination,
                    source_title=title_for(destination) if title_for else None,
                )
                break
            try:
                bot.set_keyboard(
                    int(destination),
                    anchor,
                    summary_keyboard(top_link(db, int(destination)), delete=delete),
                )
            except (
                RetryDelivery,
                TelegramAuthenticationError,
                UncertainDelivery,
            ) as error:
                log(
                    "export_summary",
                    f"Buttons for export '{export_key}' will be retried. {error}",
                    level="WARN",
                    source_id=destination,
                    source_title=title_for(destination) if title_for else None,
                )
                break
            except RejectDelivery as error:
                log(
                    "export_summary",
                    f"Buttons for export '{export_key}' rejected. {error}",
                    level="ERROR",
                    source_id=destination,
                    source_title=title_for(destination) if title_for else None,
                )
                _set(db, destination, export_key, summary_status="rejected")
                continue
            _set(db, destination, export_key, summary_status="sent")
            continue
        try:
            message_id = (
                bot.send(
                    int(destination),
                    html,
                    reply_markup=summary_keyboard(
                        top_link(db, int(destination)), delete=delete
                    ),
                )
                if isinstance(bot, BotSender)
                else bot.send(int(destination), html)
            )
        except (RetryDelivery, TelegramAuthenticationError) as error:
            log(
                "export_summary",
                f"Export summary '{export_key}' for channel {destination} will be "
                f"retried. {error}",
                level="WARN",
                source_id=destination,
                source_title=title_for(destination) if title_for else None,
            )
            break
        except (RejectDelivery, UncertainDelivery) as error:
            status = "rejected" if isinstance(error, RejectDelivery) else "uncertain"
            log(
                "export_summary",
                f"Export summary '{export_key}' for channel {destination} "
                f"{status}. {error}",
                level="ERROR",
                source_id=destination,
                source_title=title_for(destination) if title_for else None,
            )
            _set(db, destination, export_key, summary_status=status)
            continue
        _set(
            db,
            destination,
            export_key,
            summary_status="sent",
            summary_message_id=message_id,
        )
        sent.append(message_id)
    unmarked = [
        row[0]
        for row in db.execute(
            "SELECT DISTINCT destination FROM channel_exports WHERE unread_at IS NULL AND deleted_at IS NULL"
        )
    ]
    for destination in unmarked:
        try:
            reader.mark_unread(int(destination))
        except (RetryDelivery, RejectDelivery, UncertainDelivery) as error:
            log(
                "export_summary",
                f"Unread mark for channel {destination} will be retried. {error}",
                level="WARN",
                source_id=destination,
                source_title=title_for(destination) if title_for else None,
            )
            continue
        with write_transaction(db):
            db.execute(
                """UPDATE channel_exports SET unread_at = ?
                WHERE destination = ? AND unread_at IS NULL""",
                (_timestamp(datetime.now(UTC)), destination),
            )
    return tuple(sent)


def _set(db: Connection, destination: str, export_key: str, **values: object) -> None:
    columns = ", ".join(f"{name} = ?" for name in values)
    with write_transaction(db):
        db.execute(
            f"UPDATE channel_exports SET {columns} WHERE destination = ? AND export_key = ?",
            (*values.values(), destination, export_key),
        )


def forget_test_exports(db: Connection) -> None:
    """Drop removed test exports so the next window starts at a real export."""
    db.execute("DELETE FROM channel_exports WHERE export_key LIKE 'test:%'")


def has_open_exports(db: Connection) -> bool:
    return (
        db.execute(
            """SELECT 1 FROM channel_exports
            WHERE deleted_at IS NULL AND (summary_status = 'pending' OR unread_at IS NULL) LIMIT 1"""
        ).fetchone()
        is not None
    )
