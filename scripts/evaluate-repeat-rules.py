"""Check the deterministic repeat rules on every pair of a database, no model.

Development only. For a replayed or pilot database copy, counts the pairs each
rule decides without the model and how many of them the stored stories join:

* literal: the same words, whatever the links, mentions, emoji and case;
* forward: two forwards of one post, or a forward and its original;
* same_channel_split: posts of one Telegram channel with fewer shared opening
  words than the rule requires (never compared with each other).

Use it first for a rule change: it covers the whole database in seconds.
Pairs that disagree with the stored stories are listed for review.
"""

import argparse
import itertools
import json
import sqlite3
from collections import defaultdict
from pathlib import Path

from gleanerd.processing.repeats import (
    SHARED_OPENING_WORDS,
    literal_repeat,
    shared_opening,
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--examples", type=int, default=10)
    args = parser.parse_args()
    db = sqlite3.connect(f"file:{args.database}?mode=ro", uri=True)
    channels = {
        source: identity
        for source, identity in db.execute(
            "SELECT id, native_identity FROM sources WHERE kind = 'telegram'"
        )
    }
    story = dict(db.execute("SELECT publication_id, story_id FROM story_sources"))
    rows = db.execute(
        """SELECT id, source_id, native_id, text, forward_reference FROM publications
        WHERE skip_reason IS NULL AND trim(text) <> ''"""
    ).fetchall()
    link = {
        f"https://t.me/c/{channels[source]}/{native}": pid
        for pid, source, native, _, _ in rows
        if source in channels
    }
    found = defaultdict(list)
    for (a, sa, _, ta, fa), (b, sb, _, tb, fb) in itertools.combinations(rows, 2):
        if literal_repeat(ta, tb):
            found["literal"].append((a, b))
        elif (fa and (fa == fb or link.get(fa) == b)) or (fb and link.get(fb) == a):
            found["forward"].append((a, b))
        elif (
            sa == sb
            and sa in channels
            and not fa
            and not fb
            and shared_opening(ta, tb) < SHARED_OPENING_WORDS
        ):
            found["same_channel_split"].append((a, b))
    report = {}
    for rule, pairs in found.items():
        joined = [pair for pair in pairs if story.get(pair[0]) == story.get(pair[1])]
        expected = rule != "same_channel_split"
        disagree = [pair for pair in pairs if (pair in joined) != expected]
        report[rule] = {
            "pairs": len(pairs),
            "joined_in_stories": len(joined),
            "disagreeing_examples": disagree[: args.examples],
        }
    print(json.dumps(report, indent=1))


if __name__ == "__main__":
    main()
