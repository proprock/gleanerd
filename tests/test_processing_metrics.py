import io
import json
import logging
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from requests import ConnectionError, Response
from requests.adapters import HTTPAdapter

from gleanerd import app
from gleanerd.model import ModelClient, ModelSettings
from gleanerd.publications import Publication
from gleanerd.storage import (
    Source,
    Story,
    open_database,
    pending_publications,
    save_processing_result,
    save_publication,
    save_source,
)

_NOW = datetime(2026, 12, 11, 12, tzinfo=UTC)


@pytest.fixture
def cycle(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    data = tmp_path / ".local"
    data.mkdir()
    config = tmp_path / "config.toml"
    config.write_text("""
        [sources.news]
        kind = "telegram"
        channel = "fixture_news"
        processing = "local"
        [sources.copies]
        kind = "telegram"
        channel = "fixture_copies"
        processing = "local"
        [topics.science]
        terms = ["telescope"]
        [export.telegram.channels]
        science = -1001234567890
        [export.schedule]
        time = "00:00"
        timezone = "UTC"
    """)
    path = data / "gleanerd.sqlite3"
    with closing(open_database(path)) as db:
        save_source(db, Source("news", "telegram", "1234"))
        save_source(db, Source("copies", "telegram", "2345"))

    run_cycle = app.run_cycle
    monkeypatch.setattr(
        app, "run_cycle", lambda config: run_cycle(config, clock=lambda: _NOW)
    )

    def run(endpoint):
        client = ModelClient(
            ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
        )
        monkeypatch.setattr(app, "configured_model", lambda config: client)
        assert app.main(["--config", str(config)]) == 0
        output = capsys.readouterr()
        lines = [line for line in output.err.splitlines() if line.startswith("{")]
        assert len(lines) == 1
        return json.loads(lines[0]), output

    return path, run


def test_cycle_counts_exact_links_and_model_repeats(cycle, monkeypatch):
    path, run = cycle
    now = _NOW
    original = "A secret fixture telescope reported ACME-314."
    changed = f"{original} The notice was reposted."
    draft = "A new telescope identified comet ZETA-700."

    class Endpoint:
        def open(self, request, *, timeout):
            request_data = json.loads(request.data)
            data = json.loads(request_data["messages"][1]["content"])
            incoming = data["incoming"]
            candidate = data["candidates"][0]
            reply = {
                "decision": "repeat",
                "story_id": candidate["story_id"],
                "publication_ids": [
                    incoming["publication_id"],
                    candidate["publication_id"],
                ],
            }
            return io.BytesIO(
                json.dumps(
                    {"choices": [{"message": {"content": json.dumps(reply)}}]}
                ).encode()
            )

    monkeypatch.setattr(app, "export_due_digest", lambda config: app.DispatchResult())
    with closing(open_database(path)) as db:
        save_publication(db, Publication("news", "1", original, now))
        (item,) = pending_publications(db, limit=1)
        assert save_processing_result(
            db,
            item,
            Story("fixture", original, "", 0, 1),
            contribution="original",
            record_update=True,
        )
        save_publication(db, Publication("copies", "2", original, now))
        save_publication(
            db,
            Publication(
                "copies", "3", changed, now, forward_reference="https://t.me/c/1234/1"
            ),
        )
        save_publication(db, Publication("news", "4", draft, now))
        save_publication(
            db,
            Publication(
                "copies", "5", draft, now, forward_reference="https://t.me/c/1234/4"
            ),
        )

    event, output = run(Endpoint())
    assert event["event"] == "processing_cycle"
    assert event["cycle_id"]
    assert event["counts"]["processed"] == 4
    stages = event["stages"]
    assert stages["exact_copy_batch"]["counts"] == {
        "checked": 4,
        "matches": 1,
        "linked_with_forward": 1,
    }
    assert stages["exact_copy_history"]["counts"] == {
        "checked": 3,
        "matches": 1,
        "linked_without_forward": 1,
    }
    assert stages["candidate_retrieval"]["counts"]["candidates"] >= 1
    assert stages["grouping"]["counts"]["forwards_with_changed_text"] == 1
    assert stages["model_comparison"]["counts"] == {
        "requests": 1,
        "repeats_with_changed_text": 1,
    }
    assert stages["profile_selection"]["counts"]["saved"] == 2
    for stage in [event, *stages.values()]:
        assert datetime.fromisoformat(stage["started_at"]).utcoffset() == timedelta(0)
        assert datetime.fromisoformat(stage["ended_at"]).utcoffset() == timedelta(0)
        assert stage["elapsed_ms"] >= 0
    assert "secret fixture" not in output.err
    assert "t.me" not in output.err


def test_cycle_records_comparison_timeout_and_preserves_pending(cycle, monkeypatch):
    path, run = cycle
    now = _NOW

    class Endpoint:
        def open(self, request, *, timeout):
            raise TimeoutError("private endpoint diagnostic")

    monkeypatch.setattr(app, "export_due_digest", lambda config: app.DispatchResult())
    with closing(open_database(path)) as db:
        save_publication(
            db, Publication("news", "1", "The telescope observed ACME-314.", now)
        )
        changed = "The telescope corrected ACME-314."
        save_publication(db, Publication("news", "2", changed, now))
        save_publication(db, Publication("copies", "3", changed, now))

    event, output = run(Endpoint())
    assert event["stages"]["model_comparison"]["failures"] == {"timeout": 1}
    assert event["counts"]["deferred"] == 2
    assert event["stages"]["exact_copy_batch"]["counts"] == {"checked": 3, "matches": 1}
    assert "private endpoint diagnostic" not in output.err
    with closing(open_database(path)) as db:
        assert {
            item.publication.native_id for item in pending_publications(db, limit=5)
        } == {
            "2",
            "3",
        }


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        ("{private malformed reply", "malformed_json"),
        (
            json.dumps(
                {
                    "decision": "repeat",
                    "story_id": "private-unknown-story",
                    "publication_ids": [2, 1],
                }
            ),
            "invalid_reference",
        ),
    ],
)
def test_cycle_breaks_down_invalid_comparison_and_preserves_pending(
    cycle, monkeypatch, content, reason
):
    path, run = cycle

    class Endpoint:
        def open(self, request, *, timeout):
            envelope = {"choices": [{"message": {"content": content}}]}
            return io.BytesIO(json.dumps(envelope).encode())

    monkeypatch.setattr(app, "export_due_digest", lambda config: app.DispatchResult())
    with closing(open_database(path)) as db:
        save_publication(
            db, Publication("news", "1", "The telescope observed ACME-314.", _NOW)
        )
        save_publication(
            db,
            Publication(
                "news",
                "2",
                "The telescope privately corrected ACME-314.",
                _NOW,
                original_url="https://private.example.org/correction",
            ),
        )

    event, output = run(Endpoint())
    comparison = event["stages"]["model_comparison"]
    assert comparison["details"]["failed_fresh"] == 1
    assert comparison["details"]["failed_candidates_1"] == 1
    assert comparison["details"]["failed_ms"] >= 0
    assert comparison["failures"] == {"invalid_response": 1}
    assert comparison["counts"] == {"requests": 1, f"invalid_response_{reason}": 1}
    assert event["counts"]["deferred"] == 1
    for private_data in (
        "ACME-314",
        "private.example.org",
        "private malformed reply",
        "private-unknown-story",
        "Choose a candidate",
    ):
        assert private_data not in output.err
    with closing(open_database(path)) as db:
        (pending,) = pending_publications(db, limit=5)
        assert pending.publication.native_id == "2"


def test_cycle_distinguishes_selection_and_digest_failures(cycle, monkeypatch):
    path, run = cycle
    now = _NOW

    class Endpoint:
        def open(self, request, *, timeout):
            return io.BytesIO(b"private malformed reply")

    class Sender:
        def send(self, destination, html):
            return 1

    process = app.run_cycle
    monkeypatch.setattr(
        app,
        "run_cycle",
        lambda config: process(replace(config, announcement_mode="summary")),
    )
    export = app.export_due_digest
    monkeypatch.setattr(
        app,
        "export_due_digest",
        lambda config: export(
            replace(config, announcement_mode="summary"),
            clock=lambda: now,
            sender=Sender(),
        ),
    )
    with closing(open_database(path)) as db:
        save_publication(
            db, Publication("news", "1", "The telescope discovered ACME-314.", now)
        )
        save_publication(
            db, Publication("news", "2", "An unrelated causeway opened.", now)
        )

    event, output = run(Endpoint())
    assert event["stages"]["profile_selection"]["counts"]["deferred"] == 1
    assert event["stages"]["model_selection"]["failures"] == {"invalid_response": 1}
    assert event["stages"]["digest_preparation"]["counts"] == {"entries": 1, "parts": 1}
    assert event["stages"]["model_excerpt"]["failures"] == {"invalid_response": 2}
    assert "private malformed reply" not in output.err


def test_cycle_logs_rss_output_without_logging_feed_urls(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    # The RSS adapter changes this process-wide flag. Restore it after this test.
    monkeypatch.setattr(logging.getLogger("reader"), "propagate", True)
    config = tmp_path / "feeds.toml"
    config.write_text("""
        [sources.ready]
        kind = "rss"
        url = "https://ready.example.org/feed.xml"
        [sources.down]
        kind = "rss"
        url = "https://down.example.org/feed.xml?token=fixture-only"
    """)
    feed = b"""<rss version="2.0"><channel><title>Fixture</title>
        <item><guid>1</guid><title>Fixture entry</title></item></channel></rss>"""

    def send(adapter, request, **kwargs):
        if request.url.startswith("https://down.example.org/"):
            raise ConnectionError("fixture-only")
        response = Response()
        response.status_code = 200
        response.url = request.url
        response.headers["Content-Type"] = "application/rss+xml"
        response.raw = io.BytesIO(feed)
        return response

    monkeypatch.setattr(HTTPAdapter, "send", send)
    assert app.main(["--config", str(config)]) == 1
    output = capsys.readouterr()
    (line,) = [line for line in output.err.splitlines() if line.startswith("{")]
    event = json.loads(line)

    assert event["stages"]["source_ingestion"]["counts"] == {
        "received": 1,
        "unavailable_feeds": 1,
    }
    assert event["counts"]["received"] == 1
    assert "fixture-only" not in output.err
    assert "example.org" not in output.err


def test_cycle_tracks_retries_and_both_queue_ages(cycle, monkeypatch):
    path, run = cycle
    monkeypatch.setattr(app, "export_due_digest", lambda config: app.DispatchResult())

    class Endpoint:
        def open(self, request, *, timeout):
            raise TimeoutError

    with closing(open_database(path)) as db:
        save_publication(
            db, Publication("news", "1", "Notice XR-457", _NOW - timedelta(hours=2))
        )
        save_publication(
            db, Publication("copies", "2", "Details XR-457", _NOW - timedelta(hours=1))
        )

    event, _ = run(Endpoint())
    grouping = event["stages"]["grouping"]["details"]
    assert grouping["pending_before"] == 2
    assert grouping["oldest_before_s"] == 7200
    assert grouping["pending_after"] == 1
    assert grouping["oldest_after_s"] == 3600
    assert grouping["fresh_attempts"] == 2
    assert grouping["completed"] == 1
    assert grouping["retrieved_0"] == grouping["retrieved_1"] == 1
    assert grouping["authorized_1"] == grouping["evidence_identifier"] == 1
    assert grouping["comparison_bypassed"] == 1
    event, _ = run(Endpoint())
    grouping = event["stages"]["grouping"]["details"]
    assert grouping["retry_attempts"] == 1
    assert grouping["completed"] == 0
    selection = event["stages"]["profile_selection"]["details"]
    assert selection["pending_before"] == selection["pending_after"] == 1
    assert selection["oldest_after_s"] == 7200
    assert selection["retry_attempts"] == 1
    assert selection["reason_retry"] == 1
    assert event["stages"]["model_selection"]["details"]["failed_retry"] == 1


def test_permission_filtered_shortlist_is_visible_without_model_call(tmp_path):
    from gleanerd.config import Config
    from gleanerd.metrics import observe_cycle
    from gleanerd.processing.pipeline import process_batch

    config = Config(sources={"copies": {"processing": "local"}})

    class Denied:
        def open(self, request, *, timeout):
            pytest.fail("A restricted candidate must not reach inference")

    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=Denied()
    )
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        for i, key in enumerate(("news", "copies")):
            save_source(db, Source(key, "telegram", str(1234 + i)))
            save_publication(db, Publication(key, "1", f"Notice {i} XR-457", _NOW))
        with observe_cycle(emit=False) as stages:
            process_batch(db, config, client, now=_NOW, limit=2)
    assert "model_comparison" not in stages
    metrics = stages["grouping"].details
    assert metrics["retrieved_1"] == 1
    assert metrics["authorized_0"] == metrics["comparison_bypassed"] == 2


def test_edit_during_comparison_leaves_new_revision_in_queue(cycle, monkeypatch):
    path, run = cycle
    monkeypatch.setattr(app, "export_due_digest", lambda config: app.DispatchResult())

    class EditEndpoint:
        def open(self, request, *, timeout):
            data = json.loads(json.loads(request.data)["messages"][1]["content"])
            with closing(open_database(path)) as db:
                save_publication(
                    db, Publication("news", "2", "Telescope XR-457 retracted", _NOW)
                )
            decision = {
                "decision": "unrelated",
                "story_id": None,
                "publication_ids": [data["incoming"]["publication_id"]],
            }
            return io.BytesIO(
                json.dumps(
                    {"choices": [{"message": {"content": json.dumps(decision)}}]}
                ).encode()
            )

    with closing(open_database(path)) as db:
        for i in ("1", "2"):
            save_publication(
                db, Publication("news", i, f"Telescope XR-457 update {i}", _NOW)
            )
    event, _ = run(EditEndpoint())
    details = event["stages"]["grouping"]["details"]
    assert details["completed"] == 1
    assert details["pending_after"] == 1
    with closing(open_database(path)) as db:
        (new,) = pending_publications(db, limit=1)
        assert new.revision == 2


def test_bad_reference_recovers_once_on_later_cycle(cycle, monkeypatch):
    path, run = cycle
    monkeypatch.setattr(app, "export_due_digest", lambda config: app.DispatchResult())

    class Endpoint:
        calls = 0

        def open(self, request, *, timeout):
            data = json.loads(json.loads(request.data)["messages"][1]["content"])
            self.calls += 1
            reply = {
                "decision": "repeat",
                "story_id": "S1",
                "publication_ids": [
                    data["incoming"]["publication_id"],
                    999 if self.calls == 1 else data["candidates"][0]["publication_id"],
                ],
            }
            return io.BytesIO(
                json.dumps(
                    {"choices": [{"message": {"content": json.dumps(reply)}}]}
                ).encode()
            )

    endpoint = Endpoint()
    with closing(open_database(path)) as db:
        for i, text in enumerate(
            ("Telescope TX-241 started.", "New telescope TX-241 started.")
        ):
            save_publication(db, Publication("news", str(i), text, _NOW))
    first, _ = run(endpoint)
    assert first["stages"]["model_comparison"]["details"]["invalid_support"] == 1
    assert endpoint.calls == 1
    second, _ = run(endpoint)
    assert second["stages"]["grouping"]["details"]["retry_attempts"] == 1
    run(endpoint)
    assert endpoint.calls == 2
    with closing(open_database(path)) as db:
        assert not pending_publications(db, limit=1)
        assert (
            db.execute(
                "SELECT COUNT(*) FROM decision_log WHERE outcome='duplicate'"
            ).fetchone()[0]
            == 1
        )


def test_model_p95_includes_failed_calls_without_exposing_samples(monkeypatch):
    from gleanerd import metrics

    ticks = iter([0.0, *[t for i in range(1, 21) for t in (0.0, i / 1000)], 1.0])
    monkeypatch.setattr(metrics, "perf_counter", lambda: next(ticks))
    with metrics.observe_cycle(emit=False) as stages:
        for i in range(20):
            try:
                with metrics.measure("model_selection"):
                    if i == 18:
                        raise TimeoutError
            except TimeoutError:
                pass
    report = stages["model_selection"].report()
    assert report["p95_ms"] == 19
    assert "latencies" not in report
