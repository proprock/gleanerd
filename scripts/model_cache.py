"""Development only: replay model answers for identical requests.

A replay that changes a deterministic rule sends mostly the same model
requests as the run before it. The cache stores each successful response body
under a hash of the exact request (endpoint, model, instructions, data and
token limit), so only changed requests reach the model. Transport errors and
timeouts are never cached; a malformed reply is replayed as it came. A cached run measures decisions, not model time: report its
hits and misses next to the elapsed time.
"""

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import Any

from gleanerd.model import ModelClient


@dataclass
class CachingOpener:
    inner: Any
    path: Path
    hits: int = 0
    misses: int = 0
    _db: sqlite3.Connection = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._db = sqlite3.connect(self.path)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS responses (key TEXT PRIMARY KEY, body BLOB NOT NULL)"
        )

    @contextmanager
    def open(self, request, *, timeout):
        key = sha256(request.full_url.encode() + b"\0" + request.data).hexdigest()
        row = self._db.execute(
            "SELECT body FROM responses WHERE key = ?", (key,)
        ).fetchone()
        if row is not None:
            self.hits += 1
            yield BytesIO(row[0])
            return
        self.misses += 1
        with self.inner.open(request, timeout=timeout) as response:
            body = response.read()
        with self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO responses (key, body) VALUES (?, ?)",
                (key, body),
            )
        yield BytesIO(body)

    def stats(self) -> dict[str, int]:
        return {"model_cache_hits": self.hits, "model_cache_misses": self.misses}


def with_cache(client: ModelClient, path: Path) -> CachingOpener:
    """Route a client's model requests through the cache file at path."""
    opener = CachingOpener(client._opener, path)
    client._opener = opener
    return opener
