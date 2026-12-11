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
    Destination,
    load_config,
    rss_sources,
    telegram_sources,
)
from gleanerd.digest import DigestEntry, build_digest_entries
from gleanerd.export.bot import BotSender
from gleanerd.export.delivery import (
    DispatchResult,
    clear_draft,
    delivery_status,
    dispatch_pending,
    edition_deliveries,
    edition_exists,
    export_lock,
    preview_pending_deliveries,
    read_draft,
    ready_to_send,
    recover_inflight,
    reject_changed_routes,
    save_draft,
    stage_edition,
)
from gleanerd.export.telegram import DigestPart, Sender, render_topic_parts
from gleanerd.feedback import run_feedback
from gleanerd.metrics import count, measure, observe_cycle
from gleanerd.model import configured_model
from gleanerd.preferences import select_stories, selection_profile_key
from gleanerd.processing.pipeline import process_batch
from gleanerd.processing.repeats import group_exact_copies
from gleanerd.sources.rss import cached_publications, open_feed_cache, refresh_feed
from gleanerd.sources.telegram import (
    TelegramSourceError,
    open_user_client,
    wait_for_disconnect,
    watch_channel,
)
from gleanerd.sources.telegram_folders import (
    apply_folder_sources,
    discover_folder_sources,
    save_folder_sources,
)
from gleanerd.storage import (
    Source,
    SourceHealth,
    open_database,
    pending_publications,
    record_fetch_failure,
    record_fetch_success,
    reopen_ignored_publications,
    save_publication,
    save_source,
    selected_story_updates,
    source_health,
    source_retry_at,
    story_publications,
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
    config = apply_folder_sources(config, data_dir)
    feeds = rss_sources(config)
    database = data_dir / "gleanerd.sqlite3"
    if not feeds and not database.exists():
        return CycleResult(received=0)

    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(open_database(database)) as db:
        if feeds:
            with measure("source_ingestion"):
                result = _import_feeds(db, data_dir, feeds, clock)
            count(
                "source_ingestion",
                received=result.received,
                unavailable_feeds=len(result.unavailable_feeds),
            )
        else:
            result = CycleResult(0)
        with measure("exact_copy_batch_summary"):
            pending = pending_publications(db, limit=_PENDING_BATCH)
            groups = group_exact_copies(pending)
        result = replace(result, exact_repeats=len(pending) - len(groups))
        client = configured_model(config)
        if process_pending is not None:
            process_pending(db)
        elif client:
            with measure("grouping"):
                processed = process_batch(
                    db, config, client, now=clock(), limit=_PENDING_BATCH
                )
            result = replace(
                result, processed=processed.processed, deferred=processed.deferred
            )
        elif reopened := reopen_ignored_publications(db, {}):
            count("early_criteria", reopened=reopened)
        with measure("profile_selection"):
            saved = select_stories(db, config, client=client, limit=_PENDING_BATCH)
        count("profile_selection", saved=saved)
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


@dataclass(frozen=True)
class TelegramPreview:
    topic: str
    destination: Destination
    html: str
    status: str | None = None


def _pending_parts(db: Connection, config: Config, draft_key: str) -> list[DigestPart]:
    client = configured_model(config)
    profile = selection_profile_key(config, client)
    routes = sorted(config.destinations.items())
    ordered = [
        (topic, update.story_id, update.number)
        for topic, update in selected_story_updates(db, profile, limit=_PENDING_BATCH)
    ]
    draft_scope: list[object] = [profile, routes]
    if config.criteria_mode == "apply":
        # A late highlight can change eligibility, priority, or the attribution links.
        links = {
            story: [
                (item.id, item.revision, kind)
                for item, kind in story_publications(db, story)
            ]
            for story in dict.fromkeys(story for _, story, _ in ordered)
        }
        draft_scope.extend((ordered, links))
    draft_profile = sha256(
        json.dumps(draft_scope, separators=(",", ":")).encode()
    ).hexdigest()
    eligible = set(ordered)
    cached = read_draft(db, draft_key, draft_profile)
    if cached:
        if all(
            (part.topic, story, number) in eligible
            for part in cached
            for story, number in part.updates
        ):
            count("digest_preparation", cached_parts=len(cached))
            return cached
        clear_draft(db, draft_key, draft_profile)

    entries = build_digest_entries(db, config, client=client)
    parts = render_topic_parts(entries, config.destinations)
    count("digest_preparation", entries=len(entries), parts=len(parts))
    return save_draft(db, draft_key, draft_profile, parts) if parts else []


def preview_telegram(
    config: Config, *, data_dir: Path = Path(".local"), now: datetime | None = None
) -> list[TelegramPreview]:
    timestamp = now or _utc_now()
    slot = (
        config.export_schedule.edition_key(timestamp)
        if config.export_schedule
        else None
    )
    database = data_dir / "gleanerd.sqlite3"
    if not database.exists():
        return []
    with export_lock(data_dir), closing(open_database(database)) as db:
        previews = {
            item.key: TelegramPreview(
                item.topic, item.destination, item.html, item.status
            )
            for item in preview_pending_deliveries(db, timestamp, config.destinations)
        }
        if slot and edition_exists(db, slot):
            for item in edition_deliveries(db, slot):
                previews.setdefault(
                    item.key,
                    TelegramPreview(
                        item.topic, item.destination, item.html, item.status
                    ),
                )
            return list(previews.values())
        if config.export_schedule and slot is None:
            return list(previews.values())
        parts = _pending_parts(db, config, slot or "manual-preview")
        return [
            *previews.values(),
            *(
                TelegramPreview(part.topic, part.destination, part.html)
                for part in parts
            ),
        ]


def export_digest(
    config: Config,
    *,
    data_dir: Path = Path(".local"),
    clock: Callable[[], datetime] = _utc_now,
    sender: Sender | None = None,
) -> DispatchResult:
    return _run_export(config, data_dir, clock, sender, scheduled=False)


def export_due_digest(
    config: Config,
    *,
    data_dir: Path = Path(".local"),
    clock: Callable[[], datetime] = _utc_now,
    sender: Sender | None = None,
) -> DispatchResult:
    if config.export_schedule is None:
        return DispatchResult()
    return _run_export(config, data_dir, clock, sender, scheduled=True)


def _run_export(
    config: Config,
    data_dir: Path,
    clock: Callable[[], datetime],
    sender: Sender | None,
    *,
    scheduled: bool,
) -> DispatchResult:
    database = data_dir / "gleanerd.sqlite3"
    if not database.exists():
        return DispatchResult()
    with export_lock(data_dir), closing(open_database(database)) as db:
        recovered = recover_inflight(db)
        rejected = reject_changed_routes(db, config.destinations)
        now = clock()
        slot = (
            config.export_schedule.edition_key(now)
            if scheduled and config.export_schedule
            else None
        )
        if not scheduled or (slot is not None and not edition_exists(db, slot)):
            with measure("digest_preparation"):
                parts = _pending_parts(db, config, slot or "manual-preview")
                if parts:
                    stage_edition(
                        db, slot or _manual_edition_key(parts), parts, now=now
                    )
        if not ready_to_send(db, clock()):
            return DispatchResult(uncertain=recovered, rejected=rejected)
        if sender is None:
            sender = BotSender(os.environ.get("GLEANERD_TELEGRAM_BOT_TOKEN", ""))
        result = dispatch_pending(db, sender, clock=clock)
        return replace(
            result,
            uncertain=result.uncertain + recovered,
            rejected=result.rejected + rejected,
        )


def _manual_edition_key(parts: Sequence[DigestPart]) -> str:
    versions = sorted(version for part in parts for version in part.updates)
    fingerprint = sha256(
        json.dumps(versions, separators=(",", ":")).encode()
    ).hexdigest()
    return f"manual/{fingerprint[:24]}"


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
    if not inputs and not config.telegram_folders:
        return
    outputs = config.export_channels.union(config.destinations.values())
    async with open_user_client(data_dir / "telegram.session") as client:
        with closing(open_database(data_dir / "gleanerd.sqlite3")) as db:
            if config.telegram_folders:
                try:
                    groups = await discover_folder_sources(client, config, db)
                except TelegramSourceError as error:
                    save_folder_sources(config, data_dir, {})
                    if not inputs:
                        raise
                    print(error, file=sys.stderr)
                    groups = {}
                else:
                    save_folder_sources(config, data_dir, groups)
                inputs = telegram_sources(apply_folder_sources(config, data_dir))
                for key, group in groups.items():
                    print(
                        f"Telegram folder '{key}': {len(group)} configured channels.",
                        flush=True,
                    )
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
    mode.add_argument(
        "--feedback-stories",
        nargs="?",
        const=20,
        type=int,
        metavar="COUNT",
        help="List recent story IDs and feedback. Defaults to 20 stories.",
    )
    mode.add_argument(
        "--feedback",
        nargs=2,
        metavar=("STORY_ID", "JUDGMENT"),
        help="Record interesting, irrelevant, or incorrectly-grouped feedback.",
    )
    mode.add_argument(
        "--suggest-profile",
        action="store_true",
        help="Review suggested interest edits.",
    )
    parser.add_argument(
        "--feedback-term", help="Optional phrase for profile suggestions."
    )
    args = parser.parse_args(argv)
    if args.feedback_term is not None and not args.feedback:
        parser.error("--feedback-term requires --feedback.")
    if args.feedback_stories is not None and args.feedback_stories < 1:
        parser.error("--feedback-stories requires a positive count.")

    try:
        config = load_config(args.config)
        if not args.listen_telegram:
            config = apply_folder_sources(config, Path(".local"))
        if args.feedback_stories is not None or args.feedback or args.suggest_profile:
            run_feedback(
                config,
                limit=args.feedback_stories,
                rating=args.feedback,
                term=args.feedback_term,
            )
            return 0
        if args.preview_digest:
            for part in preview_telegram(config):
                status = f" [{part.status}]" if part.status else ""
                print(f"{part.topic} → {part.destination}{status}")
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
        with observe_cycle():
            result = run_cycle(config)
            count(
                "cycle",
                received=result.received,
                processed=result.processed,
                deferred=result.deferred,
            )
            scheduled = export_due_digest(config)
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
    if scheduled != DispatchResult():
        _print_dispatch(scheduled)
    return int(
        bool(
            result.unavailable_feeds
            or scheduled.retried
            or scheduled.rejected
            or scheduled.uncertain
        )
    )
