"""One-off migration of the pilot database from schema 37 to 40.

Schema 38 adds the publications_retrieved index on publications.retrieved_at,
which the recent-story lookup filters on (L120). Schema 39 adds the empty
candidate_ages table, filled by live processing from then on (L121). Schema
40 adds the empty label_batches, label_questions and labels tables of the labeling
questionnaire (L117). Stop the listener and any export first. The script
refuses a database whose structure differs from schema 37, backs it up next
to itself, adds them and checks that the result matches a freshly created
schema 40 database.

Usage: uv run python scripts/migrate-37-40.py .local/gleanerd.sqlite3
"""

import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from gleanerd.storage import SCHEMA_VERSION, open_database

_FROM, _TO = 37, 40
_INDEX = "publications_retrieved"
# In creation order: each label table references the one before it.
_TABLES = ("candidate_ages", "label_batches", "label_questions", "labels")


def _structure(db: sqlite3.Connection) -> dict[str, object]:
    """Columns, keys and indexes per table, independent of stored SQL text.

    Column order is ignored: earlier pilot migrations appended columns.
    """
    result: dict[str, object] = {}
    for kind, name, sql in db.execute(
        "SELECT type, name, sql FROM sqlite_master "
        "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
    ):
        if kind != "table":
            result[f"{kind} {name}"] = sql
            continue
        indexes = [
            (
                tuple(index[1:]),
                sorted(
                    (row[0], row[2])
                    for row in db.execute(f"PRAGMA index_info('{index[1]}')")
                ),
            )
            for index in db.execute(f"PRAGMA index_list('{name}')")
        ]
        result[f"table {name}"] = (
            sorted(
                tuple(row[1:]) for row in db.execute(f"PRAGMA table_info('{name}')")
            ),
            sorted(
                tuple(row) for row in db.execute(f"PRAGMA foreign_key_list('{name}')")
            ),
            sorted(indexes),
        )
    return result


def _without_additions(structure: dict[str, object]) -> dict[str, object]:
    """The parts schema 39 keeps unchanged from schema 37."""
    added = {f"index {_INDEX}", *(f"table {table}" for table in _TABLES)}
    kept = {key: value for key, value in structure.items() if key not in added}
    columns, keys, indexes = cast(
        tuple[object, object, list], kept["table publications"]
    )
    kept["table publications"] = (
        columns,
        keys,
        [index for index in indexes if index[0][0] != _INDEX],
    )
    return kept


def main(path: Path) -> None:
    if SCHEMA_VERSION != _TO:
        sys.exit(f"This code uses schema {SCHEMA_VERSION}; the script targets {_TO}.")
    with (
        tempfile.TemporaryDirectory() as folder,
        closing(open_database(Path(folder) / "fresh.sqlite3")) as fresh,
    ):
        target = _structure(fresh)
        create_tables = [
            fresh.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table,),
            ).fetchone()[0]
            for table in _TABLES
        ]

    db = sqlite3.connect(path, autocommit=True, timeout=1)
    with closing(db):
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version != _FROM:
            sys.exit(f"{path} has schema {version}; expected {_FROM}.")
        if _structure(db) != _without_additions(target):
            sys.exit(f"{path} does not match schema {_FROM}; nothing changed.")

        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        backup = path.with_name(f"{path.name}.before-{_TO}-{stamp}")
        with closing(sqlite3.connect(backup)) as copy:
            db.backup(copy)
        print(f"Backup: {backup}")

        db.execute("BEGIN IMMEDIATE")
        try:
            db.execute(str(target[f"index {_INDEX}"]))
            for create_table in create_tables:
                db.execute(create_table)
            db.execute(f"PRAGMA user_version = {_TO}")
            if _structure(db) != target:
                raise RuntimeError("Migrated structure differs from a fresh database.")
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        print(f"Schema {_TO}: index {_INDEX} and tables {', '.join(_TABLES)} added.")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(Path(sys.argv[1]))
