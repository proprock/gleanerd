"""Prepared announcements and repeats have one-way export semantics."""

import io
import json
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from gleanerd.app import export_digest, preview_telegram
from gleanerd.config import Config
from gleanerd.model import ModelClient, ModelSettings
from gleanerd.preferences import select_stories
from gleanerd.processing.pipeline import process_batch
from gleanerd.publications import Publication
from gleanerd.storage import Source, open_database, save_publication, save_source

NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)
CONFIG = Config(
    sources={"news": {"processing": "local"}},
    topics={"science": {"terms": ["telescope"]}},
    destinations={"science": -100123},
    announcement_mode="lead",
    announcement_max_chars=120,
)


class ModelEndpoint:
    def __init__(self):
        self.calls = []

    def open(self, request, *, timeout):
        data = json.loads(json.loads(request.data)["messages"][1]["content"])
        self.calls.append(data)
        publication = data["publication"]
        result = {
            "text": "Telescope discovered a second comet.",
            "publication_ids": [publication["publication_id"]],
        }
        return io.BytesIO(
            json.dumps(
                {"choices": [{"message": {"content": json.dumps(result)}}]}
            ).encode()
        )


class Sender:
    def __init__(self):
        self.sent = []

    def send(self, destination, html):
        self.sent.append(html)
        return len(self.sent)


def ingest(db, config, client, key, text, now=NOW):
    save_publication(
        db, Publication("news", key, text, now, f"https://example.org/{key}")
    )
    assert process_batch(db, config, client, now=now, limit=10).processed == 1
    select_stories(db, config, client=None, limit=10)


def test_announcement_is_prepared_once_and_new_settings_apply_only_to_new_stories(
    tmp_path, monkeypatch
):
    endpoint = ModelEndpoint()
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    monkeypatch.setattr("gleanerd.app.configured_model", lambda config: client)
    old_text = "Telescope discovered a planet. The observation lasted twelve hours."
    new_text = "Telescope discovered a second comet. The orbit is unusually distant."
    changed = replace(CONFIG, announcement_mode="summary", announcement_max_chars=40)
    later = NOW + timedelta(days=30)
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://example.org/feed"))
        ingest(db, CONFIG, client, "first", old_text)
        ingest(db, changed, client, "second", new_text, later)
    assert len(endpoint.calls) == 1
    sender = Sender()
    assert (
        export_digest(
            changed, data_dir=tmp_path, sender=sender, clock=lambda: later
        ).sent
        >= 1
    )
    text = "\n".join(sender.sent)
    assert old_text in text
    assert "Telescope discovered a second comet." in text
    assert "The orbit is unusually distant." not in text
    assert len(endpoint.calls) == 1


def test_late_repeat_after_send_is_never_exported(tmp_path):
    endpoint = ModelEndpoint()
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    original = "Telescope discovered a planet near a nearby star."
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://example.org/feed"))
        ingest(db, CONFIG, client, "first", original)
    sender = Sender()
    assert (
        export_digest(CONFIG, data_dir=tmp_path, sender=sender, clock=lambda: NOW).sent
        == 1
    )
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        ingest(
            db, replace(CONFIG, announcement_mode="summary"), client, "repeat", original
        )
    assert (
        export_digest(CONFIG, data_dir=tmp_path, sender=sender, clock=lambda: NOW).sent
        == 0
    )
    assert len(sender.sent) == 1
    assert endpoint.calls == []


def test_repeat_before_send_is_included_after_preview(tmp_path):
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=ModelEndpoint()
    )
    original = "Telescope discovered a planet near a nearby star."
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://example.org/feed"))
        ingest(db, CONFIG, client, "first", original)
    preview = preview_telegram(CONFIG, data_dir=tmp_path, now=NOW)
    assert len(preview) == 1 and "example.org/first" in preview[0].html
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        ingest(db, CONFIG, client, "repeat", original)
    sender = Sender()
    assert (
        export_digest(CONFIG, data_dir=tmp_path, sender=sender, clock=lambda: NOW).sent
        == 1
    )
    assert "example.org/first" in sender.sent[0]
    assert "example.org/repeat" in sender.sent[0]
