"""Live processing records how old the compared and joined stories were (L121)."""

import io
import json
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from gleanerd.config import Config
from gleanerd.model import ModelClient, ModelSettings
from gleanerd.processing.pipeline import process_batch
from gleanerd.publications import Publication
from gleanerd.storage import Source, open_database, save_publication, save_source

_NOW = datetime(2026, 12, 11, 12, tzinfo=UTC)
_CONFIG = Config(sources={"alpha": {"processing": "local"}})
_FIRST = (
    "AR-117 telescope opens at North Ridge observatory.\n"
    "The two metre mirror saw first light on Tuesday night."
)
_RETELLING = (
    "North Ridge observatory: the AR-117 telescope is open.\n"
    "Its two metre mirror saw first light, the team says."
)


class _Endpoint:
    """Propose a repeat of the first candidate."""

    def open(self, request, *, timeout):
        data = json.loads(json.loads(request.data)["messages"][1]["content"])
        if "first" in data:
            result = {"same_event": True}
        else:
            incoming, candidate = data["incoming"], data["candidates"][0]
            result = {
                "decision": "repeat",
                "story_id": candidate["story_id"],
                "publication_ids": [
                    incoming["publication_id"],
                    candidate["publication_id"],
                ],
            }
        return io.BytesIO(
            json.dumps(
                {"choices": [{"message": {"content": json.dumps(result)}}]}
            ).encode()
        )


@pytest.fixture
def setup(tmp_path):
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=_Endpoint()
    )
    path = tmp_path / "test.sqlite3"
    with closing(open_database(path)) as db:
        save_source(db, Source("alpha", "rss", "https://news.example.org/feed.xml"))
        yield db, client, path


def _post(db, client, number, text, *, hours, published_hours=None):
    now = _NOW + timedelta(hours=hours)
    published = (
        None if published_hours is None else _NOW + timedelta(hours=published_hours)
    )
    save_publication(
        db,
        Publication(
            "alpha",
            str(number),
            text,
            now,
            f"https://news.example.org/{number}",
            published_at=published,
        ),
    )
    assert process_batch(db, _CONFIG, client, now=now, limit=10).processed == 1


def _ages(db):
    return [
        tuple(row)
        for row in db.execute(
            """SELECT p.native_id, a.role, a.retrieved_age_seconds,
                      a.published_age_seconds
            FROM candidate_ages a JOIN publications p ON p.id = a.publication_id
            ORDER BY p.id, a.role"""
        )
    ]


def test_model_join_records_submitted_and_joined_story_ages(setup):
    db, client, _ = setup
    _post(db, client, 1, _FIRST, hours=0, published_hours=-1)
    _post(db, client, 2, _RETELLING, hours=30, published_hours=29)

    assert _ages(db) == [
        ("2", "joined", 30 * 3600, 30 * 3600),
        ("2", "submitted", 30 * 3600, 30 * 3600),
    ]


def test_exact_repeat_records_the_joined_story_age(setup):
    db, client, _ = setup
    _post(db, client, 1, _FIRST, hours=0)
    _post(db, client, 2, _FIRST, hours=50)

    assert _ages(db) == [("2", "joined", 50 * 3600, None)]


def test_report_counts_ages_by_role_and_window(setup):
    db, client, path = setup
    _post(db, client, 1, _FIRST, hours=0)
    _post(db, client, 2, _RETELLING, hours=30)

    report = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).parents[1] / "scripts/evaluate-candidate-ages.py"),
            str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout

    retrieval = report.split("\n\n")[0].splitlines()
    assert retrieval[2:] == [
        "joined    0      1      0      0",
        "submitted 0      1      0      0",
    ]
