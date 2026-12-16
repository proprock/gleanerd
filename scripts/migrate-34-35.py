"""One-off migration of the pilot database from schema 34 to 35 (L86).

Schema 35 adds sources.tag, the hashtag naming a source in exported posts.
Stop the listener and any export first. The script refuses a database whose
structure differs from schema 34, backs it up next to itself, adds the
column, fills each source's default tag and checks that the result matches
a freshly created schema 35 database.

Usage: uv run python scripts/migrate-34-35.py .local/gleanerd.sqlite3
"""

import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from gleanerd.storage import SCHEMA_VERSION, default_source_tag, open_database

_FROM, _TO = 34, 35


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


def _without_tag(structure: dict[str, object]) -> dict[str, object]:
    columns, keys, indexes = structure["table sources"]
    expected = dict(structure)
    expected["table sources"] = (
        [column for column in columns if column[0] != "tag"],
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
        if _structure(db) != _without_tag(target):
            sys.exit(f"{path} does not match schema {_FROM}; nothing changed.")

        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        backup = path.with_name(f"{path.name}.before-{_TO}-{stamp}")
        with closing(sqlite3.connect(backup)) as copy:
            db.backup(copy)
        print(f"Backup: {backup}")

        db.execute("BEGIN IMMEDIATE")
        try:
            db.execute("ALTER TABLE sources ADD COLUMN tag TEXT")
            for source_id, title in db.execute(
                "SELECT id, title FROM sources"
            ).fetchall():
                db.execute(
                    "UPDATE sources SET tag = ? WHERE id = ?",
                    (default_source_tag(source_id, title), source_id),
                )
            db.execute(f"PRAGMA user_version = {_TO}")
            if _structure(db) != target:
                raise RuntimeError("Migrated structure differs from a fresh database.")
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        for source_id, tag in db.execute("SELECT id, tag FROM sources ORDER BY id"):
            print(f"{source_id}: #{tag}" if tag else f"{source_id}: no tag")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(Path(sys.argv[1]))
