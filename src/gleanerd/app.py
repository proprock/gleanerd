import argparse
import asyncio
import json
import os
import time
from collections import Counter
from collections.abc import Callable, Coroutine, Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import ExitStack, closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from sqlite3 import Connection
from typing import NoReturn

from telethon import TelegramClient
from telethon.errors import FloodWaitError, RPCError

from gleanerd.albums import attachments
from gleanerd.config import (
    Config,
    ConfigError,
    Destination,
    load_config,
    rss_sources,
    telegram_history_page_size,
    telegram_initial_history,
    telegram_sources,
)
from gleanerd.decisions import print_decisions
from gleanerd.diagnostics import (
    channel_label,
    channel_title,
    describe,
    describe_failure,
    log,
    without_query,
)
from gleanerd.digest import (
    DigestEntry,
    build_digest_entries,
    describe_digest_entries,
    is_source_url,
)
from gleanerd.export.bot import BotSender, submit_keyboard
from gleanerd.export.channels import (
    apply_topic_channels,
    ensure_labeling_channel,
    ensure_topic_channels,
    labeling_channel,
)
from gleanerd.export.commands import MENU, OwnerCommands
from gleanerd.export.delivery import (
    DispatchResult,
    delivery_status,
    dispatch_pending,
    edition_deliveries,
    edition_exists,
    export_lock,
    preview_pending_deliveries,
    ready_to_send,
    recover_inflight,
    reject_changed_routes,
    stage_edition,
    with_attachments,
)
from gleanerd.export.labeling import (
    LabelSender,
    SummarySender,
    publish_questionnaire,
    read_questionnaire,
    send_summary,
)
from gleanerd.export.mtproto import open_mtproto_sender, share_listener_client
from gleanerd.export.reaction_memory import (
    ReactionSetter,
    record_reactions,
    record_sent,
    remembered_reactions,
    restore_reactions,
)
from gleanerd.export.summary import (
    UnreadMarker,
    close_exports,
    forget_test_exports,
    has_open_exports,
    record_export,
    record_finished_editions,
)
from gleanerd.export.telegram import (
    DigestPart,
    RejectDelivery,
    RetryDelivery,
    Sender,
    StoryVersion,
    TelegramAuthenticationError,
    UncertainDelivery,
    render_topic_parts,
    shared_topic_tags,
)
from gleanerd.export.test_run import (
    TestRunSender,
    has_test_run,
    require_no_test_run,
    send_test_parts,
    undo_test_parts,
)
from gleanerd.export.test_selection import read_story_versions, resolve_story_versions
from gleanerd.export.trash import trash_parts
from gleanerd.hashtags import normalize_tag
from gleanerd.listener_requests import (
    ListenerBusyError,
    RequestOutcome,
    fail_stale_requests,
    listener_lock,
    listener_running,
    run_pending_request,
    submit_request,
    wait_for_request,
)
from gleanerd.metrics import count, measure, observe_cycle
from gleanerd.model import configured_model
from gleanerd.preferences import select_stories
from gleanerd.processing.pipeline import process_batch
from gleanerd.processing.repeats import group_exact_copies
from gleanerd.reactions import (
    REACTION_MEANINGS,
    ReactionReader,
    ReactionSync,
    has_reaction_targets,
    rejection_reactions,
    retire_test_reaction_targets,
    sync_reactions,
    trash_agreements,
)
from gleanerd.sources.rss import cached_publications, open_feed_cache, refresh_feed
from gleanerd.sources.telegram import (
    DialogState,
    TelegramSourceError,
    open_user_client,
    read_dialogs,
    wait_for_disconnect,
    watch_channel,
)
from gleanerd.sources.telegram_folders import (
    apply_folder_sources,
    discover_folder_sources,
    save_folder_sources,
)
from gleanerd.sources.telegram_read import serve_read_button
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
    set_source_tag,
    source_health,
    source_retry_at,
    standalone_media_candidate,
    telegram_story_message,
    write_transaction,
)

_RETRY_DELAY = timedelta(minutes=5)
_PENDING_BATCH = 100
_REQUEST_POLL_SECONDS = 1.0
_SCHEDULE_CHECK_SECONDS = 60.0


@dataclass(frozen=True)
class CycleResult:
    received: int
    unavailable_feeds: tuple[str, ...] = ()
    # Why each unavailable feed has no fresh items: an error or a retry wait.
    feed_reasons: tuple[tuple[str, str], ...] = ()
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
    config = apply_topic_channels(apply_folder_sources(config, data_dir), data_dir)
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
    reasons: list[tuple[str, str]] = []
    with closing(open_feed_cache(data_dir / "feeds.sqlite3")) as cache:
        for source_id, url in feeds.items():
            save_source(db, Source(source_id, "rss", url))
            retry_at = source_retry_at(db, source_id)
            if retry_at is not None and clock() < retry_at:
                unavailable_feeds.append(source_id)
                reasons.append(
                    (
                        source_id,
                        f"waiting after an earlier failure until {retry_at:%Y-%m-%dT%H:%M:%S%z}",
                    )
                )
            elif (reason := refresh_feed(cache, url)) is None:
                record_fetch_success(db, source_id, clock())
            else:
                unavailable_feeds.append(source_id)
                reasons.append((source_id, reason))
                record_fetch_failure(
                    db,
                    source_id,
                    kind="rss",
                    error=f"Feed refresh failed: {reason}",
                    retry_at=clock() + _RETRY_DELAY,
                )

            for publication in cached_publications(cache, source_id=source_id, url=url):
                received += save_publication(db, publication)

    return CycleResult(received, tuple(unavailable_feeds), feed_reasons=tuple(reasons))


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
    return {
        (update.story_id, update.number): code
        for _, update in updates
        if (code := _article_code(db, update, sender))
    }


def _article_code(
    db: Connection, update: StoryUpdate, sender: Sender | None
) -> str | None:
    lookup = getattr(sender, "original_code", None)
    if lookup is None:
        raise ConfigError("The export sender cannot retrieve original code.")
    original = telegram_story_message(db, update.story_id, update.number)
    code = lookup(*original) if original else None
    return code if code and len(code) <= 1000 else None


def _story_extras(
    db: Connection,
    config: Config,
    update: StoryUpdate,
    sender: Sender | None,
    sleep: Callable[[float], None] | None,
) -> tuple[tuple[int, tuple[int, ...]] | None, str | None] | None:
    """A story's source media and code; None when composing must stop here."""
    while True:
        try:
            return (
                _article_media(
                    db, update, sender=sender, single_media=config.single_media
                ),
                _article_code(db, update, sender) if config.include_code else None,
            )
        except RetryDelivery as error:
            if sleep is None or not error.retry_after:
                return None
            log(
                "digest_preparation",
                f"Telegram asked to wait {error.retry_after} s while composing "
                f"story {update.story_id} version {update.number} "
                f"(publication {update.publication_id}); composing goes on after "
                f"it. {describe(error)}",
                level="WARN",
                source_id=update.source_id,
            )
            sleep(error.retry_after)


def _pending_parts(
    db: Connection,
    config: Config,
    *,
    sender: Sender | None = None,
    now: datetime | None = None,
    sleep: Callable[[float], None] | None = None,
) -> list[DigestPart]:
    """Compose up to a batch of stories, reading their source posts.

    When Telegram asks to wait, ``sleep`` waits as told and composing goes
    on; without it (a preview) composing stops and the rest waits.
    """
    updates = []
    media = {}
    code_blocks = {}
    # Read the batch first: waiting for Telegram with an open cursor would hold
    # the database's read lock and fail the listener's writes.
    selected = list(
        selected_story_updates(
            db, topics=tuple(config.destinations), limit=config.export_batch
        )
    )
    for routed_topic, update in selected:
        version = (update.story_id, update.number)
        found = _story_extras(db, config, update, sender, sleep)
        if found is None:
            # Telegram asked to wait: send what is ready, compose the rest later.
            count("digest_preparation", deferred_by_wait=1)
            break
        attachment, code = found
        updates.append((routed_topic, update))
        if attachment:
            media[version] = attachment
        if code:
            code_blocks[version] = code
    entries = describe_digest_entries(db, config, updates, client=None)
    parts = render_topic_parts(
        entries,
        config.destinations,
        album_versions=frozenset(media),
        code_blocks=code_blocks,
        debug=config.telegram_debug,
        topic_tags=shared_topic_tags(config),
    )
    rejected = trash_parts(db, config, now=now or _utc_now(), limit=config.export_batch)
    trash = {"rejected": len(rejected)} if config.trash else {}
    count("digest_preparation", entries=len(entries), parts=len(parts), **trash)
    return [*with_attachments(media, parts), *rejected]


def _has_selected_updates(db: Connection, config: Config) -> bool:
    topics = tuple(config.destinations)
    return next(selected_story_updates(db, topics=topics, limit=1), None) is not None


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
        if config.include_code and _has_selected_updates(db, config):
            sender = stack.enter_context(
                open_mtproto_sender(data_dir, config.destinations.values())
            )
        parts = _pending_parts(db, config, sender=sender)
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
    bot: Sender | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> DispatchResult:
    """Export pending news, waiting through Telegram's pause requests."""
    return _run_export(
        config, data_dir, clock, sender, bot, scheduled=False, sleep=sleep
    )


def export_test_digest(
    config: Config,
    topic: str,
    *,
    limit: int | None = None,
    media_only: bool = False,
    sources: Sequence[str] = (),
    source_file: Path | None = None,
    with_code: bool = False,
    data_dir: Path = Path(".local"),
    sender: TestRunSender | None = None,
    reaction_memory: Path | None = None,
    skip_labeled: bool = False,
) -> DispatchResult:
    destination = config.destinations.get(topic)
    if skip_labeled and reaction_memory is None:
        raise ConfigError("Skipping labeled stories requires a reaction memory file.")
    if not isinstance(destination, int):
        raise ConfigError(
            "Choose a configured topic with a numeric Telegram channel ID for test export."
        )
    if limit is not None and limit < 1:
        raise ConfigError("Test digest limit must be at least one article.")
    if sources and (len(set(sources)) != len(sources) or media_only):
        raise ConfigError(
            "Choose distinct original links without the media-only filter."
        )
    if source_file is not None and (
        sources or media_only or limit is not None or with_code
    ):
        raise ConfigError("Use a test digest file by itself to choose the articles.")
    if with_code and not sources:
        raise ConfigError("Showing original code requires specific source links.")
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
        if sender is None:
            sender = stack.enter_context(open_mtproto_sender(data_dir, (destination,)))
        if reaction_memory is not None:
            if not isinstance(sender, ReactionSetter):
                raise ConfigError("This Telegram sender cannot restore reactions.")
            remembered_reactions(reaction_memory)  # Reject a broken file first.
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
            if limit is not None and len(updates) == limit:
                break
        if not updates:
            return DispatchResult()
        entries = describe_digest_entries(db, config, updates, client=None)
        if skip_labeled and reaction_memory is not None:
            # Development review: show only stories the owner has not labeled.
            labeled = remembered_reactions(reaction_memory)
            kept = [
                entry
                for entry in entries
                if frozenset(_source_urls(entry)) not in labeled
            ]
            log(
                "test_export",
                f"Already labeled stories skipped: {len(entries) - len(kept)}.",
            )
            entries = kept
            versions_kept = {(entry.story_id, entry.number) for entry in entries}
            updates = [
                pair
                for pair in updates
                if (pair[1].story_id, pair[1].number) in versions_kept
            ]
            if not entries:
                return DispatchResult()
        code_blocks = (
            _article_codes(db, updates, sender)
            if with_code or config.include_code
            else {}
        )
        # One article per message, so each can be reviewed with its own reaction.
        parts = [
            part
            for entry in entries
            for part in render_topic_parts(
                [entry],
                config.destinations,
                album_versions=frozenset(media),
                code_blocks=code_blocks,
                debug=config.telegram_debug,
                topic_tags=shared_topic_tags(config),
            )
        ]
        result = send_test_parts(
            db, sender, destination, with_attachments(media, parts)
        )
        if reaction_memory is not None:
            _remember_test_links(db, sender, destination, entries, reaction_memory)
        _close_test_export(db, config, sender, destination, now=_utc_now())
        return result


def export_questionnaire(
    config: Config,
    questionnaire: Path,
    *,
    data_dir: Path = Path(".local"),
    sender: LabelSender | None = None,
    bot: SummarySender | None = None,
) -> int:
    """Publish the assistant's questionnaire to the labeling channel (L117).

    Returns the number of items sent; the bot's summary with «Submit» ends it.
    """
    destination = labeling_channel(data_dir)
    if destination is None:
        raise ConfigError(
            "The labeling channel does not exist yet; start the listener with "
            "the service bot first."
        )
    if bot is None:
        token = os.environ.get("GLEANERD_TELEGRAM_BOT_TOKEN")
        if not token:
            raise ConfigError(
                "Set GLEANERD_TELEGRAM_BOT_TOKEN: the questionnaire ends with the "
                "bot's «Submit» button."
            )
        bot = BotSender(token)
    items = read_questionnaire(questionnaire)
    with (
        export_lock(data_dir),
        closing(open_database(data_dir / "gleanerd.sqlite3")) as db,
        ExitStack() as stack,
    ):
        open_batch = db.execute(
            """SELECT batch, summary_message_id FROM label_batches
            WHERE deleted_at IS NULL LIMIT 1"""
        ).fetchone()
        if open_batch is not None:
            if open_batch["summary_message_id"] is None:
                # An interrupted publication: its «Submit» closes it.
                send_summary(
                    db,
                    bot,
                    destination,
                    open_batch["batch"],
                    keyboard=submit_keyboard(),
                )
                raise ConfigError(
                    "The previous questionnaire was interrupted; its «Submit» "
                    "summary is now in the labeling channel. Press it, then "
                    "publish again."
                )
            raise ConfigError(
                "A questionnaire is still open; press «Submit» in the labeling "
                "channel first."
            )
        if sender is None:
            sender = stack.enter_context(open_mtproto_sender(data_dir, (destination,)))
        batch = publish_questionnaire(
            db, config, sender, destination, items, now=_utc_now()
        )
        send_summary(db, bot, destination, batch, keyboard=submit_keyboard())
        return len(items)


def _source_urls(entry: DigestEntry) -> list[str]:
    return [link.url for link in entry.source_links if is_source_url(link.url)]


def _remember_test_links(
    db: Connection,
    sender: Sender,
    destination: int,
    entries: Sequence[DigestEntry],
    path: Path,
) -> None:
    """Journal each test message's links and restore matching owner labels."""
    links = {(entry.story_id, entry.number): _source_urls(entry) for entry in entries}
    # The first message of a version carries the label, also for an album.
    sent = {
        row["message_id"]: links[(row["story_id"], row["number"])]
        for row in db.execute(
            """SELECT min(message_id) AS message_id, story_id, number
            FROM telegram_reaction_targets
            WHERE destination = ? AND is_test = 1 AND active = 1
            GROUP BY story_id, number""",
            (str(destination),),
        )
        if (row["story_id"], row["number"]) in links
    }
    assert isinstance(sender, ReactionSetter)
    restored = restore_reactions(path, sender, destination, sent)
    record_sent(path, destination, sent.items())
    log(
        "test_export",
        f"Remembered reactions restored: {restored} of {len(sent)}.",
        source_id=destination,
    )


def _close_test_export(
    db: Connection,
    config: Config,
    sender: Sender,
    destination: int,
    *,
    now: datetime,
) -> None:
    """Summarize a test export like a regular one and journal the summary."""
    last = db.execute(
        """SELECT max(ids.value) FROM telegram_test_parts p
        JOIN json_each(p.message_ids) ids WHERE p.destination = ?""",
        (destination,),
    ).fetchone()[0]
    if last is None:
        return
    export_key = f"test:{now.isoformat()}"
    exported = db.execute(
        """SELECT count(DISTINCT story_id || '/' || number)
        FROM telegram_reaction_targets WHERE is_test = 1 AND active = 1"""
    ).fetchone()[0]
    with write_transaction(db):
        record_export(
            db,
            destination,
            export_key,
            None,
            now=now,
            exported=exported,
            summary=config.export_summary,
            last_message_id=last,
        )
    _close_exports(db, config, sender, None)
    _journal_test_summaries(db)


def _journal_test_summaries(db: Connection) -> None:
    """Add only separate, confirmed test summaries missing from the undo journal."""
    with write_transaction(db):
        for destination, message_id in db.execute(
            """SELECT c.destination, c.summary_message_id FROM channel_exports c
            WHERE c.export_key LIKE 'test:%' AND c.summary_html IS NOT NULL
            AND c.summary_status = 'sent' AND c.deleted_at IS NULL
            AND c.summary_message_id IS NOT NULL
            AND NOT EXISTS (
                SELECT 1 FROM telegram_test_parts p JOIN json_each(p.message_ids) ids
                WHERE p.destination = CAST(c.destination AS INTEGER)
                AND ids.value = c.summary_message_id
            )"""
        ):
            db.execute(
                """INSERT INTO telegram_test_parts (part_number, destination, message_ids)
                VALUES ((SELECT coalesce(max(part_number), 0) + 1 FROM telegram_test_parts),
                        ?, ?)""",
                (int(destination), json.dumps([message_id])),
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
        _journal_test_summaries(db)
        if confirmed_removed:
            with write_transaction(db):
                for row in db.execute(
                    "SELECT destination, message_ids FROM telegram_test_parts WHERE message_ids IS NOT NULL"
                ):
                    retire_test_reaction_targets(
                        db, row["destination"], json.loads(row["message_ids"])
                    )
                db.execute("DELETE FROM telegram_test_parts")
                forget_test_exports(db)
            return 0
        if not has_test_run(db):
            return 0
        if sender is None:
            destinations = tuple(
                row[0]
                for row in db.execute(
                    "SELECT DISTINCT destination FROM telegram_test_parts"
                )
            )
            sender = stack.enter_context(open_mtproto_sender(data_dir, destinations))
        removed = undo_test_parts(db, sender)
        if not has_test_run(db):
            with write_transaction(db):
                forget_test_exports(db)
        return removed


def export_due_digest(
    config: Config,
    *,
    data_dir: Path = Path(".local"),
    clock: Callable[[], datetime] = _utc_now,
    sender: Sender | None = None,
    bot: Sender | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> DispatchResult:
    if config.telegram_mode == "stream":
        return _run_export(
            config, data_dir, clock, sender, bot, scheduled=False, sleep=sleep
        )
    if config.export_schedule is None:
        return DispatchResult()
    return _run_export(
        config, data_dir, clock, sender, bot, scheduled=True, sleep=sleep
    )


def collect_telegram_reactions(
    config: Config,
    *,
    data_dir: Path = Path(".local"),
    clock: Callable[[], datetime] = _utc_now,
    reaction_memory: Path | None = None,
) -> ReactionSync:
    database = data_dir / "gleanerd.sqlite3"
    if not database.exists():
        return ReactionSync()
    destinations = tuple(config.destinations.values())
    result = ReactionSync()
    with export_lock(data_dir), closing(open_database(database)) as db:
        if has_reaction_targets(db, destinations):
            with open_mtproto_sender(data_dir, destinations) as reader:
                result = sync_reactions(
                    db, destinations, reader, now=clock(), sleep=time.sleep
                )
        if reaction_memory is not None:
            record_reactions(db, reaction_memory)
        return result


def _run_export(
    config: Config,
    data_dir: Path,
    clock: Callable[[], datetime],
    sender: Sender | None,
    bot: Sender | None,
    *,
    scheduled: bool,
    sleep: Callable[[float], None],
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
        if sender is None and (
            ready_to_send(db, now) or (stage and _has_selected_updates(db, config))
        ):
            sender = stack.enter_context(open_mtproto_sender(data_dir, destinations))
        if poll:
            try:
                if sender is None:
                    sender = stack.enter_context(
                        open_mtproto_sender(data_dir, destinations)
                    )
                if isinstance(sender, ReactionReader):
                    result = sync_reactions(
                        db, destinations, sender, now=now, sleep=sleep
                    )
                    count(
                        "telegram_reactions",
                        checked=result.checked,
                        changed=result.changed,
                        failed_channels=result.failed_channels,
                    )
                    if result.deferred_channels:
                        log(
                            "telegram_reactions",
                            "Telegram reactions: Telegram asked for a long wait; "
                            f"{result.deferred_channels} more output channels "
                            "are read on the next export.",
                            level="WARN",
                        )
                    for destination, reason, pending in result.failures:
                        log(
                            "telegram_reactions",
                            "Telegram reactions were not read in output channel "
                            f"{channel_label(config, destination)} "
                            f"({pending} messages); retried on the next export. "
                            f"{reason}",
                            level="WARN",
                            source_id=destination,
                            source_title=channel_title(config, destination),
                        )
            except (
                ConfigError,
                RejectDelivery,
                RetryDelivery,
                UncertainDelivery,
                TelegramAuthenticationError,
            ) as error:
                log(
                    "telegram_reactions",
                    "Telegram reaction sync could not open the reader session; "
                    f"retried on the next export. {describe(error)}",
                    level="WARN",
                )
        if stage:
            with measure("digest_preparation"):
                parts = _pending_parts(db, config, sender=sender, now=now, sleep=sleep)
                if parts:
                    stage_edition(
                        db, slot or _manual_edition_key(parts), parts, now=now
                    )
        result = DispatchResult()
        # With a bot, a new export waits for the previous export's controls.
        # Held parts go in the second round once the controls are available.
        held = bot is not None or bool(os.environ.get("GLEANERD_TELEGRAM_BOT_TOKEN"))
        for round_number in range(2):
            ready = ready_to_send(db, clock(), after_summaries=held)
            handled = result.sent + result.retried + result.uncertain + result.rejected
            if round_number and (not ready or handled >= config.export_batch):
                break
            if ready:
                if sender is None:
                    sender = stack.enter_context(
                        open_mtproto_sender(data_dir, destinations)
                    )
                result = result + dispatch_pending(
                    db,
                    sender,
                    clock=clock,
                    limit=config.export_batch - handled,
                    after_summaries=held,
                    sleep=sleep,
                    title_for=lambda destination: channel_title(config, destination),
                )
            record_finished_editions(
                db,
                config.destinations,
                now=clock(),
                summary=config.export_summary,
                problems=config.report_problems,
            )
            if has_open_exports(db):
                if sender is None:
                    sender = stack.enter_context(
                        open_mtproto_sender(data_dir, destinations)
                    )
                _close_exports(db, config, sender, bot)
        return replace(
            result,
            uncertain=result.uncertain + recovered,
            rejected=result.rejected + rejected,
        )


def _close_exports(
    db: Connection, config: Config, reader: Sender, bot: Sender | None
) -> tuple[int, ...]:
    if not isinstance(reader, UnreadMarker):
        raise ConfigError("The Telegram sender cannot mark a channel unread.")
    if bot is None:
        token = os.environ.get("GLEANERD_TELEGRAM_BOT_TOKEN")
        bot = BotSender(token) if token else None
    return close_exports(
        db,
        reader,
        bot,
        delete=config.delete_on_read,
        title_for=lambda destination: channel_title(config, destination),
    )


def _manual_edition_key(parts: Sequence[DigestPart]) -> str:
    versions = sorted(version for part in parts for version in part.updates)
    fingerprint = sha256(
        json.dumps(versions, separators=(",", ":")).encode()
    ).hexdigest()
    return f"manual/{fingerprint[:24]}"


def _print_dispatch(result: DispatchResult) -> None:
    log(
        "telegram_export",
        _dispatch_line(result),
        level="WARN"
        if result.retried or result.rejected or result.uncertain
        else "INFO",
    )


def _dispatch_line(result: DispatchResult) -> str:
    return (
        f"Telegram parts sent {result.sent}, awaiting retry {result.retried}, "
        f"uncertain {result.uncertain}, rejected {result.rejected}."
        + (f" Telegram waits: {result.wait} s." if result.wait else "")
    )


TELEGRAM_COMMANDS = frozenset(
    {"send_digest", "sync_reactions", "test_send_digest", "undo_test_digest"}
)


def _optional_path(value: object) -> Path | None:
    return Path(value) if isinstance(value, str) else None


def run_telegram_command(
    config: Config,
    command: str,
    arguments: Mapping[str, object],
    *,
    data_dir: Path = Path(".local"),
) -> RequestOutcome:
    """Run a command that needs the Telegram session and describe its outcome."""
    if command == "sync_reactions":
        reactions = collect_telegram_reactions(
            config,
            data_dir=data_dir,
            reaction_memory=_optional_path(arguments.get("reaction_memory")),
        )
        return RequestOutcome(
            int(bool(reactions.failed_channels)),
            f"Telegram reactions checked: {reactions.checked}. "
            f"Changes: {reactions.changed}. "
            f"Failed channels: {reactions.failed_channels}."
            + "".join(
                f"\n{channel_label(config, destination)}: {reason}"
                for destination, reason, _ in reactions.failures
            ),
        )
    if command == "send_digest":
        delivery = export_digest(config, data_dir=data_dir)
        return RequestOutcome(
            int(bool(delivery.retried or delivery.rejected or delivery.uncertain)),
            _dispatch_line(delivery),
        )
    if command == "test_send_digest":
        sources = arguments.get("sources") or ()
        limit = arguments.get("limit")
        delivery = export_test_digest(
            config,
            str(arguments["topic"]),
            data_dir=data_dir,
            limit=limit if isinstance(limit, int) else None,
            media_only=bool(arguments.get("media_only")),
            sources=tuple(str(url) for url in sources)
            if isinstance(sources, list)
            else (),
            source_file=_optional_path(arguments.get("source_file")),
            with_code=bool(arguments.get("with_code")),
            reaction_memory=_optional_path(arguments.get("reaction_memory")),
            skip_labeled=bool(arguments.get("skip_labeled")),
        )
        return RequestOutcome(
            int(bool(delivery.rejected or delivery.uncertain)),
            _dispatch_line(delivery),
        )
    if command == "label_export":
        sent = export_questionnaire(
            config, Path(str(arguments["questionnaire"])), data_dir=data_dir
        )
        return RequestOutcome(0, f"Questionnaire items sent: {sent}.")
    if command == "undo_test_digest":
        removed = undo_test_digest(
            data_dir=data_dir,
            confirmed_removed=bool(arguments.get("confirmed_removed")),
        )
        return RequestOutcome(
            0, f"Test export cleared. Telegram messages removed: {removed}."
        )
    raise ConfigError(f"Unknown Telegram command '{command}'.")


def _telegram_command(
    config: Config, command: str, arguments: Mapping[str, object]
) -> int:
    """Run here, or hand the command to the running listener and wait."""
    data_dir = Path(".local")
    if listener_running(data_dir):
        database = data_dir / "gleanerd.sqlite3"
        with closing(open_database(database)) as db:
            request = submit_request(db, command, arguments)
        log(
            "telegram_request",
            f"Handed '{command}' to the running Telegram listener as request "
            f"{request}; waiting.",
        )
        outcome = wait_for_request(
            database, request, alive=lambda: listener_running(data_dir)
        )
    else:
        outcome = run_telegram_command(config, command, arguments)
    print(outcome.output)
    return outcome.exit_code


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
        tag = f" #{item.tag}" if item.tag else ""
        line = f"{item.id} ({item.kind}){tag}: pending {item.pending}, last successful fetch {last_fetch}"
        if item.error:
            line += f", {item.error}"
        if item.retry_at:
            line += f" Next retry {item.retry_at.isoformat(timespec='seconds')}."
        print(line)

    database = Path(".local/gleanerd.sqlite3")
    if database.exists():
        with closing(open_database(database)) as db:
            counts, issues = delivery_status(db)
            labels = Counter(rejection_reactions(db).values())
            agreed = len(trash_agreements(db))
        if labels or agreed:
            print(
                "Trash reactions: "
                + ", ".join(
                    [
                        *(
                            f"{REACTION_MEANINGS.get(symbol, symbol)} {labels[symbol]}"
                            for symbol in sorted(labels)
                        ),
                        *([f"yes (deleted unmarked) {agreed}"] if agreed else []),
                    ]
                )
                + " (no = false rejection)"
            )
        if counts:
            print(
                "Telegram deliveries "
                + ", ".join(f"{key} {count}" for key, count in sorted(counts.items()))
            )
            for issue in issues:
                print(
                    f"{issue.key} → {issue.destination} · {issue.status} · {issue.error}"
                )


def _bot_username() -> str | None:
    token = os.environ.get("GLEANERD_TELEGRAM_BOT_TOKEN")
    if not token:
        return None
    try:
        return BotSender(token).username()
    except (
        ConfigError,
        RetryDelivery,
        RejectDelivery,
        UncertainDelivery,
        TelegramAuthenticationError,
    ) as error:
        log(
            "telegram_channels",
            "Service bot unavailable; read buttons and channel admin setup wait "
            f"for it. {describe(error)}",
            level="WARN",
        )
        return None


async def _serve_telegram_requests(config: Config, data_dir: Path) -> None:
    """Run handed-over Telegram commands and scheduled exports one at a time."""
    database = data_dir / "gleanerd.sqlite3"
    exports = apply_folder_sources(config, data_dir)
    next_schedule = 0.0
    while True:
        handled = database.exists() and await asyncio.to_thread(
            run_pending_request,
            database,
            lambda command, arguments: run_telegram_command(
                exports, command, arguments, data_dir=data_dir
            ),
        )
        now = asyncio.get_running_loop().time()
        if config.export_schedule is not None and now >= next_schedule:
            next_schedule = now + _SCHEDULE_CHECK_SECONDS
            try:
                result = await asyncio.to_thread(
                    export_due_digest, exports, data_dir=data_dir
                )
            except (ConfigError, TelegramAuthenticationError, RetryDelivery) as error:
                log(
                    "telegram_export",
                    "Scheduled export will be retried in "
                    f"{_SCHEDULE_CHECK_SECONDS} s. {describe(error)}",
                    level="WARN",
                )
            else:
                if result != DispatchResult():
                    _print_dispatch(result)
        if not handled:
            await asyncio.sleep(_REQUEST_POLL_SECONDS)


async def listen_telegram(config: Config, *, data_dir: Path = Path(".local")) -> None:
    inputs = telegram_sources(config)
    if not inputs and not config.telegram_folders:
        return
    with listener_lock(data_dir):
        log("telegram_listener", "Telegram listener started.")
        await _listen(config, inputs, data_dir)


_SETUP_RETRIES = 12


async def _ensure_outputs(
    client: TelegramClient, config: Config, data_dir: Path, bot: str | None
) -> list[str]:
    notes = await ensure_topic_channels(client, config, data_dir, bot=bot)
    return notes + await ensure_labeling_channel(client, config, data_dir, bot=bot)


async def _resume_outputs(
    client: TelegramClient,
    config: Config,
    data_dir: Path,
    bot: str | None,
    wait: int,
) -> None:
    """Finish channel setup after the flood wait that stopped it, without a restart.

    Channels finished before the stop are kept in the state file, so each
    attempt continues where the last one ended.
    """
    for _ in range(_SETUP_RETRIES):
        await asyncio.sleep(wait + 1)
        try:
            notes = await _ensure_outputs(client, config, data_dir, bot)
        except FloodWaitError as error:
            wait = error.seconds
            log(
                "telegram_channels",
                f"Telegram asks to wait {wait} s again; setup resumes then.",
                level="WARN",
            )
        except (ConfigError, ValueError, RPCError, OSError) as error:
            log(
                "telegram_channels",
                "Output channel setup stopped; it resumes on a later start. "
                f"{describe(error)}",
                level="WARN",
            )
            return
        else:
            for note in notes:
                log("telegram_channels", note)
            log("telegram_channels", "Output channel setup finished.")
            if any(note.startswith("Created") for note in notes):
                log(
                    "telegram_channels",
                    "New channels receive stories after the next listener start.",
                )
            return
    log(
        "telegram_channels",
        "Output channel setup did not finish; it resumes on a later start.",
        level="WARN",
    )


async def _listen(
    config: Config, inputs: dict[str, Destination], data_dir: Path
) -> None:
    async with open_user_client(data_dir / "telegram.session") as client:
        bot = _bot_username()
        setup_config = config
        setup_wait: int | None = None
        try:
            notes = await _ensure_outputs(client, config, data_dir, bot)
        except FloodWaitError as error:
            setup_wait = error.seconds
            log(
                "telegram_channels",
                f"Output channels are not fully set up: Telegram asks to wait "
                f"{error.seconds} s. Reading goes on and setup resumes then.",
                level="WARN",
            )
        except (ConfigError, ValueError, RPCError, OSError) as error:
            # Reading news goes on; channels are created on a later start.
            log(
                "telegram_channels",
                "Output channels were not set up; reading goes on and they are "
                f"created on a later start. {describe(error)}",
                level="WARN",
            )
        else:
            for note in notes:
                log("telegram_channels", note)
        config = apply_topic_channels(config, data_dir)
        outputs = config.export_channels.union(config.destinations.values())
        try:
            dialogs = await read_dialogs(client)
        except (RPCError, OSError) as error:
            # Each channel is then resolved and read on its own.
            log(
                "telegram_dialogs",
                "The Telegram dialog list was not read; each source channel is "
                f"requested on its own. {describe(error)}",
                level="WARN",
            )
            dialogs = {}
        with closing(open_database(data_dir / "gleanerd.sqlite3")) as db:
            if config.telegram_folders:
                try:
                    groups = await discover_folder_sources(
                        client,
                        config,
                        db,
                        {key: state.channel for key, state in dialogs.items()},
                    )
                except TelegramSourceError as error:
                    save_folder_sources(config, data_dir, {})
                    if not inputs:
                        raise
                    log(
                        "telegram_folders",
                        "Telegram folders were not read; configured sources go "
                        f"on. {describe(error)}",
                        level="WARN",
                    )
                    groups = {}
                else:
                    save_folder_sources(config, data_dir, groups)
                inputs = telegram_sources(apply_folder_sources(config, data_dir))
                for key, group in groups.items():
                    log(
                        "telegram_folders",
                        f"Telegram folder '{key}': {len(group)} configured channels.",
                        source_id=key,
                    )
            claimed_channels: set[int] = set()
            fail_stale_requests(db)
            with share_listener_client(client, asyncio.get_running_loop()):
                await _watch(
                    client,
                    db,
                    config,
                    inputs,
                    outputs,
                    claimed_channels,
                    data_dir,
                    dialogs,
                    (
                        None
                        if setup_wait is None
                        else _resume_outputs(
                            client, setup_config, data_dir, bot, setup_wait
                        )
                    ),
                )


async def _watch(
    client: TelegramClient,
    db: Connection,
    config: Config,
    inputs: dict[str, Destination],
    outputs: AbstractSet[Destination],
    claimed_channels: set[int],
    data_dir: Path,
    dialogs: Mapping[int, DialogState],
    resume_setup: Coroutine[object, object, None] | None = None,
) -> None:
    async with asyncio.TaskGroup() as tasks:
        requests = tasks.create_task(_serve_telegram_requests(config, data_dir))
        setup = tasks.create_task(resume_setup) if resume_setup else None
        if token := os.environ.get("GLEANERD_TELEGRAM_BOT_TOKEN"):
            owner = await client.get_peer_id("me")
            button = tasks.create_task(
                serve_read_button(
                    client,
                    db,
                    BotSender(token),
                    owner,
                    delete=config.delete_on_read,
                    commands=OwnerCommands(client, db, config, data_dir / "logs"),
                    menu=MENU,
                )
            )
        else:
            button = None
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
                    config.telegram_history,
                    dialogs=dialogs,
                )
            )
            for source_id, reference in inputs.items()
        ]
        try:
            disconnected_cleanly = await wait_for_disconnect(client)
        finally:
            for recovery in recoveries:
                recovery.cancel()
            if button is not None:
                button.cancel()
            requests.cancel()
            if setup is not None:
                setup.cancel()
    if not disconnected_cleanly:
        raise TelegramSourceError(
            "The Telegram listener lost its connection. Restart it to recover history."
        )


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        log("cli", message, level="ERROR")
        self.exit(2)


def main(argv: Sequence[str] | None = None) -> int:
    try:
        return _main(argv)
    except KeyboardInterrupt:
        log("cli", "Interrupted.")
        return 130
    except Exception as error:  # noqa: BLE001 - command-line boundary
        log("cli", f"Unexpected failure: {describe_failure(error)}", level="ERROR")
        return 1


def _main(argv: Sequence[str] | None = None) -> int:
    parser = _ArgumentParser(description="Run one gleanerd cycle.")
    parser.add_argument(
        "--config", required=True, type=Path, help="Path to a TOML file."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--listen-telegram",
        action="store_true",
        help="Listen for Telegram posts and edits.",
    )
    parser.add_argument(
        "--telegram-page-size",
        type=int,
        metavar="COUNT",
        help="Read Telegram history COUNT posts at a time (1 to 100).",
    )
    parser.add_argument(
        "--skip-catch-up",
        action="store_true",
        help=(
            "With --listen-telegram: read no channel history at start, only new "
            "posts; the next start without it reads what was missed."
        ),
    )
    parser.add_argument(
        "--telegram-initial-history",
        type=int,
        metavar="COUNT",
        help="Override telegram.initial_history (post count or cap) for this run.",
    )
    mode.add_argument(
        "--status", action="store_true", help="Show source health and pending counts."
    )
    mode.add_argument(
        "--label-export",
        type=Path,
        metavar="FILE",
        help="Publish a labeling questionnaire (JSON) to the labeling channel.",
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
        "--set-source-tag",
        nargs=2,
        metavar=("SOURCE", "TAG"),
        help="Rename the hashtag of a source key listed by --status.",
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
        "--test-digest-limit",
        type=int,
        help="Send at most N test articles (default: every selected article).",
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
        "--test-reaction-memory",
        type=Path,
        metavar="PATH",
        help=(
            "Development aid: a private JSON file of test labels. Test export "
            "restores the owner's reactions on stories with the same source "
            "links; --sync-reactions records new ones."
        ),
    )
    parser.add_argument(
        "--test-skip-labeled",
        action="store_true",
        help=(
            "Development aid: leave out stories whose source links already "
            "have a label in --test-reaction-memory."
        ),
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
    args = parser.parse_args(argv)
    if args.test_send_digest is None and (
        args.test_digest_limit is not None
        or args.test_digest_with_media
        or args.test_digest_source
        or args.test_digest_file is not None
        or args.test_digest_with_code
    ):
        parser.error("Test sample options require --test-send-digest.")
    if args.test_reaction_memory is not None and not (
        args.test_send_digest is not None or args.sync_reactions
    ):
        parser.error(
            "--test-reaction-memory requires --test-send-digest or --sync-reactions."
        )
    if args.test_skip_labeled and (
        args.test_send_digest is None or args.test_reaction_memory is None
    ):
        parser.error(
            "--test-skip-labeled requires --test-send-digest and --test-reaction-memory."
        )
    if args.test_digest_file is not None and (
        args.test_digest_source
        or args.test_digest_limit is not None
        or args.test_digest_with_media
        or args.test_digest_with_code
    ):
        parser.error("--test-digest-file cannot be combined with other sample options.")
    if args.test_digest_source and args.test_digest_limit is not None:
        parser.error("--test-digest-source sets the sample size.")
    history_options = (args.telegram_page_size, args.telegram_initial_history)
    if not args.listen_telegram and (
        history_options != (None, None) or args.skip_catch_up
    ):
        parser.error(
            "--telegram-page-size, --telegram-initial-history and --skip-catch-up "
            "require --listen-telegram."
        )
    try:
        if args.telegram_page_size is not None:
            telegram_history_page_size(args.telegram_page_size, "--telegram-page-size")
        if args.telegram_initial_history is not None:
            telegram_initial_history(
                args.telegram_initial_history, "--telegram-initial-history"
            )
    except ConfigError as error:
        parser.error(str(error))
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

    try:
        config = apply_topic_channels(load_config(args.config), Path(".local"))
        if args.set_source_tag is not None:
            source_id, tag = args.set_source_tag
            database = Path(".local/gleanerd.sqlite3")
            if not database.is_file():
                parser.error(f"No database at {database}; run a cycle first.")
            try:
                with closing(open_database(database)) as db:
                    set_source_tag(db, source_id, normalize_tag(tag))
            except ValueError as error:
                parser.error(str(error))
            print(f"Source '{source_id}' is now tagged #{normalize_tag(tag)}.")
            return 0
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
        memory = (
            str(args.test_reaction_memory.resolve())
            if args.test_reaction_memory
            else None
        )
        if args.sync_reactions:
            return _telegram_command(
                config, "sync_reactions", {"reaction_memory": memory}
            )
        if not args.listen_telegram:
            config = apply_folder_sources(config, Path(".local"))
        if args.preview_digest:
            for part in preview_telegram(config):
                status = f" [{part.status}]" if part.status else ""
                print(f"{part.topic} → {part.destination}{status}")
                print(part.html, end="\n\n")
            return 0
        if args.send_digest:
            return _telegram_command(config, "send_digest", {})
        if args.test_send_digest is not None:
            return _telegram_command(
                config,
                "test_send_digest",
                {
                    "topic": args.test_send_digest,
                    "limit": args.test_digest_limit,
                    "media_only": args.test_digest_with_media,
                    "sources": list(args.test_digest_source or ()),
                    "source_file": str(args.test_digest_file.resolve())
                    if args.test_digest_file
                    else None,
                    "with_code": args.test_digest_with_code,
                    "reaction_memory": memory,
                    "skip_labeled": args.test_skip_labeled,
                },
            )
        if args.label_export is not None:
            return _telegram_command(
                config,
                "label_export",
                {"questionnaire": str(args.label_export.resolve())},
            )
        if args.undo_test_digest:
            return _telegram_command(
                config,
                "undo_test_digest",
                {"confirmed_removed": args.confirm_test_removed},
            )
        if args.status:
            _print_status()
            return 0
        if args.listen_telegram:
            history = config.telegram_history
            if args.telegram_page_size is not None:
                history = replace(history, page_size=args.telegram_page_size)
            if args.telegram_initial_history is not None:
                history = replace(history, initial=args.telegram_initial_history)
            if args.skip_catch_up:
                history = replace(history, catch_up=False)
            config = replace(config, telegram_history=history)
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
            # The running listener exports on schedule through its session.
            scheduled = (
                DispatchResult()
                if listener_running(Path(".local"))
                else export_due_digest(config)
            )
    except (
        ConfigError,
        TelegramSourceError,
        TelegramAuthenticationError,
        RetryDelivery,
        ListenerBusyError,
    ) as error:
        parser.error(str(error))

    log("cycle", f"Received {result.received} items.")
    if result.exact_repeats:
        log(
            "cycle", f"Found {result.exact_repeats} exact repeats in the pending batch."
        )
    if result.processed or result.deferred:
        log(
            "cycle",
            f"Processed {result.processed} publications. Deferred {result.deferred}.",
        )
    reasons = dict(result.feed_reasons)
    for source_id in result.unavailable_feeds:
        settings = config.sources.get(source_id)
        url = settings.get("url") if isinstance(settings, dict) else None
        address = f" ({without_query(url)})" if isinstance(url, str) else ""
        reason = reasons.get(source_id, "reason unknown")
        log(
            "rss_ingestion",
            f"Feed '{source_id}'{address} is unavailable: {reason}. Imported "
            "available cached items.",
            level="WARN",
            source_id=source_id,
            source_title=settings.get("title")
            if isinstance(settings, dict) and isinstance(settings.get("title"), str)
            else None,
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
