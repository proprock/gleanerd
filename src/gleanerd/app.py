import argparse
import sys
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from gleanerd.config import Config, ConfigError, load_config, rss_sources
from gleanerd.sources.rss import cached_publications, open_feed_cache, refresh_feed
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


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one gleanerd cycle.")
    parser.add_argument(
        "--config", required=True, type=Path, help="Path to a TOML file."
    )
    args = parser.parse_args(argv)

    try:
        result = run_cycle(load_config(args.config))
    except ConfigError as error:
        parser.error(str(error))

    print(f"Received {result.received} items.")
    for source_id in result.unavailable_feeds:
        print(
            f"Feed '{source_id}' could not be refreshed. Imported available cached items.",
            file=sys.stderr,
        )
    return int(bool(result.unavailable_feeds))
