"""Comparison requests do not repeat an unedited prefix of the current text."""

import io
import json

import pytest

from gleanerd.model import ModelClient, ModelSettings

_SETTINGS = ModelSettings("http://127.0.0.1:8080/v1", "fixture")


class _Endpoint:
    def __init__(self):
        self.requests = []

    def open(self, request, *, timeout):
        body = json.loads(request.data)
        self.requests.append(body)
        data = json.loads(body["messages"][1]["content"])
        reply = {
            "decision": "unrelated",
            "story_id": None,
            "publication_ids": [data["incoming"]["publication_id"]],
        }
        response = {"choices": [{"message": {"content": json.dumps(reply)}}]}
        return io.BytesIO(json.dumps(response).encode())


@pytest.mark.parametrize(
    ("revision", "compact"),
    [(1, True), (2, False)],
)
def test_comparison_keeps_full_support_without_repeating_unedited_prefix(
    tmp_path, revision, compact
):
    from contextlib import closing
    from dataclasses import replace
    from datetime import UTC, datetime

    from gleanerd.config import Config
    from gleanerd.processing.candidates import MatchEvidence, StoryCandidate
    from gleanerd.processing.comparison import compare_publication
    from gleanerd.publications import Publication
    from gleanerd.storage import (
        Source,
        Story,
        mark_story_update_shown,
        open_database,
        pending_publications,
        save_processing_result,
        save_publication,
        save_source,
    )

    now = datetime(2026, 12, 12, tzinfo=UTC)
    text = "A" * 1200 + " The product is no longer available."
    endpoint = _Endpoint()
    client = ModelClient(_SETTINGS, opener=endpoint)
    with closing(open_database(tmp_path / "db")) as db:
        save_source(db, Source("news", "rss", "https://example.org"))
        save_publication(db, Publication("news", "1", text, now))
        (original,) = pending_publications(db, limit=1)
        story = Story("story", text[:1200], "", 0, 1)
        assert save_processing_result(
            db, original, story, contribution="original", record_update=True
        )
        mark_story_update_shown(db, story.id, 1, shown_at=now)
        save_publication(db, Publication("news", "2", "Updated report.", now))
        (incoming,) = pending_publications(db, limit=1)
        candidate = StoryCandidate(
            story, replace(original, revision=revision), MatchEvidence()
        )
        compare_publication(
            db,
            Config(sources={"news": {}}),
            client,
            incoming,
            now=now,
            candidates=[candidate],
        )
    data = json.loads(endpoint.requests[0]["messages"][1]["content"])
    (row,) = data["candidates"]
    assert row["shown"] == []
    assert row["current"]["text"] == (text if compact else text[:1200])
    if compact:
        assert "text" not in row
    else:
        assert row["text"] == text
