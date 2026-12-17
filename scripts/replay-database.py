"""Replay every publication of a private database copy through grouping.

Development only. Publications are restored as pending and grouped one by one
in retrieval order with criteria off, as in the L68 replay. --since and
--until replay a continuous time slice: a slice keeps each publication's
history, a random sample would not. The report holds timing, story counts,
model cache use and, with --diagnostics, the opt-in grouping trace.
"""

import argparse
import importlib.util
import json
import sqlite3
import sys
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from time import monotonic

from gleanerd.config import load_config
from gleanerd.model import configured_model
from gleanerd.sources.telegram_folders import apply_folder_sources
from gleanerd.storage import Source, open_database

sys.path.insert(0, str(Path(__file__).parent))
from model_cache import with_cache

_spec = importlib.util.spec_from_file_location(
    "evaluate_l68", Path(__file__).parent / "evaluate-l68.py"
)
assert _spec and _spec.loader
_l68 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_l68)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-db", type=Path, required=True)
    parser.add_argument("--config", type=Path, default=Path(".local/config.toml"))
    parser.add_argument("--save-db", type=Path, required=True)
    parser.add_argument("--since", help="First retrieval time (ISO 8601)")
    parser.add_argument("--until", help="Retrieval time to stop before (ISO 8601)")
    parser.add_argument("--model-cache", type=Path)
    parser.add_argument("--diagnostics", action="store_true")
    args = parser.parse_args()
    if args.save_db.exists():
        parser.error(f"{args.save_db} exists; move it aside first.")
    config = apply_folder_sources(load_config(args.config), args.config.parent)
    config = replace(config, criteria_mode="off")
    model = configured_model(config)
    if model is None or not model.settings.local:
        parser.error("Configure a loopback model for the private replay.")
    cache = with_cache(model, args.model_cache) if args.model_cache else None
    source = sqlite3.connect(f"file:{args.source_db}?mode=ro", uri=True)
    source.row_factory = sqlite3.Row
    sources = {
        row["id"]: Source(
            row["id"],
            row["kind"],
            row["native_identity"],
            bool(row["enabled"]),
            title=row["title"],
        )
        for row in source.execute("SELECT * FROM sources")
    }
    publications = [
        dict(row)
        for row in source.execute(
            """SELECT * FROM publications
            WHERE julianday(retrieved_at) >= julianday(coalesce(?, '0001-01-01'))
              AND julianday(retrieved_at) < julianday(coalesce(?, '9999-12-31'))""",
            (args.since, args.until),
        )
    ]
    if not publications:
        parser.error("No publications in the chosen slice.")
    started = monotonic()
    with closing(open_database(args.save_db)) as db:
        replay = _l68._replay(
            db,
            config,
            model,
            publications,
            sources,
            label="Database replay",
            diagnostics=args.diagnostics,
        )
    report = {
        "source_db": args.source_db.name,
        "since": args.since,
        "until": args.until,
        "elapsed_seconds": round(monotonic() - started, 1),
        **(cache.stats() if cache else {}),
        "replay": replay,
    }
    print(json.dumps(report, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
