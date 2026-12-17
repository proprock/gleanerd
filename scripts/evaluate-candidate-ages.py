"""Count how old the stories were that live processing compared or joined (L121).

Reads the candidate_ages table of a pilot database copy, read-only. Each row is
one story a first revision was submitted to the model with ("submitted") or
joined ("joined"), aged from the story's first publication. Ages are counted
by retrieval time and, where both posts carry one, by publication time.

Usage: uv run python scripts/evaluate-candidate-ages.py .local/gleanerd.sqlite3
"""

import sqlite3
import sys
from contextlib import closing
from pathlib import Path

_HOUR = 3600
_WINDOWS = (("<24h", 24 * _HOUR), ("1-3d", 72 * _HOUR), ("3-7d", 168 * _HOUR))
_HEADER = "role".ljust(10) + " ".join(
    label.ljust(6) for label in [label for label, _ in _WINDOWS] + [">7d"]
)


def _window(seconds: int) -> int:
    for index, (_, limit) in enumerate(_WINDOWS):
        if seconds < limit:
            return index
    return len(_WINDOWS)


def _table(db: sqlite3.Connection, column: str) -> list[str]:
    counts: dict[str, list[int]] = {
        role: [0] * (len(_WINDOWS) + 1) for role in ("joined", "submitted")
    }
    for role, seconds in db.execute(
        f"SELECT role, {column} FROM candidate_ages WHERE {column} IS NOT NULL"
    ):
        counts[role][_window(seconds)] += 1
    return [_HEADER.rstrip()] + [
        role.ljust(10) + " ".join(str(count).ljust(6) for count in row).rstrip()
        for role, row in counts.items()
    ]


def main(path: Path) -> None:
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
        for title, column in (
            ("By retrieval time", "retrieved_age_seconds"),
            ("By publication time", "published_age_seconds"),
        ):
            print(title)
            print("\n".join(_table(db, column)))
            print()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(Path(sys.argv[1]))
