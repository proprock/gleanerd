"""One-off migration of the pilot database from schema 35 to 36 (L111).

Schema 36 adds forward_title, the origin channel's title of a forward, to
publications and telegram_album_members. Stop the listener and any export
first. The script refuses a database whose structure differs from schema 35,
backs it up next to itself, adds the columns and checks that the result
matches a freshly created schema 36 database. Earlier forwards keep no title.

Usage: uv run python scripts/migrate-35-36.py .local/gleanerd.sqlite3
"""

import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from gleanerd.storage import SCHEMA_VERSION, open_database

_FROM, _TO = 35, 36
_ADDED = {"publications": "forward_title", "telegram_album_members": "forward_title"}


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


def _without_added(structure: dict[str, object]) -> dict[str, object]:
    expected = dict(structure)
    for table, added in _ADDED.items():
        columns, keys, indexes = structure[f"table {table}"]
        expected[f"table {table}"] = (
            [column for column in columns if column[0] != added],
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
        if _structure(db) != _without_added(target):
            sys.exit(f"{path} does not match schema {_FROM}; nothing changed.")

        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        backup = path.with_name(f"{path.name}.before-{_TO}-{stamp}")
        with closing(sqlite3.connect(backup)) as copy:
            db.backup(copy)
        print(f"Backup: {backup}")

        db.execute("BEGIN IMMEDIATE")
        try:
            for table, added in _ADDED.items():
                db.execute(f"ALTER TABLE {table} ADD COLUMN {added} TEXT")
            db.execute(f"PRAGMA user_version = {_TO}")
            if _structure(db) != target:
                raise RuntimeError("Migrated structure differs from a fresh database.")
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        print(f"Schema {_TO}: added forward_title.")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(Path(sys.argv[1]))
