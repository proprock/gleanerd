"""Lines a source repeats across its recent posts, such as subscription footers.

They describe the channel, not the news, so topic choice and source criteria
read a post without them.
"""

import re
from collections import Counter
from sqlite3 import Connection

# A line a source repeats in this many of its recent posts is its signature.
_SIGNATURE_REPEATS = 3
_SIGNATURE_WINDOW = 200
_LINK = re.compile(r"https?://\S+|t\.me/\S+|www\.\S+|(?<!\w)[@#][\w.]+")


def _signature_key(line: str) -> str:
    return " ".join(_LINK.sub(" ", line).casefold().split())


class Signatures:
    """Lines each source repeats across its recent posts, such as footers."""

    def __init__(self, db: Connection) -> None:
        self.db = db
        self.lines: dict[str, Counter[str]] = {}

    def strip(self, source_id: str, text: str) -> str:
        common = self.lines.get(source_id)
        if common is None:
            common = Counter()
            for (body,) in self.db.execute(
                """SELECT text FROM publications WHERE source_id = ?
                ORDER BY id DESC LIMIT ?""",
                (source_id, _SIGNATURE_WINDOW),
            ):
                common.update(
                    {key for line in body.splitlines() if (key := _signature_key(line))}
                )
            self.lines[source_id] = common
        kept = [
            line
            for line in text.splitlines()
            if common[_signature_key(line)] < _SIGNATURE_REPEATS
            or not _signature_key(line)
        ]
        stripped = "\n".join(kept).strip()
        return stripped or text
