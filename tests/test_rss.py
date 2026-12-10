import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from requests import ConnectionError
from requests.adapters import HTTPAdapter

from gleanerd.app import run_cycle
from gleanerd.config import Config
from gleanerd.storage import open_database, pending_publications

_RSS_URL = "https://rss.example.org/feed.xml"
_ATOM_URL = "https://atom.example.org/feed.xml"
_FIXTURES = Path(__file__).parent / "fixtures"


def test_recovery_imports_cached_rss_and_atom_after_process_exit(
    tmp_path, monkeypatch, caplog
):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import io
import os
import sys
from pathlib import Path
from unittest.mock import patch

from requests import Response
from requests.adapters import HTTPAdapter

from gleanerd.sources.rss import open_feed_cache, refresh_feed

cache, fixtures, rss_url, atom_url = sys.argv[1:]
sources = {
    rss_url: ("example.rss", "application/rss+xml"),
    atom_url: ("example.atom", "application/atom+xml"),
}

def send(adapter, request, **kwargs):
    filename, content_type = sources[request.url]
    response = Response()
    response.status_code = 200
    response.url = request.url
    response.headers["Content-Type"] = content_type
    response.raw = io.BytesIO((Path(fixtures) / filename).read_bytes())
    return response

with patch.object(HTTPAdapter, "send", send):
    feeds = open_feed_cache(Path(cache))
    for url in sources:
        refresh_feed(feeds, url)
    os._exit(47)
""",
            str(data_dir / "feeds.sqlite3"),
            str(_FIXTURES),
            _RSS_URL,
            _ATOM_URL,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert child.returncode == 47, child.stderr
    assert not (data_dir / "gleanerd.sqlite3").exists()

    def offline(adapter, request, **kwargs):
        raise ConnectionError("Publisher is offline")

    monkeypatch.setattr(HTTPAdapter, "send", offline)
    config = Config(
        sources={
            "rss": {"kind": "rss", "url": _RSS_URL},
            "atom": {"kind": "rss", "url": _ATOM_URL},
        }
    )
    result = run_cycle(config, data_dir=data_dir)
    assert result.received == 2
    assert result.unavailable_feeds == ("rss", "atom")
    assert _RSS_URL not in caplog.text
    assert _ATOM_URL not in caplog.text

    with closing(open_database(data_dir / "gleanerd.sqlite3")) as db:
        items = {
            item.publication.native_id: item.publication
            for item in pending_publications(db, limit=10)
        }

    assert set(items) == {"rss-42", "urn:example:atom:42"}
    rss = items["rss-42"]
    atom = items["urn:example:atom:42"]
    assert rss.original_url == "https://rss.example.org/posts/42?from=feed"
    assert atom.original_url == "https://atom.example.org/posts/42"
    assert "A new telescope opened." in rss.text
    assert "<p>" not in rss.text
    assert "Опубликован новый обзор." in atom.text
    for publication in (rss, atom):
        assert publication.published_at == datetime(2020, 3, 14, 10, tzinfo=UTC)
        assert publication.retrieved_at > datetime(2020, 3, 15, 10, tzinfo=UTC)

    assert run_cycle(config, data_dir=data_dir).received == 0
