import argparse
import asyncio
import sys
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from gleanerd.config import (
    Config,
    ConfigError,
    load_config,
    rss_sources,
    telegram_sources,
)
from gleanerd.sources.rss import cached_publications, open_feed_cache, refresh_feed
from gleanerd.sources.telegram import (
    TelegramSourceError,
    open_user_client,
    reconcile_history,
    register_updates,
    resolve_channels,
)
from gleanerd.storage import Source, open_database, save_publication, save_source


@dataclass(frozen=True)
class CycleResult:
    received: int
    unavailable_feeds: tuple[str, ...] = ()


def run_cycle(config: Config, *, data_dir: Path = Path(".local")) -> CycleResult:
    """Refresh configured feeds and import their cached publications."""
    feeds = rss_sources(config)
    if not feeds:
        return CycleResult(received=0)

    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    received = 0
    unavailable_feeds = []
    with (
        closing(open_database(data_dir / "gleanerd.sqlite3")) as db,
        closing(open_feed_cache(data_dir / "feeds.sqlite3")) as cache,
    ):
        for source_id, url in feeds.items():
            save_source(db, Source(source_id, "rss", url))
            if not refresh_feed(cache, url):
                unavailable_feeds.append(source_id)
            for publication in cached_publications(cache, source_id=source_id, url=url):
                received += save_publication(db, publication)

    return CycleResult(received, tuple(unavailable_feeds))


async def listen_telegram(config: Config, *, data_dir: Path = Path(".local")) -> None:
    inputs = telegram_sources(config)
    if not inputs:
        return
    outputs = config.export_channels.union(config.destinations.values())
    async with open_user_client(data_dir / "telegram.session") as client:
        channels = await resolve_channels(client, inputs, outputs)
        if not channels:
            return
        with closing(open_database(data_dir / "gleanerd.sqlite3")) as db:
            for source_id, channel in channels.items():
                save_source(db, Source(source_id, "telegram", str(channel.id)))
            register_updates(client, channels, lambda item: save_publication(db, item))
            for source_id, channel in channels.items():
                await reconcile_history(client, db, source_id, channel)
            await client.run_until_disconnected()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one gleanerd cycle.")
    parser.add_argument(
        "--config", required=True, type=Path, help="Path to a TOML file."
    )
    parser.add_argument(
        "--listen-telegram",
        action="store_true",
        help="Listen for Telegram posts and edits.",
    )
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
        if args.listen_telegram:
            asyncio.run(listen_telegram(config))
            return 0
        result = run_cycle(config)
    except (ConfigError, TelegramSourceError) as error:
        parser.error(str(error))

    print(f"Received {result.received} items.")
    for source_id in result.unavailable_feeds:
        print(
            f"Feed '{source_id}' could not be refreshed. Imported available cached items.",
            file=sys.stderr,
        )
    return int(bool(result.unavailable_feeds))
