"""Review the owner's Telegram reactions by topic, source and selection rule.

Development only. Reads a pilot database copy (read-only) and counts each
story or rejected publication once, by the owner's latest reaction on any of
its posts. Test posts are counted separately. Posts in the trash channel are
sliced by why they were rejected.

With --labels FILE (a JSON object: original post URL -> expected topic key, or
"reject"), it also lists where a reaction disagrees with the explicit label:
👍 on a story whose topic is not the label, or 👎 on one whose topic is.

The reactions mean: 👍 right, 👎 wrong, 🤔 not sure, ✍ to discuss, 🥱 routine (right topic, not worth reading).

The routine report counts, for stories marked 🥱, how often the `routine_front`
criterion matched one of their publications, and how many rejected posts
marked 👎 were rejected by it. Stories without a recorded decision were not
evaluated.
"""

import argparse
import json
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

from gleanerd.decisions import IGNORE_REASON

REACTIONS = ("👍", "👎", "🤔", "✍", "🥱")
ROUTINE = "🥱"
ROUTINE_CRITERION = "routine_front"

# Selection reasons the product stores, by the rule that produced them.
_RULES = (
    ("Fixed route.", "fixed"),
    ("No required marker", "required_marker"),
    ("Matched a keyword of", "keyword"),
    ("Closest topic", "embedding"),
    ("Kept uncertain folder item.", "uncertain"),
    ("No topic fits.", "no_topic_fits"),
    ("Matched a source highlight criterion.", "highlight"),
    ("No enabled topic.", "no_topic"),
    ("No keyword matched", "no_model"),
)


@dataclass(frozen=True)
class Item:
    """A story or a rejected publication with the owner's latest reaction."""

    key: str
    topic: str
    source: str
    rule: str
    url: str
    reaction: str | None
    test: bool


def rule_of(reason: str) -> str:
    for prefix, rule in _RULES:
        if reason.startswith(prefix):
            return rule
    return "chat_model"


def collect(db: sqlite3.Connection) -> list[Item]:
    """One item per story or rejected publication, test and real apart."""
    db.row_factory = sqlite3.Row
    rows = db.execute(
        """
        SELECT t.story_id, t.publication_id, t.is_test,
               coalesce(o.id, -1) AS seen, o.reaction
        FROM telegram_reaction_targets t
        LEFT JOIN telegram_reaction_observations o ON o.id = (
            SELECT max(id) FROM telegram_reaction_observations
            WHERE destination = t.destination AND message_id = t.message_id
        )
        """
    ).fetchall()
    latest: dict[tuple[str, bool], sqlite3.Row] = {}
    for row in rows:
        key = (
            f"story:{row['story_id']}"
            if row["story_id"] is not None
            else f"publication:{row['publication_id']}"
        )
        slot = (key, bool(row["is_test"]))
        if slot not in latest or row["seen"] > latest[slot]["seen"]:
            latest[slot] = row
    items = []
    for (key, test), row in sorted(latest.items()):
        details = (
            _story(db, row["story_id"])
            if row["story_id"] is not None
            else _rejected(db, row["publication_id"])
        )
        items.append(Item(key, *details, row["reaction"], test))
    return items


def _story(db: sqlite3.Connection, story_id: str) -> tuple[str, str, str, str]:
    row = db.execute(
        """
        SELECT s.topic, coalesce(src.title, p.source_id) AS source,
               coalesce(v.reason, '') AS reason, p.original_url
        FROM stories s
        JOIN story_updates u ON u.story_id = s.id AND u.number = 1
        JOIN publications p ON p.id = u.publication_id
        LEFT JOIN sources src ON src.id = p.source_id
        LEFT JOIN story_selections v ON v.story_id = s.id
        WHERE s.id = ?
        """,
        (story_id,),
    ).fetchone()
    return (
        row["topic"] or "(none)",
        row["source"],
        rule_of(row["reason"]),
        row["original_url"],
    )


def _rejected(db: sqlite3.Connection, publication_id: int) -> tuple[str, str, str, str]:
    row = db.execute(
        """
        SELECT coalesce(src.title, d.source_id) AS source, d.reason, d.matched,
               d.original_url
        FROM current_decisions d
        LEFT JOIN sources src ON src.id = d.source_id
        WHERE d.publication_id = ?
        """,
        (publication_id,),
    ).fetchone()
    if row["reason"] == IGNORE_REASON:
        rule = "ignore " + ",".join(json.loads(row["matched"]))
    else:
        rule = rule_of(row["reason"])
    return "(trash)", row["source"], rule, row["original_url"]


def slices(items: list[Item], field: str) -> dict[str, Counter[str]]:
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    for item in items:
        if not item.test and item.reaction is not None:
            counts[getattr(item, field)][item.reaction] += 1
    return dict(counts)


def disagreements(items: list[Item], labels: dict[str, str]) -> list[tuple[Item, str]]:
    """Reactions that contradict an explicit label of the same post."""
    found = []
    for item in items:
        expected = labels.get(item.url)
        if item.test or expected is None or item.reaction not in ("👍", "👎"):
            continue
        got = "reject" if item.topic == "(trash)" else item.topic
        if (item.reaction == "👍") != (got == expected):
            found.append((item, expected))
    return found


def routine_report(db: sqlite3.Connection, items: list[Item]) -> dict[str, int]:
    """How the routine criterion agrees with the owner's 🥱 and 👎 marks."""
    report = {"marked": 0, "evaluated": 0, "matched": 0, "false_rejections": 0}
    for item in items:
        if item.test or item.reaction not in (ROUTINE, "👎"):
            continue
        if item.key.startswith("story:"):
            rows = db.execute(
                """SELECT c.matched FROM story_sources s
                JOIN publication_criteria c ON c.publication_id = s.publication_id
                WHERE s.story_id = ?""",
                (item.key.removeprefix("story:"),),
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT matched FROM publication_criteria WHERE publication_id = ?",
                (item.key.removeprefix("publication:"),),
            ).fetchall()
        hit = any(ROUTINE_CRITERION in json.loads(row[0]) for row in rows)
        if item.reaction == ROUTINE:
            report["marked"] += 1
            report["evaluated"] += bool(rows)
            report["matched"] += hit
        else:
            report["false_rejections"] += hit and item.topic == "(trash)"
    return report


def _table(title: str, counts: dict[str, Counter[str]]) -> None:
    print(f"\n{title}")
    print(f"  {'':40} {'n':>4} " + " ".join(f"{r:>3}" for r in REACTIONS) + "  other")
    for name, counter in sorted(counts.items(), key=lambda kv: -sum(kv[1].values())):
        other = sum(n for r, n in counter.items() if r not in REACTIONS)
        cells = " ".join(f"{counter[r]:>3}" for r in REACTIONS)
        print(f"  {name[:40]:40} {sum(counter.values()):>4} {cells}  {other:>5}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path, help="pilot database copy")
    parser.add_argument("--labels", type=Path, help="JSON: original URL -> topic")
    args = parser.parse_args()
    with sqlite3.connect(f"file:{args.database}?mode=ro", uri=True) as db:
        items = collect(db)
    real = [item for item in items if not item.test]
    reacted = [item for item in real if item.reaction is not None]
    tests = Counter(item.reaction for item in items if item.test and item.reaction)
    print(f"Items with posts: {len(real)}, with a reaction: {len(reacted)}")
    print(f"Test posts (separate): {sum(tests.values())} reacted {dict(tests)}")
    _table("By topic", slices(items, "topic"))
    _table("By selection rule", slices(items, "rule"))
    _table("By source", slices(items, "source"))
    routine = routine_report(db, items)
    print(
        f"\nRoutine report: {routine['marked']} marked {ROUTINE}, "
        f"{routine['evaluated']} evaluated, {routine['matched']} matched "
        f"{ROUTINE_CRITERION}; {routine['false_rejections']} rejected posts marked 👎 "
        f"were rejected by it"
    )
    if args.labels:
        labels = json.loads(args.labels.read_text())
        found = disagreements(items, labels)
        print(f"\nReactions against explicit labels: {len(found)}")
        for item, expected in found:
            print(f"  {item.reaction} {item.topic} (label {expected}) {item.url}")


if __name__ == "__main__":
    main()
