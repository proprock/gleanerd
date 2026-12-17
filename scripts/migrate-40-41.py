"""One-off migration of the pilot database from schema 40 to 41.

Schema 41 drops channel_exports.first_message_id: the summary's link now
points at the top of the channel (L122). Stop the listener and any export
first. The script refuses a database whose structure differs from schema 40,
backs it up next to itself, drops the column and checks that the result
matches a freshly created schema 41 database.

Usage: uv run python scripts/migrate-40-41.py .local/gleanerd.sqlite3
"""

import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from gleanerd.storage import SCHEMA_VERSION, open_database

_FROM, _TO = 40, 41
_TABLE, _COLUMN = "channel_exports", "first_message_id"


def _structure(db: sqlite3.Connection) -> dict[str, object]:
    """Columns, keys and indexes per table, independent of stored SQL text.

    Column order and positions are ignored: earlier pilot migrations appended
    columns.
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


def _with_column(structure: dict[str, object]) -> dict[str, object]:
    """Schema 41 with the column schema 40 still has."""
    expected = dict(structure)
    columns, keys, indexes = cast(
        tuple[list, object, object], expected[f"table {_TABLE}"]
    )
    expected[f"table {_TABLE}"] = (
        sorted([*columns, (_COLUMN, "INTEGER", 0, None, 0)]),
        keys,
        indexes,
    )
    return expected


def main(path: Path) -> None:
    if SCHEMA_VERSION != _TO:
        sys.exit(f"This code uses schema {SCHEMA_VERSION}; the script targets {_TO}.")
    with (
        tempfile.TemporaryDirectory() as folder,
        closing(open_database(Path(folder) / "fresh.sqlite3")) as fresh,
    ):
        target = _structure(fresh)

    db = sqlite3.connect(path, autocommit=True, timeout=1)
    with closing(db):
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version != _FROM:
            sys.exit(f"{path} has schema {version}; expected {_FROM}.")
        if _structure(db) != _with_column(target):
            sys.exit(f"{path} does not match schema {_FROM}; nothing changed.")

        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        backup = path.with_name(f"{path.name}.before-{_TO}-{stamp}")
        with closing(sqlite3.connect(backup)) as copy:
            db.backup(copy)
        print(f"Backup: {backup}")

        db.execute("BEGIN IMMEDIATE")
        try:
            db.execute(f"ALTER TABLE {_TABLE} DROP COLUMN {_COLUMN}")
            db.execute(f"PRAGMA user_version = {_TO}")
            if _structure(db) != target:
                raise RuntimeError("Migrated structure differs from a fresh database.")
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        print(f"Schema {_TO}: column {_TABLE}.{_COLUMN} dropped.")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(Path(sys.argv[1]))
