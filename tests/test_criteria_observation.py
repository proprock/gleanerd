import io
import json
from contextlib import closing
from datetime import UTC, datetime

import pytest

from gleanerd.config import Config
from gleanerd.metrics import observe_cycle
from gleanerd.model import ModelClient, ModelSettings
from gleanerd.processing.pipeline import process_batch
from gleanerd.publications import Publication
from gleanerd.storage import (
    Source,
    eligible_story_updates,
    open_database,
    save_publication,
    save_source,
    story_publications,
)

_NOW = datetime(2026, 12, 11, 12, tzinfo=UTC)


class _MatchingEndpoint:
    def __init__(self):
        self.criteria = []

    def open(self, request, *, timeout):
        messages = json.loads(request.data)["messages"]
        criteria = json.loads(messages[1]["content"])["criteria"]
        self.criteria.append(set(criteria))
        content = json.dumps({"matched": list(criteria), "uncertain": False})
        return io.BytesIO(
            json.dumps({"choices": [{"message": {"content": content}}]}).encode()
        )


@pytest.mark.parametrize("highlight_copy", [True, False])
def test_observation_shares_criteria_for_copies_and_preserves_group(
    tmp_path, highlight_copy
):
    sources = ("first", "second", "third")
    endpoint = _MatchingEndpoint()
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    config = Config(
        sources={source: {"processing": "local"} for source in sources},
        criteria={"release": "A software release.", "promo": "A promotion."},
        source_criteria={
            "first": {"promo": "ignore"},
            "second": {"promo": "ignore"},
            "third": {"release": "highlight"}
            if highlight_copy
            else {"promo": "ignore"},
        },
        criteria_mode="observe",
    )
    links = [f"https://news.example.org/{source}/1" for source in sources]
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        for source, link in zip(sources, links, strict=True):
            save_source(db, Source(source, "rss", f"https://news.example.org/{source}"))
            save_publication(
                db, Publication(source, "1", "The promoted release.", _NOW, link)
            )
        with observe_cycle(emit=False) as stages:
            result = process_batch(db, config, client, now=_NOW, limit=10)

        assert (result.processed, result.deferred) == (3, 0)
        (update,) = eligible_story_updates(db)
        assert [
            item.publication.original_url
            for item, _ in story_publications(db, update.story_id)
        ] == links

    expected_requests = [{"promo"}, {"release"}] if highlight_copy else [{"promo"}]
    assert endpoint.criteria == expected_requests
    assert stages["model_criteria"].counts["requests"] == len(expected_requests)
    assert stages["early_criteria"].details["shared_hits"] == 3 - len(expected_requests)
    counts = stages["early_criteria"].counts
    assert counts["highlighted_groups"] == int(highlight_copy)
    assert counts["proposed_skips"] == int(not highlight_copy)
