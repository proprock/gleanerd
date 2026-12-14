import argparse
import asyncio
import json
import os
import sys
from collections.abc import Callable, Sequence
from contextlib import ExitStack, closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from sqlite3 import Connection

from gleanerd.albums import attachments
from gleanerd.config import (
    Config,
    ConfigError,
    Destination,
    load_config,
    rss_sources,
    telegram_sources,
)
from gleanerd.decisions import print_decisions
from gleanerd.digest import DigestEntry, build_digest_entries, describe_digest_entries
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
    with_attachments,
)
from gleanerd.export.mtproto import open_mtproto_sender
from gleanerd.export.telegram import (
    BotAuthenticationError,
    DigestPart,
    RejectDelivery,
    RetryDelivery,
    Sender,
    StoryVersion,
    UncertainDelivery,
    render_topic_parts,
)
from gleanerd.export.test_run import (
    TestRunSender,
    require_no_test_run,
    send_test_parts,
    test_run_transport,
    undo_test_parts,
)
from gleanerd.export.test_selection import read_story_versions, resolve_story_versions
from gleanerd.feedback import run_feedback
from gleanerd.metrics import count, measure, observe_cycle
from gleanerd.model import configured_model
from gleanerd.preferences import select_stories, selection_profile_key
from gleanerd.processing.pipeline import process_batch
from gleanerd.processing.repeats import group_exact_copies
from gleanerd.reactions import (
    ReactionReader,
    ReactionSync,
    has_reaction_targets,
    retire_test_reaction_targets,
    sync_reactions,
)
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
    StoryUpdate,
    get_publication,
    open_database,
    pending_publications,
    record_fetch_failure,
    record_fetch_success,
    save_publication,
    save_source,
    selected_story_updates,
    source_health,
    source_retry_at,
    standalone_media_candidate,
    story_publications,
    telegram_channel_titles,
    telegram_story_message,
    write_transaction,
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
        with measure("profile_selection"):
            saved = select_stories(
                db, config, client=client, limit=_PENDING_BATCH, now=clock()
            )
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


def _article_media(
    db: Connection, update: StoryUpdate, *, sender: Sender | None, single_media: bool
) -> tuple[int, tuple[int, ...]] | None:
    if album := attachments(db, update.story_id, update.number):
        peer, ids = album
        return peer, ids[:1] if single_media else ids
    probe = getattr(sender, "has_standalone", None)
    if (
        probe is not None
        and (source := standalone_media_candidate(db, update.story_id, update.number))
        and probe(*source)
    ):
        return source[0], (source[1],)
    return None


def _article_codes(
    db: Connection, updates: Sequence[tuple[str, StoryUpdate]], sender: Sender | None
) -> dict[StoryVersion, str]:
    lookup = getattr(sender, "original_code", None)
    if lookup is None:
        if updates:
            raise ConfigError("The export sender cannot retrieve original code.")
        return {}
    blocks = {}
    for _, update in updates:
        version = (update.story_id, update.number)
        if (
            (original := telegram_story_message(db, *version))
            and (code := lookup(*original))
            and len(code) <= 1000
        ):
            blocks[version] = code
    return blocks


def _pending_parts(
    db: Connection, config: Config, draft_key: str, *, sender: Sender | None = None
) -> list[DigestPart]:
    client = configured_model(config)
    profile = selection_profile_key(config, client)
    routes = sorted(config.destinations.items())
    updates = list(
        selected_story_updates(
            db, topics=tuple(config.destinations), limit=_PENDING_BATCH
        )
    )
    ordered = [(topic, update.story_id, update.number) for topic, update in updates]
    draft_scope: list[object] = [
        profile,
        routes,
        sorted(telegram_channel_titles(db).items()),
        config.announcement_mode or "lead",
        config.announcement_max_chars,
        "mtproto-caption" if config.telegram_transport == "mtproto" else "bot",
        "sources-ordered-by-publication-time-v1",
    ]
    if config.telegram_debug:
        review_entries = describe_digest_entries(db, config, updates, client=None)
        draft_scope.append(
            (
                "debug-local-times-v1",
                [
                    (
                        entry.story_id,
                        entry.number,
                        [
                            (
                                link.url,
                                link.published_at.astimezone().isoformat()
                                if link.published_at is not None
                                and link.published_at.utcoffset() is not None
                                else None,
                            )
                            for link in entry.source_links
                        ],
                    )
                    for entry in review_entries
                ],
            )
        )
    if config.single_media:
        draft_scope.append("single-media")
    if config.uses_legacy_announcements:
        draft_scope.extend(
            (
                "excerpt_options",
                config.direct_excerpts,
                config.direct_excerpt_max_chars,
                config.indexed_excerpts,
            )
        )
    media = {
        (update.story_id, update.number): media
        for _, update in updates
        if (
            media := _article_media(
                db, update, sender=sender, single_media=config.single_media
            )
        )
    }
    if media:
        draft_scope.extend(("album_versions", sorted(media)))
    code_blocks = _article_codes(db, updates, sender) if config.include_code else {}
    if code_blocks:
        draft_scope.extend(("code-blocks", sorted(code_blocks.items())))
    if config.group_articles:
        draft_scope.extend(("group_articles", ordered))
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
            any((topic, story, number) in eligible for topic in part.topic.split(","))
            for part in cached
            for story, number in part.updates
        ):
            count("digest_preparation", cached_parts=len(cached))
            return with_attachments(
                media, cached, captions=config.telegram_transport == "mtproto"
            )
        clear_draft(db, draft_key, draft_profile)

    entries = build_digest_entries(db, config, client=client, routed_only=True)
    parts = render_topic_parts(
        entries,
        config.destinations,
        group_articles=config.group_articles,
        album_versions=frozenset(media),
        caption_media=config.telegram_transport == "mtproto",
        code_blocks=code_blocks,
        debug=config.telegram_debug,
    )
    count("digest_preparation", entries=len(entries), parts=len(parts))
    return (
        with_attachments(
            media,
            save_draft(db, draft_key, draft_profile, parts),
            captions=config.telegram_transport == "mtproto",
        )
        if parts
        else []
    )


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
    with (
        export_lock(data_dir),
        closing(open_database(database)) as db,
        ExitStack() as stack,
    ):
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
        sender = None
        if (
            config.include_code
            and next(
                selected_story_updates(db, topics=tuple(config.destinations), limit=1),
                None,
            )
            is not None
        ):
            sender = stack.enter_context(
                open_mtproto_sender(data_dir, config.destinations.values())
            )
        parts = _pending_parts(db, config, slot or "manual-preview", sender=sender)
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


def export_test_digest(
    config: Config,
    topic: str,
    *,
    limit: int = 3,
    media_only: bool = False,
    sources: Sequence[str] = (),
    source_file: Path | None = None,
    with_code: bool = False,
    data_dir: Path = Path(".local"),
    sender: TestRunSender | None = None,
) -> DispatchResult:
    destination = config.destinations.get(topic)
    if not isinstance(destination, int):
        raise ConfigError(
            "Choose a configured topic with a numeric Telegram channel ID for test export."
        )
    if not 1 <= limit <= 10:
        raise ConfigError("Test digest limit must be from 1 to 10 articles.")
    if sources and (
        len(sources) > 10 or len(set(sources)) != len(sources) or media_only
    ):
        raise ConfigError(
            "Choose up to ten distinct original links without the media-only filter."
        )
    if source_file is not None and (sources or media_only or limit != 3 or with_code):
        raise ConfigError("Use a test digest file by itself to choose the articles.")
    if with_code and (not sources or config.telegram_transport != "mtproto"):
        raise ConfigError(
            "Showing original code requires specific source links and MTProto transport."
        )
    versions = read_story_versions(source_file) if source_file is not None else ()
    database = data_dir / "gleanerd.sqlite3"
    if not database.exists():
        if versions:
            raise ConfigError(
                "Create the local gleanerd database before using an export list."
            )
        return DispatchResult()
    with (
        export_lock(data_dir),
        closing(open_database(database)) as db,
        ExitStack() as stack,
    ):
        require_no_test_run(db)
        if versions:
            candidates = iter(resolve_story_versions(db, topic, versions))
            limit = len(versions)
        else:
            candidates = selected_story_updates(
                db, topics=(topic,), limit=None if media_only or sources else limit
            )
        if sources:
            found = {}
            for pair in candidates:
                item = get_publication(db, pair[1].publication_id)
                if item and item.publication.original_url in sources:
                    found.setdefault(item.publication.original_url, pair)
            if any(url not in found for url in sources):
                raise ConfigError(
                    "One or more original links are not eligible for this test topic."
                )
            candidates = iter(found[url] for url in sources)
            limit = len(sources)
        if sender is None and config.telegram_transport == "mtproto":
            sender = stack.enter_context(open_mtproto_sender(data_dir, (destination,)))
        updates = []
        media = {}
        for routed_topic, update in candidates:
            version = (update.story_id, update.number)
            if attachment := _article_media(
                db, update, sender=sender, single_media=config.single_media
            ):
                media[version] = attachment
            elif media_only:
                continue
            updates.append((routed_topic, update))
            if len(updates) == limit:
                break
        if not updates:
            return DispatchResult()
        entries = describe_digest_entries(
            db, config, updates, client=None if versions else configured_model(config)
        )
        code_blocks = (
            _article_codes(db, updates, sender)
            if with_code or config.include_code
            else {}
        )
        if with_code:
            parts = []
            for entry in entries:
                parts.extend(
                    render_topic_parts(
                        [entry],
                        config.destinations,
                        album_versions=frozenset(media),
                        caption_media=True,
                        code_blocks=code_blocks,
                        debug=config.telegram_debug,
                    )
                )
        else:
            parts = render_topic_parts(
                entries,
                config.destinations,
                group_articles=config.group_articles,
                album_versions=frozenset(media),
                caption_media=config.telegram_transport == "mtproto",
                code_blocks=code_blocks,
                debug=config.telegram_debug,
            )
        if sender is None:
            if config.telegram_transport == "mtproto":
                sender = stack.enter_context(
                    open_mtproto_sender(data_dir, (destination,))
                )
            else:
                sender = BotSender(os.environ.get("GLEANERD_TELEGRAM_BOT_TOKEN", ""))
        return send_test_parts(
            db,
            sender,
            destination,
            with_attachments(
                media, parts, captions=config.telegram_transport == "mtproto"
            ),
            transport=config.telegram_transport,
        )


def undo_test_digest(
    *,
    data_dir: Path = Path(".local"),
    sender: TestRunSender | None = None,
    confirmed_removed: bool = False,
) -> int:
    database = data_dir / "gleanerd.sqlite3"
    if not database.exists():
        return 0
    with (
        export_lock(data_dir),
        closing(open_database(database)) as db,
        ExitStack() as stack,
    ):
        if confirmed_removed:
            with write_transaction(db):
                for row in db.execute(
                    "SELECT destination, message_ids FROM telegram_test_parts WHERE message_ids IS NOT NULL"
                ):
                    retire_test_reaction_targets(
                        db, row["destination"], json.loads(row["message_ids"])
                    )
                db.execute("DELETE FROM telegram_test_parts")
            return 0
        transport = test_run_transport(db)
        if transport is None:
            return 0
        if sender is None:
            if transport == "mtproto":
                destinations = tuple(
                    row[0]
                    for row in db.execute(
                        "SELECT DISTINCT destination FROM telegram_test_parts"
                    )
                )
                sender = stack.enter_context(
                    open_mtproto_sender(data_dir, destinations)
                )
            else:
                sender = BotSender(os.environ.get("GLEANERD_TELEGRAM_BOT_TOKEN", ""))
        return undo_test_parts(db, sender)


def export_due_digest(
    config: Config,
    *,
    data_dir: Path = Path(".local"),
    clock: Callable[[], datetime] = _utc_now,
    sender: Sender | None = None,
) -> DispatchResult:
    if config.telegram_mode == "stream":
        return _run_export(config, data_dir, clock, sender, scheduled=False)
    if config.export_schedule is None:
        return DispatchResult()
    return _run_export(config, data_dir, clock, sender, scheduled=True)


def collect_telegram_reactions(
    config: Config,
    *,
    data_dir: Path = Path(".local"),
    clock: Callable[[], datetime] = _utc_now,
) -> ReactionSync:
    database = data_dir / "gleanerd.sqlite3"
    if not database.exists():
        return ReactionSync()
    destinations = tuple(config.destinations.values())
    with export_lock(data_dir), closing(open_database(database)) as db:
        if not has_reaction_targets(db, destinations):
            return ReactionSync()
        with open_mtproto_sender(data_dir, destinations) as reader:
            return sync_reactions(db, destinations, reader, now=clock())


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
    with (
        export_lock(data_dir),
        closing(open_database(database)) as db,
        ExitStack() as stack,
    ):
        recovered = recover_inflight(db)
        rejected = reject_changed_routes(db, config.destinations)
        now = clock()
        slot = (
            config.export_schedule.edition_key(now)
            if scheduled and config.export_schedule
            else None
        )
        stage = not scheduled or (slot is not None and not edition_exists(db, slot))
        destinations = tuple(config.destinations.values())
        poll = (stage or ready_to_send(db, now)) and has_reaction_targets(
            db, destinations
        )
        if (
            sender is None
            and config.telegram_transport == "mtproto"
            and (
                ready_to_send(db, now)
                or (
                    stage
                    and next(
                        selected_story_updates(
                            db, topics=tuple(config.destinations), limit=1
                        ),
                        None,
                    )
                    is not None
                )
            )
        ):
            sender = stack.enter_context(open_mtproto_sender(data_dir, destinations))
        if poll and config.telegram_transport == "mtproto":
            try:
                if sender is None:
                    sender = stack.enter_context(
                        open_mtproto_sender(data_dir, destinations)
                    )
                if isinstance(sender, ReactionReader):
                    result = sync_reactions(db, destinations, sender, now=now)
                    count(
                        "telegram_reactions",
                        checked=result.checked,
                        changed=result.changed,
                        failed_channels=result.failed_channels,
                    )
                    if result.failed_channels:
                        print(
                            "Telegram reaction read failed for an output channel. It will be retried.",
                            file=sys.stderr,
                        )
            except (
                ConfigError,
                RejectDelivery,
                RetryDelivery,
                UncertainDelivery,
                BotAuthenticationError,
            ):
                print(
                    "Telegram reaction sync could not open the reader session. It will be retried.",
                    file=sys.stderr,
                )
        if stage:
            with measure("digest_preparation"):
                parts = _pending_parts(
                    db, config, slot or "manual-preview", sender=sender
                )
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
        "--decisions",
        nargs="?",
        const=20,
        type=int,
        metavar="COUNT",
        help="Review local publication decisions as JSON Lines (default 20).",
    )
    parser.add_argument(
        "--outcome",
        choices=("accepted", "rejected", "duplicate", "skipped", "pending"),
        help="Filter --decisions by outcome.",
    )
    parser.add_argument(
        "--publication-id",
        type=int,
        help="Limit --decisions to one local publication ID.",
    )
    parser.add_argument(
        "--history",
        action="store_true",
        help="Include earlier committed decisions with --decisions.",
    )
    mode.add_argument(
        "--preview-digest",
        action="store_true",
        help="Print Telegram destinations and rendered digest parts.",
    )
    mode.add_argument(
        "--sync-reactions",
        action="store_true",
        help="Read and save owner reactions without publishing any messages.",
    )
    mode.add_argument(
        "--send-digest",
        action="store_true",
        help="Send selected entries to configured Telegram channels.",
    )
    mode.add_argument(
        "--test-send-digest",
        metavar="TOPIC",
        help="Send a reversible sample to one configured Telegram topic.",
    )
    mode.add_argument(
        "--undo-test-digest",
        action="store_true",
        help="Delete the active test export from Telegram and clear its journal.",
    )
    parser.add_argument(
        "--test-digest-limit", type=int, help="Send 1 to 10 test articles (default 3)."
    )
    parser.add_argument(
        "--test-digest-with-media",
        action="store_true",
        help="Sample only articles with copyable Telegram attachments.",
    )
    parser.add_argument(
        "--test-digest-source",
        action="append",
        metavar="URL",
        help="Select an eligible article by its original URL. Repeat to set the order.",
    )
    parser.add_argument(
        "--test-digest-file",
        type=Path,
        metavar="PATH",
        help="Select exact story versions from a local file in its listed order.",
    )
    parser.add_argument(
        "--test-digest-with-code",
        action="store_true",
        help="Include original code in a test selected by URL using MTProto.",
    )
    parser.add_argument(
        "--confirm-test-removed",
        action="store_true",
        help="Clear the test journal after manually removing all remaining test posts.",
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
    if args.test_send_digest is None and (
        args.test_digest_limit is not None
        or args.test_digest_with_media
        or args.test_digest_source
        or args.test_digest_file is not None
        or args.test_digest_with_code
    ):
        parser.error("Test sample options require --test-send-digest.")
    if args.test_digest_file is not None and (
        args.test_digest_source
        or args.test_digest_limit is not None
        or args.test_digest_with_media
        or args.test_digest_with_code
    ):
        parser.error("--test-digest-file cannot be combined with other sample options.")
    if args.test_digest_source and args.test_digest_limit is not None:
        parser.error("--test-digest-source sets the sample size.")
    if args.confirm_test_removed and not args.undo_test_digest:
        parser.error("--confirm-test-removed requires --undo-test-digest.")
    if args.decisions is None and (
        args.history or args.outcome or args.publication_id is not None
    ):
        parser.error("--history, --outcome and --publication-id require --decisions.")
    if args.decisions is not None and not 1 <= args.decisions < 2**63:
        parser.error(
            "--decisions requires a positive count within the SQLite integer range."
        )
    if args.publication_id is not None and not 1 <= args.publication_id < 2**63:
        parser.error("--publication-id requires a positive SQLite ID.")
    if args.history and args.outcome == "pending":
        parser.error(
            "Pending work has no final decision. Use --decisions --outcome pending without --history."
        )
    if args.feedback_term is not None and not args.feedback:
        parser.error("--feedback-term requires --feedback.")
    if args.feedback_stories is not None and args.feedback_stories < 1:
        parser.error("--feedback-stories requires a positive count.")

    try:
        config = load_config(args.config)
        if args.decisions is not None:
            database = Path(".local/gleanerd.sqlite3")
            if database.is_file():
                with closing(open_database(database)) as db:
                    print_decisions(
                        db,
                        limit=args.decisions,
                        outcome=args.outcome,
                        publication_id=args.publication_id,
                        history=args.history,
                    )
            return 0
        if args.sync_reactions:
            reactions = collect_telegram_reactions(config)
            print(
                f"Telegram reactions checked: {reactions.checked}. Changes: {reactions.changed}. Failed channels: {reactions.failed_channels}."
            )
            return int(bool(reactions.failed_channels))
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
        if args.test_send_digest is not None:
            delivery = export_test_digest(
                config,
                args.test_send_digest,
                limit=3 if args.test_digest_limit is None else args.test_digest_limit,
                media_only=args.test_digest_with_media,
                sources=args.test_digest_source or (),
                source_file=args.test_digest_file,
                with_code=args.test_digest_with_code,
            )
            _print_dispatch(delivery)
            return int(bool(delivery.rejected or delivery.uncertain))
        if args.undo_test_digest:
            removed = undo_test_digest(confirmed_removed=args.confirm_test_removed)
            print(f"Test export cleared. Telegram messages removed: {removed}.")
            return 0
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
    except (
        ConfigError,
        TelegramSourceError,
        BotAuthenticationError,
        RetryDelivery,
    ) as error:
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
