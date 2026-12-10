import io
import json
from contextlib import closing
from datetime import UTC, datetime

from gleanerd.config import Config
from gleanerd.model import ModelClient, ModelSettings
from gleanerd.publications import Publication
from gleanerd.storage import Source, open_database, save_publication, save_source

_NOW = datetime(2026, 12, 10, 10, tzinfo=UTC)


class _ReplayEndpoint:
    def __init__(self):
        self.payloads = []

    def open(self, request, *, timeout):
        data = json.loads(json.loads(request.data)["messages"][1]["content"])
        self.payloads.append(data)
        incoming = data["incoming"]
        (candidate,) = data["candidates"]
        label = "correction" if "52" in incoming["text"] else "repeat"
        result = {
            "decision": label,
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


def test_replay_preserves_correction_and_only_material_versions_are_eligible(tmp_path):
    from gleanerd.processing.pipeline import process_batch
    from gleanerd.storage import eligible_story_updates, mark_story_update_shown

    endpoint = _ReplayEndpoint()
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    config = Config(sources={"news": {"processing": "local"}})
    items = [
        "Acme reported 25 participants in trial ACME-314.",
        "The ACME-314 trial from Acme included 25 participants.",
        "Acme corrected ACME-314 to 52 participants.",
        "Acme announced it would open an office in Warsaw.",
    ]
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed.xml"))

        def ingest(number):
            save_publication(
                db,
                Publication(
                    "news",
                    str(number),
                    items[number - 1],
                    _NOW,
                    f"https://news.example.org/{number}",
                ),
            )
            process_batch(db, config, client, now=_NOW, limit=10)

        ingest(1)
        (announced,) = eligible_story_updates(db)
        mark_story_update_shown(db, announced.story_id, announced.number, shown_at=_NOW)
        ingest(2)
        assert eligible_story_updates(db) == []
        ingest(3)
        ingest(4)

        correction, separate = eligible_story_updates(db)
        assert correction.story_id == announced.story_id
        assert correction.number == 2 and correction.contribution == "correction"
        assert correction.excerpt == items[2]
        assert correction.publication_id == 3
        assert separate.story_id != announced.story_id and separate.number == 1
        assert (
            db.execute(
                "SELECT COUNT(*) FROM story_sources WHERE story_id = ?",
                (announced.story_id,),
            ).fetchone()[0]
            == 3
        )

    assert len(endpoint.payloads) == 2
    assert (
        "25 participants" in endpoint.payloads[1]["candidates"][0]["shown"][0]["text"]
    )


def test_exact_repeat_attaches_link_without_inference(tmp_path):
    from gleanerd.processing.pipeline import process_batch
    from gleanerd.storage import eligible_story_updates

    endpoint = _ReplayEndpoint()
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    config = Config(sources={"news": {"processing": "local"}})
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed.xml"))
        for number, body in enumerate(("New telescope", "New\n telescope"), 1):
            save_publication(
                db,
                Publication(
                    "news",
                    str(number),
                    body,
                    _NOW,
                    original_url=f"https://news.example.org/{number}",
                ),
            )
        assert process_batch(db, config, client, now=_NOW, limit=10).processed == 2
        (update,) = eligible_story_updates(db)
        assert (
            db.execute(
                "SELECT COUNT(*) FROM story_sources WHERE story_id = ?",
                (update.story_id,),
            ).fetchone()[0]
            == 2
        )
    assert endpoint.payloads == []
