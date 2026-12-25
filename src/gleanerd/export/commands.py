"""Owner commands of the bot: ``/info``, ``/status``, ``/reactions``,
``/delivery`` and ``/help``.

``/info`` shows what still lies unread in each output channel, counted from
the database and checked against Telegram. ``/status`` shows the services and
the warnings and errors of the last day, counted from the log files.
``/reactions`` counts the owner's reactions on the posts of each output
channel, from the database. ``/delivery`` queues an unscheduled export, the
same request as ``--send-digest``, for the listener to run between its other
work; it does not report the outcome. ``/help`` (also ``/start``) lists the
commands.
Replies are monospace HTML so that columns line up.
"""

import asyncio
import json
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from html import escape
from pathlib import Path
from sqlite3 import Connection
from typing import Any
from urllib.error import URLError
from urllib.request import urlopen

from telethon.errors import FloodWaitError, RPCError

from gleanerd.config import TRASH_TOPIC, Config
from gleanerd.diagnostics import describe, log
from gleanerd.export.delivery import delivery_status
from gleanerd.listener_requests import submit_request
from gleanerd.reactions import (
    REACTION_MEANINGS,
    last_reaction_check,
    reaction_counts,
    trash_outcomes,
)
from gleanerd.storage import source_health

# A check waits out one flood wait up to this long, then goes on.
_MAX_FLOOD_WAIT = 60
# A Telegram check is reused for this long, and a command is answered at most
# this often.
_CHECK_TTL = 60.0
_COMMAND_GAP = 5.0
# Only the newest part of a log file is read.
_LOG_TAIL_BYTES = 4 << 20
# A cycle that has not reported for this long is called stalled.
_CYCLE_STALE = timedelta(hours=1)
_MODEL_TIMEOUT = 3.0
_LOG_LINE = re.compile(
    r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d) (INFO|WARN|ERROR) (\S+) "
)

# The bot's command menu in Telegram, and the text of ``/help``.
MENU: tuple[tuple[str, str], ...] = (
    ("info", "Unread messages per channel"),
    ("status", "Listener, model, delivery and recent problems"),
    ("reactions", "Your reactions per output channel"),
    ("delivery", "Export the selected news now"),
    ("help", "List the commands"),
)
HELP_TEXT = "Commands:\n" + "\n".join(f"/{name} - {text}" for name, text in MENU)

Sleep = Callable[[float], Awaitable[None]]
Handler = Callable[[str], Awaitable[str | None]]


@dataclass(frozen=True)
class ChannelStock:
    """The messages the database believes still lie unread in a channel."""

    destination: int
    message_ids: tuple[int, ...]
    batches: int


def channel_stocks(
    db: Connection, destinations: Sequence[int]
) -> dict[int, ChannelStock]:
    """Unread, undeleted news and summary messages of each channel.

    An export counts until its button marks it read or deletes it; one still
    being sent has no journal row yet and counts as unread.
    """
    stocks = {}
    for destination in destinations:
        key = str(destination)
        ids: set[int] = set()
        editions: set[str] = set()
        for edition, message_ids, message_id in db.execute(
            """SELECT d.edition_key, d.message_ids, d.message_id
            FROM deliveries d
            LEFT JOIN channel_exports c
              ON c.destination = d.destination AND c.export_key = d.edition_key
            WHERE d.destination = ? AND d.status = 'sent'
              AND d.edition_key IS NOT NULL
              AND (c.export_key IS NULL
                   OR (c.read_at IS NULL AND c.deleted_at IS NULL))""",
            (key,),
        ):
            found = set(json.loads(message_ids)) if message_ids else set()
            if message_id is not None:
                found.add(message_id)
            if found:
                editions.add(edition)
                ids |= found
        for summary, problem in db.execute(
            """SELECT CASE WHEN summary_status = 'sent' THEN summary_message_id END,
                      CASE WHEN problem_status = 'sent' THEN problem_message_id END
            FROM channel_exports
            WHERE destination = ? AND read_at IS NULL AND deleted_at IS NULL""",
            (key,),
        ):
            ids |= {item for item in (summary, problem) if item is not None}
        stocks[destination] = ChannelStock(
            destination, tuple(sorted(ids)), len(editions)
        )
    return stocks


async def count_in_telegram(
    client: Any,
    stocks: Mapping[int, ChannelStock],
    *,
    sleep: Sleep = asyncio.sleep,
) -> dict[int, int | None]:
    """Each channel's unread messages as Telegram counts them.

    The dialog list gives every channel's unread count in one to three
    requests. Where it says nothing is unread but the database holds
    messages, or lists no such channel, the channel is asked for the number
    of messages it holds, less the service message: with deleted-on-read
    exports that is the same figure, and it does not depend on how Telegram counts the reader's own
    posts. A flood wait of up to a minute is waited out once per check; after
    a longer or second one, or another Telegram error, the channels not yet
    counted stay ``None`` and their numbers come from the database.
    """
    wanted = set(stocks)
    found: dict[int, int | None] = {}
    try:
        async for dialog in client.iter_dialogs():
            if dialog.id in wanted and dialog.id not in found:
                unread = int(dialog.unread_count)
                read = getattr(
                    getattr(dialog, "dialog", None), "read_inbox_max_id", None
                )
                # Until the channel is opened Telegram counts its «Channel
                # created» service message (ID 1) as unread; the database never
                # holds it.
                found[dialog.id] = unread - 1 if read == 0 and unread else unread
                if len(found) == len(wanted):
                    break
    except (FloodWaitError, RPCError, ConnectionError) as error:
        log(
            "bot_commands",
            f"The dialog list was not read; the counts come from the database. "
            f"{describe(error)}",
            level="WARN",
        )
        return dict.fromkeys(stocks)
    waited = False
    failed = False
    for destination, stock in stocks.items():
        if not stock.message_ids or found.get(destination):
            found.setdefault(destination, None)
        elif failed:
            found[destination] = None
        else:
            try:
                while True:
                    try:
                        found[destination] = await _held_messages(client, destination)
                        break
                    except FloodWaitError as error:
                        if waited or error.seconds > _MAX_FLOOD_WAIT:
                            raise
                        waited = True
                        log(
                            "bot_commands",
                            f"Telegram asked to wait {error.seconds} s counting "
                            f"channel {destination}; the check goes on after it.",
                            level="WARN",
                            source_id=destination,
                        )
                        await sleep(error.seconds + 1)
            except (FloodWaitError, RPCError, ConnectionError, TypeError) as error:
                log(
                    "bot_commands",
                    f"Telegram count of channel {destination} stopped; the counts "
                    f"come from the database. {describe(error)}",
                    level="WARN",
                    source_id=destination,
                )
                failed = True
                found[destination] = None
    return found


async def _held_messages(client: Any, destination: int) -> int:
    channel = await client.get_input_entity(destination)
    held = (await client.get_messages(channel, limit=0)).total
    if type(held) is not int:
        raise TypeError("Telegram returned no message count")
    # The total includes the «Channel created» service message.
    return max(held - 1, 0)


def channel_names(config: Config) -> dict[int, str]:
    """Each output channel's title; topics sharing a channel are joined."""
    names: dict[int, list[str]] = {}
    for topic, destination in sorted(config.destinations.items()):
        if not isinstance(destination, int):
            continue
        settings = config.topics.get(topic)
        title = settings.get("title") if isinstance(settings, dict) else None
        names.setdefault(destination, []).append(
            str(config.managed_topics.get(topic) or title or topic)
        )
    return {destination: " / ".join(titles) for destination, titles in names.items()}


def render_info(
    config: Config,
    stocks: Mapping[int, ChannelStock],
    live: Mapping[int, int | None] | None,
) -> str:
    """Channels by unread messages, most first, the trash channel last, then
    the total of the listed messages and batches.

    ``live`` holds Telegram's counts; ``None`` means the check did not run.
    """
    names = channel_names(config)
    trash = config.destinations.get(TRASH_TOPIC)

    def shown(destination: int) -> bool:
        # An empty channel is left out, unless Telegram still holds messages.
        found = live.get(destination) if live is not None else None
        return bool(stocks[destination].message_ids or found)

    rows = sorted(
        (
            destination
            for destination in stocks
            if destination != trash and shown(destination)
        ),
        key=lambda destination: (
            -len(stocks[destination].message_ids),
            names[destination],
        ),
    )
    if trash in stocks and shown(trash):
        rows.append(trash)
    if not rows:
        return "Nothing unread in any output channel."
    total = sum(len(stocks[destination].message_ids) for destination in rows)
    batches = sum(stocks[destination].batches for destination in rows)
    width = max(len("Total"), *(len(names[destination]) for destination in rows))
    digits = len(str(total))
    lines = []
    for destination in rows:
        stock = stocks[destination]
        line = (
            f"{names[destination]:<{width}}  "
            f"{len(stock.message_ids):>{digits}} ({stock.batches})"
        )
        count = live.get(destination) if live is not None else None
        if count is None:
            line += "  · DB only"
        elif count != len(stock.message_ids):
            line += f"  ⚠ Telegram: {count}"
        lines.append(line)
    lines += ["", f"{'Total':<{width}}  {total:>{digits}} ({batches})"]
    return f"<pre>{escape(chr(10).join(lines), quote=False)}</pre>"


FORMER = "Former channels"


def render_reactions(
    config: Config,
    counts: Mapping[str, Counter[str | None]],
    checked: str | None,
    reasons: Mapping[str, Counter[str]] | None = None,
) -> str:
    """The owner's reactions per output channel, the trash channel last.

    ``reasons`` breaks the trash channel's verdicts down by rejection reason.

    Only reactions are counted: a column or a row without any is left out, and
    so are posts without a reaction. Telegram reactions are read at an export or
    ``--sync-reactions``, at ``checked``.
    """
    names = {str(key): name for key, name in channel_names(config).items()}
    trash = str(config.destinations.get(TRASH_TOPIC))
    known = list(REACTION_MEANINGS)
    # Channels that are no longer configured are one row: their reactions
    # still count.
    former: Counter[str | None] = Counter()
    tallies: dict[str, Counter[str | None]] = {}
    for destination, tally in counts.items():
        if destination in names or destination == trash:
            tallies[destination] = tally
        else:
            former.update(tally)
    entries = [
        (destination == trash, names.get(destination, destination), tally)
        for destination, tally in tallies.items()
    ]
    entries.sort(key=lambda entry: (entry[0], entry[1]))
    if former:
        entries.insert(len(entries) - (trash in tallies), (False, FORMER, former))
    symbols = [
        *known,
        *sorted(
            {
                symbol
                for _, _, tally in entries
                for symbol in tally
                if symbol is not None and symbol not in known
            }
        ),
    ]
    symbols = [
        symbol for symbol in symbols if any(tally[symbol] for _, _, tally in entries)
    ]
    rows = [
        (name, [tally[symbol] for symbol in symbols])
        for _, name, tally in entries
        if any(tally[symbol] for symbol in symbols)
    ]
    if not rows:
        return "No reactions are recorded yet."
    rows.append(
        ("Total", [sum(cells[i] for _, cells in rows) for i in range(len(symbols))])
    )
    width = max(len(name) for name, _ in rows)
    digits = max(3, max(len(str(number)) for _, cells in rows for number in cells))
    lines = [f"{'':<{width}}  " + "  ".join(f"{s:>{digits}}" for s in symbols)]
    for name, cells in rows:
        lines.append(f"{name:<{width}}  " + "  ".join(f"{n:>{digits}}" for n in cells))
    if reasons:
        verdicts = [
            verdict
            for verdict in ("wrong", "right", "other")
            if any(tally[verdict] for tally in reasons.values())
        ]
        ordered = sorted(reasons.items(), key=lambda item: (-item[1]["wrong"], item[0]))
        label = "SPAM by reason"
        reason_width = max(len(label), *(len(reason) for reason in reasons))
        lines += [
            "",
            f"{label:<{reason_width}}  "
            + "  ".join(f"{verdict:>5}" for verdict in verdicts),
            *(
                f"{reason:<{reason_width}}  "
                + "  ".join(f"{tally[verdict]:>5}" for verdict in verdicts)
                for reason, tally in ordered
            ),
        ]
    lines += ["", f"Last read: {checked or 'never'}"]
    return f"<pre>{escape(chr(10).join(lines), quote=False)}</pre>"


@dataclass(frozen=True)
class LogDigest:
    """Warnings and errors of the window, and when each stage last wrote."""

    problems: Counter[tuple[str, str]]
    last_seen: dict[str, datetime]


def read_logs(log_dir: Path, now: datetime, *, hours: int = 24) -> LogDigest:
    """Count WARN and ERROR lines by level and stage over the last hours.

    Reads the newest part of every ``*.log`` file; message text is never kept.
    """
    since = now - timedelta(hours=hours)
    problems: Counter[tuple[str, str]] = Counter()
    last_seen: dict[str, datetime] = {}
    for path in sorted(log_dir.glob("*.log")):
        try:
            with path.open("rb") as stream:
                stream.seek(0, 2)
                size = stream.tell()
                stream.seek(max(0, size - _LOG_TAIL_BYTES))
                text = stream.read().decode("utf-8", errors="replace")
        except OSError as error:
            log(
                "bot_commands",
                f"Log file {path.name} was not read ({type(error).__name__}).",
                level="WARN",
            )
            continue
        for line in text.splitlines():
            match = _LOG_LINE.match(line)
            if match is None:
                continue
            try:
                stamp = datetime.fromisoformat(match[1])
            except ValueError:
                continue
            stage = match[3]
            if stage not in last_seen or stamp > last_seen[stage]:
                last_seen[stage] = stamp
            if stamp >= since and match[2] != "INFO":
                problems[match[2], stage] += 1
    return LogDigest(problems, last_seen)


def model_reachable(config: Config) -> bool | None:
    """Whether the model endpoint lists its models; ``None`` if none is set."""
    endpoint = config.model.get("endpoint")
    if not isinstance(endpoint, str) or not endpoint:
        return None
    try:
        with urlopen(endpoint.rstrip("/") + "/models", timeout=_MODEL_TIMEOUT):
            return True
    except OSError, URLError, ValueError:
        return False


def _age(now: datetime, then: datetime | None) -> str:
    if then is None:
        return "never"
    seconds = max(0, int((now - then).total_seconds()))
    if seconds < 90:
        return f"{seconds} s ago"
    if seconds < 5400:
        return f"{seconds // 60} min ago"
    return f"{seconds // 3600} h ago"


def render_status(
    db: Connection,
    config: Config,
    digest: LogDigest,
    model: bool | None,
    now: datetime,
) -> str:
    """Services first, then the warnings and errors of the last 24 hours."""
    rows: list[tuple[str, str]] = []
    exported = digest.last_seen.get("telegram_export")
    rows.append(("listener", f"running, last export {_age(now, exported)}"))
    cycle = digest.last_seen.get("cycle")
    stalled = cycle is None or now - cycle > _CYCLE_STALE
    rows.append(("cycle", f"{'⚠ ' if stalled else ''}last run {_age(now, cycle)}"))
    if model is not None:
        rows.append(("model", "reachable" if model else "⚠ not reachable"))
    health = source_health(db)
    failing = sum(1 for item in health if item.error)
    pending = sum(item.pending for item in health)
    rows.append(
        (
            "sources",
            f"{'⚠ ' if failing else ''}{failing} failing of {len(health)}, {pending} pending",
        )
    )
    counts, _ = delivery_status(db)
    queue = ", ".join(
        f"{status} {counts[status]}"
        for status in ("pending", "sending", "uncertain", "rejected")
        if counts.get(status)
    )
    broken = bool(counts.get("uncertain") or counts.get("rejected"))
    rows.append(("delivery", f"{'⚠ ' if broken else ''}{queue or 'queue empty'}"))
    unreported = db.execute(
        "SELECT count(*) FROM problems WHERE reported_at IS NULL"
    ).fetchone()[0]
    rows.append(("problems", f"{unreported} not yet reported"))
    width = max(len(name) for name, _ in rows)
    lines = [f"{name:<{width}}  {value}" for name, value in rows]
    lines.append("")
    total = sum(digest.problems.values())
    lines.append(f"Last 24 h: {total} warnings and errors")
    for (level, stage), number in sorted(
        digest.problems.items(), key=lambda item: (-item[1], item[0])
    ):
        lines.append(f"  {level:<5} {stage}  {number}")
    return f"<pre>{escape(chr(10).join(lines), quote=False)}</pre>"


def queue_delivery(db: Connection) -> str:
    """Queue an unscheduled export unless one is already waiting or running."""
    row = db.execute(
        """SELECT id FROM telegram_requests
        WHERE command = 'send_digest' AND status IN ('pending', 'running')
        ORDER BY id LIMIT 1"""
    ).fetchone()
    if row is not None:
        return f"Export already queued (request {row[0]})."
    request = submit_request(db, "send_digest", {})
    log("bot_command", f"/delivery queued export request {request}.")
    return f"Export queued (request {request})."


class OwnerCommands:
    """Answers the commands of ``MENU``; other commands get no reply."""

    def __init__(
        self,
        client: Any,
        db: Connection,
        config: Config,
        log_dir: Path,
        *,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._client = client
        self._db = db
        self._config = config
        self._log_dir = log_dir
        self._clock = clock
        self._now = now
        self._sleep = sleep
        self._answered: dict[str, float] = {}
        self._checked: (
            tuple[float, dict[int, ChannelStock], dict[int, int | None]] | None
        ) = None

    async def __call__(self, name: str) -> str | None:
        if name == "start":
            name = "help"
        if name not in {command for command, _ in MENU}:
            return None
        moment = self._clock()
        if moment - self._answered.get(name, -_COMMAND_GAP) < _COMMAND_GAP:
            return None
        self._answered[name] = moment
        if name == "help":
            return HELP_TEXT
        if name == "delivery":
            return queue_delivery(self._db)
        if name == "reactions":
            return render_reactions(
                self._config,
                reaction_counts(self._db),
                last_reaction_check(self._db),
                trash_outcomes(
                    self._db, str(self._config.destinations.get(TRASH_TOPIC))
                ),
            )
        if name == "status":
            now = self._now()
            digest = await asyncio.to_thread(read_logs, self._log_dir, now)
            model = await asyncio.to_thread(model_reachable, self._config)
            return render_status(self._db, self._config, digest, model, now)
        destinations = sorted(
            {d for d in self._config.destinations.values() if isinstance(d, int)}
        )
        stocks = channel_stocks(self._db, destinations)
        return render_info(self._config, stocks, await self._live(stocks, moment))

    async def _live(
        self, stocks: Mapping[int, ChannelStock], moment: float
    ) -> dict[int, int | None]:
        if self._checked is not None:
            when, seen, cached = self._checked
            # Reused only while nothing was sent or read since, else the
            # counts would differ for a reason that is not a problem.
            if moment - when < _CHECK_TTL and seen == dict(stocks):
                return cached
        live = await count_in_telegram(self._client, stocks, sleep=self._sleep)
        self._checked = (moment, dict(stocks), live)
        return live
