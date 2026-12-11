import argparse
import asyncio
import json
import os
import sys
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from sqlite3 import Connection

from gleanerd.config import (
    Config,
    ConfigError,
    load_config,
    rss_sources,
    telegram_sources,
)
from gleanerd.digest import DigestEntry, build_digest_entries
from gleanerd.export.bot import BotSender
from gleanerd.export.delivery import (
    DispatchResult,
    delivery_status,
    dispatch_pending,
    export_lock,
    ready_to_send,
    recover_inflight,
    stage_edition,
)
from gleanerd.export.telegram import Sender, render_topic_parts
from gleanerd.model import configured_model
from gleanerd.preferences import select_stories
from gleanerd.processing.pipeline import process_batch
from gleanerd.processing.repeats import group_exact_copies
from gleanerd.sources.rss import cached_publications, open_feed_cache, refresh_feed
from gleanerd.sources.telegram import (
    TelegramSourceError,
    open_user_client,
    wait_for_disconnect,
    watch_channel,
)
from gleanerd.storage import (
    Source,
    SourceHealth,
    open_database,
    pending_publications,
    record_fetch_failure,
    record_fetch_success,
    save_publication,
    save_source,
    source_health,
    source_retry_at,
)

_RETRY_DELAY = timedelta(minutes=5)
_PENDING_BATCH = 100


@dataclass(frozen=True)
class CycleResult:
    received: int
    unavailable_feeds: tuple[str, ...] = ()
    exact_repeats: int = 0
    processed: int = 0
    deferred: int = 0


def _utc_now() -> datetime:
    return datetime.now(UTC)


def run_cycle(
    config: Config,
    *,
    data_dir: Path = Path(".local"),
    clock: Callable[[], datetime] = _utc_now,
    process_pending: Callable[[Connection], None] | None = None,
) -> CycleResult:
    """Poll available feeds, import cached entries and then run pending work."""
    feeds = rss_sources(config)
    database = data_dir / "gleanerd.sqlite3"
    if not feeds and not database.exists():
        return CycleResult(received=0)

    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(open_database(database)) as db:
        result = _import_feeds(db, data_dir, feeds, clock) if feeds else CycleResult(0)
        pending = pending_publications(db, limit=_PENDING_BATCH)
        groups = group_exact_copies(pending)
        result = replace(result, exact_repeats=len(pending) - len(groups))
        client = configured_model(config)
        if process_pending is not None:
            process_pending(db)
        elif client:
            processed = process_batch(
                db, config, client, now=clock(), limit=_PENDING_BATCH
            )
            result = replace(
                result, processed=processed.processed, deferred=processed.deferred
            )
        select_stories(db, config, client=client, limit=_PENDING_BATCH)
    return result


def _import_feeds(
    db: Connection, data_dir: Path, feeds: dict[str, str], clock: Callable[[], datetime]
) -> CycleResult:
    received = 0
    unavailable_feeds = []
    with closing(open_feed_cache(data_dir / "feeds.sqlite3")) as cache:
        for source_id, url in feeds.items():
            save_source(db, Source(source_id, "rss", url))
            retry_at = source_retry_at(db, source_id)
            if retry_at is not None and clock() < retry_at:
                unavailable_feeds.append(source_id)
            elif refresh_feed(cache, url):
                record_fetch_success(db, source_id, clock())
            else:
                unavailable_feeds.append(source_id)
                record_fetch_failure(
                    db,
                    source_id,
                    kind="rss",
                    error="Feed refresh failed.",
                    retry_at=clock() + _RETRY_DELAY,
                )

            for publication in cached_publications(cache, source_id=source_id, url=url):
                received += save_publication(db, publication)

    return CycleResult(received, tuple(unavailable_feeds))


def preview_digest(
    config: Config, *, data_dir: Path = Path(".local")
) -> list[DigestEntry]:
    database = data_dir / "gleanerd.sqlite3"
    if not database.exists():
        return []
    with closing(open_database(database)) as db:
        return build_digest_entries(db, config, client=configured_model(config))


def export_digest(
    config: Config,
    *,
    data_dir: Path = Path(".local"),
    clock: Callable[[], datetime] = _utc_now,
    sender: Sender | None = None,
) -> DispatchResult:
    database = data_dir / "gleanerd.sqlite3"
    if not database.exists():
        return DispatchResult()
    with export_lock(data_dir), closing(open_database(database)) as db:
        recovered = recover_inflight(db)
        entries = build_digest_entries(db, config, client=configured_model(config))
        parts = render_topic_parts(entries, config.destinations)
        if parts:
            versions = sorted(version for part in parts for version in part.updates)
            fingerprint = sha256(
                json.dumps(versions, separators=(",", ":")).encode()
            ).hexdigest()
            stage_edition(db, f"manual/{fingerprint[:24]}", parts, now=clock())
        if not ready_to_send(db, clock()):
            return DispatchResult(uncertain=recovered)
        if sender is None:
            sender = BotSender(os.environ.get("GLEANERD_TELEGRAM_BOT_TOKEN", ""))
        result = dispatch_pending(db, sender, clock=clock)
        return replace(result, uncertain=result.uncertain + recovered)


def _print_dispatch(result: DispatchResult) -> None:
    print(
        f"Telegram parts sent {result.sent}, awaiting retry {result.retried}, "
        f"uncertain {result.uncertain}, rejected {result.rejected}."
    )


def operator_status(data_dir: Path = Path(".local")) -> list[SourceHealth]:
    database = data_dir / "gleanerd.sqlite3"
    if not database.exists():
        return []
    with closing(open_database(database)) as db:
        return source_health(db)


def _print_status() -> None:
    statuses = operator_status()
    print(f"Pending publications: {sum(item.pending for item in statuses)}")
    for item in statuses:
        last_fetch = (
            item.last_successful_fetch.isoformat(timespec="seconds")
            if item.last_successful_fetch
            else "never"
        )
        line = f"{item.id} ({item.kind}): pending {item.pending}, last successful fetch {last_fetch}"
        if item.error:
            line += f", {item.error}"
        if item.retry_at:
            line += f" Next retry {item.retry_at.isoformat(timespec='seconds')}."
        print(line)

    database = Path(".local/gleanerd.sqlite3")
    if database.exists():
        with closing(open_database(database)) as db:
            counts, issues = delivery_status(db)
        if counts:
            print(
                "Telegram deliveries "
                + ", ".join(f"{key} {count}" for key, count in sorted(counts.items()))
            )
            for issue in issues:
                print(
                    f"{issue.key} → {issue.destination} · {issue.status} · {issue.error}"
                )


async def listen_telegram(config: Config, *, data_dir: Path = Path(".local")) -> None:
    inputs = telegram_sources(config)
    if not inputs:
        return
    outputs = config.export_channels.union(config.destinations.values())
    async with open_user_client(data_dir / "telegram.session") as client:
        with closing(open_database(data_dir / "gleanerd.sqlite3")) as db:
            claimed_channels: set[int] = set()
            async with asyncio.TaskGroup() as tasks:
                recoveries = [
                    tasks.create_task(
                        watch_channel(
                            client,
                            db,
                            source_id,
                            reference,
                            outputs,
                            claimed_channels,
                            _RETRY_DELAY,
                        )
                    )
                    for source_id, reference in inputs.items()
                ]
                try:
                    disconnected_cleanly = await wait_for_disconnect(client)
                finally:
                    for recovery in recoveries:
                        recovery.cancel()
            if not disconnected_cleanly:
                raise TelegramSourceError(
                    "The Telegram listener lost its connection. Restart it to recover history."
                )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one gleanerd cycle.")
    parser.add_argument(
        "--config", required=True, type=Path, help="Path to a TOML file."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--listen-telegram",
        action="store_true",
        help="Listen for Telegram posts and edits.",
    )
    mode.add_argument(
        "--status", action="store_true", help="Show source health and pending counts."
    )
    mode.add_argument(
        "--preview-digest",
        action="store_true",
        help="Print Telegram destinations and rendered digest parts.",
    )
    mode.add_argument(
        "--send-digest",
        action="store_true",
        help="Send selected entries to configured Telegram channels.",
    )
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
        if args.preview_digest:
            for part in render_topic_parts(preview_digest(config), config.destinations):
                print(f"{part.topic} → {part.destination}")
                print(part.html, end="\n\n")
            return 0
        if args.send_digest:
            delivery = export_digest(config)
            _print_dispatch(delivery)
            return int(
                bool(delivery.retried or delivery.rejected or delivery.uncertain)
            )
        if args.status:
            _print_status()
            return 0
        if args.listen_telegram:
            asyncio.run(listen_telegram(config))
            return 0
        result = run_cycle(config)
    except (ConfigError, TelegramSourceError) as error:
        parser.error(str(error))

    print(f"Received {result.received} items.")
    if result.exact_repeats:
        print(f"Found {result.exact_repeats} exact repeats in the pending batch.")
    if result.processed or result.deferred:
        print(f"Processed {result.processed} publications. Deferred {result.deferred}.")
    for source_id in result.unavailable_feeds:
        print(
            f"Feed '{source_id}' is unavailable. Imported available cached items. See --status.",
            file=sys.stderr,
        )
    return int(bool(result.unavailable_feeds))
