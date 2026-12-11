import io
import json
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime

from gleanerd import app
from gleanerd.config import Config
from gleanerd.digest import build_digest_entries
from gleanerd.model import ModelClient, ModelSettings
from gleanerd.preferences import select_stories
from gleanerd.processing.pipeline import process_batch
from gleanerd.publications import Publication
from gleanerd.storage import (
    Source,
    eligible_story_updates,
    get_publication,
    mark_story_update_shown,
    open_database,
    pending_publications,
    save_publication,
    save_source,
    story_for_publication,
)

_NOW = datetime(2026, 12, 11, 12, tzinfo=UTC)
_DESTINATION = -1000000001234
_CONFIG = Config(
    sources={
        source: {"processing": "local"} for source in ("news", "filtered", "featured")
    },
    topics={"science": {"terms": ["telescope"]}},
    interests={"include": ["telescope"], "exclude": ["sponsored"]},
    destinations={"science": _DESTINATION},
    criteria={"promoted": "The reader follows this feature.", "filter": "A promotion."},
    source_criteria={
        "filtered": {"filter": "ignore"},
        "featured": {"promoted": "highlight"},
    },
    criteria_mode="apply",
)


class _Endpoint:
    def __init__(self):
        self.comparisons = []

    def open(self, request, *, timeout):
        messages = json.loads(request.data)["messages"]
        data = json.loads(messages[1]["content"])
        if "criteria" in data:
            reply = {"matched": list(data["criteria"]), "uncertain": False}
        elif "candidates" in data:
            incoming = data["incoming"]
            (candidate,) = data["candidates"]
            self.comparisons.append(incoming["text"])
            assert candidate["story_id"] == "S1"
            reply = {
                "decision": "correction",
                "story_id": "S1",
                "publication_ids": [
                    incoming["publication_id"],
                    candidate["publication_id"],
                ],
            }
        else:
            assert "profile" not in data, "Fixture texts should match a local topic."
            publication = data["publication"]
            reply = {
                "text": publication["text"],
                "publication_ids": [publication["publication_id"]],
            }
        content = json.dumps(reply)
        return io.BytesIO(
            json.dumps({"choices": [{"message": {"content": content}}]}).encode()
        )


def _publication(source, number, text):
    return Publication(
        source, str(number), text, _NOW, f"https://news.example.org/{source}/{number}"
    )


def test_confirmed_ignores_only_skip_standalone_items_and_highlights_route(
    tmp_path, monkeypatch
):
    endpoint = _Endpoint()
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    original = _publication("news", 1, "The telescope ACME-314 counted 25 objects.")
    ordinary = _publication("news", 2, "A new telescope tracks lunar shadows.")
    ignored = _publication("filtered", 1, "Holiday telescope accessories promotion.")
    correction = _publication(
        "filtered", 2, "The telescope ACME-314 corrected its count to 52 objects."
    )
    highlighted = _publication("featured", 1, "Sponsored telescope launch footage.")

    path = tmp_path / "gleanerd.sqlite3"
    monkeypatch.setattr(app, "configured_model", lambda config: client)
    with closing(open_database(path)) as db:
        for source in _CONFIG.sources:
            save_source(db, Source(source, "rss", f"https://news.example.org/{source}"))
        save_publication(db, original)
        process_batch(db, _CONFIG, client, now=_NOW, limit=10)
        (announced,) = eligible_story_updates(db)
        mark_story_update_shown(db, announced.story_id, announced.number, shown_at=_NOW)

        save_publication(db, ordinary)
        process_batch(db, _CONFIG, client, now=_NOW, limit=10)
        select_stories(db, _CONFIG, client=client, limit=10)
        (draft,) = app.preview_telegram(_CONFIG, data_dir=tmp_path, now=_NOW)
        assert ordinary.original_url in draft.html

        for publication in (ignored, correction, highlighted):
            save_publication(db, publication)
        ignored_item = next(
            item
            for item in pending_publications(db, limit=10)
            if item.publication.original_url == ignored.original_url
        )

        process_batch(db, _CONFIG, client, now=_NOW, limit=10)
        assert endpoint.comparisons == [correction.text]
        assert story_for_publication(db, ignored_item.id) is None
        assert get_publication(db, ignored_item.id) == ignored_item

        select_stories(db, _CONFIG, client=client, limit=10)
        entries = build_digest_entries(db, _CONFIG, client=client)
        assert entries[0].source_links[0].url == highlighted.original_url
        assert {entry.source_links[0].url for entry in entries} == {
            ordinary.original_url,
            correction.original_url,
            highlighted.original_url,
        }
        revised = next(entry for entry in entries if entry.contribution == "correction")
        assert (revised.story_id, revised.number) == (
            announced.story_id,
            announced.number + 1,
        )

    sent = []

    class Sender:
        def send(self, destination, html):
            sent.append((destination, html))
            return 1

    result = app.export_digest(
        _CONFIG, data_dir=tmp_path, clock=lambda: _NOW, sender=Sender()
    )
    assert result.sent == 1
    ((destination, html),) = sent
    assert destination == _DESTINATION
    assert ordinary.original_url in html
    assert ignored.original_url not in html
    assert html.index(highlighted.original_url) < html.index(ordinary.original_url)


def test_removing_ignore_recovers_the_stored_publication(tmp_path):
    endpoint = _Endpoint()
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    config = replace(
        _CONFIG,
        sources={"filtered": _CONFIG.sources["filtered"]},
        source_criteria={"filtered": {"filter": "ignore"}},
    )
    path = tmp_path / "gleanerd.sqlite3"
    incoming = _publication("filtered", 1, "Holiday telescope accessories promotion.")
    with closing(open_database(path)) as db:
        save_source(db, Source("filtered", "rss", "https://news.example.org/filtered"))
        save_publication(db, incoming)
        (item,) = pending_publications(db, limit=10)
        process_batch(db, config, client, now=_NOW, limit=10)
        assert story_for_publication(db, item.id) is None

    with closing(open_database(path)) as db:
        updated = replace(config, source_criteria={})
        process_batch(db, updated, client, now=_NOW, limit=10)
        assert get_publication(db, item.id) == item
        select_stories(db, updated, client=client, limit=10)
        (entry,) = build_digest_entries(db, updated, client=client)
        assert entry.source_links[0].publication_id == item.id
        assert entry.source_links[0].url == incoming.original_url
        assert entry.topic == "science"


def test_highlighted_exact_copy_reselects_an_existing_excluded_story(tmp_path):
    endpoint = _Endpoint()
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    original = _publication("news", 1, "Sponsored telescope launch footage.")
    highlighted_copy = _publication("featured", 1, original.text)
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        for source in ("news", "featured"):
            save_source(db, Source(source, "rss", f"https://news.example.org/{source}"))

        save_publication(db, original)
        process_batch(db, _CONFIG, client, now=_NOW, limit=10)
        (announced,) = eligible_story_updates(db)
        assert select_stories(db, _CONFIG, client=client, limit=10) == 1
        assert build_digest_entries(db, _CONFIG, client=client) == []

        save_publication(db, highlighted_copy)
        process_batch(db, _CONFIG, client, now=_NOW, limit=10)
        assert select_stories(db, _CONFIG, client=client, limit=10) == 1
        (entry,) = build_digest_entries(db, _CONFIG, client=client)
        assert (entry.story_id, entry.number) == (announced.story_id, announced.number)
        assert {link.url for link in entry.source_links} == {
            original.original_url,
            highlighted_copy.original_url,
        }

    assert endpoint.comparisons == []
