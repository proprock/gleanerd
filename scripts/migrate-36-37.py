"""One-off migration of the pilot database from schema 36 to 37 (L116).

Schema 37 drops publication_criteria.suppressed, its decision-log trigger and
the old current_decisions view: ignore criteria now reject a story at
selection. Publications the old early suppression closed keep their outcome as
skipped with skip_reason 'criteria_ignore'. Stop the listener and any export
first. The script refuses a database whose structure differs from schema 36,
backs it up next to itself, migrates it and checks that the result matches a
freshly created schema 37 database.

Usage: uv run python scripts/migrate-36-37.py .local/gleanerd.sqlite3
"""

import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from gleanerd.decisions import schema as decisions_schema
from gleanerd.storage import SCHEMA_VERSION, open_database

_FROM, _TO = 36, 37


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


def _comparable(structure: dict[str, object]) -> dict[str, object]:
    """The parts schema 37 keeps unchanged from schema 36."""
    kept = {
        key: value
        for key, value in structure.items()
        if key not in {"view current_decisions", "trigger record_ignore"}
    }
    columns, keys, indexes = kept["table publication_criteria"]
    kept["table publication_criteria"] = (
        [column for column in columns if column[0] != "suppressed"],
        keys,
        indexes,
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

    db = sqlite3.connect(path, autocommit=True, timeout=1)
    with closing(db):
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version != _FROM:
            sys.exit(f"{path} has schema {version}; expected {_FROM}.")
        current = _structure(db)
        if "trigger record_ignore" not in current or _comparable(
            current
        ) != _comparable(target):
            sys.exit(f"{path} does not match schema {_FROM}; nothing changed.")

        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        backup = path.with_name(f"{path.name}.before-{_TO}-{stamp}")
        with closing(sqlite3.connect(backup)) as copy:
            db.backup(copy)
        print(f"Backup: {backup}")

        db.execute("BEGIN IMMEDIATE")
        try:
            closed = db.execute(
                """
                UPDATE publications SET skip_reason = 'criteria_ignore'
                WHERE skip_reason IS NULL AND EXISTS (
                    SELECT 1 FROM publication_criteria c
                    WHERE c.publication_id = publications.id
                      AND c.revision = publications.revision AND c.suppressed = 1
                )
                """
            ).rowcount
            # The decision triggers read the view, which reads the column.
            triggers = [
                name
                for (name,) in db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'trigger'"
                    " AND name LIKE 'record\\_%' ESCAPE '\\'"
                )
            ]
            for name in triggers:
                db.execute(f"DROP TRIGGER {name}")
            db.execute("DROP VIEW current_decisions")
            db.execute("ALTER TABLE publication_criteria DROP COLUMN suppressed")
            # Recreates the view and the remaining triggers.
            db.executescript(decisions_schema())
            db.execute(f"PRAGMA user_version = {_TO}")
            if _structure(db) != target:
                raise RuntimeError("Migrated structure differs from a fresh database.")
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        print(f"Schema {_TO}: {closed} suppressed publications marked criteria_ignore.")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(Path(sys.argv[1]))
