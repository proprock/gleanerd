import io
import json
import logging
from concurrent.futures import ThreadPoolExecutor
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
        folder = "news"
        kind = "telegram"
        channel = "fixture_news"
        processing = "local"
        [sources.copies]
        folder = "news"
        kind = "telegram"
        channel = "fixture_copies"
        processing = "local"
        [telegram.folders.news]
        title = "News"
        [telegram.folders.news.topics.science]
        keywords = ["telescope"]
        [telegram.folders.news.topics.science.telegram]
        channel = -1001234567890
        [export.schedule]
        interval_hours = 1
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
        metrics_path = data / "logs" / "processing-metrics.jsonl"
        previous = (
            metrics_path.read_text().splitlines() if metrics_path.exists() else []
        )
        assert app.main(["--config", str(config)]) == 0
        output = capsys.readouterr()
        lines = metrics_path.read_text().splitlines()
        assert lines[:-1] == previous
        assert len(lines) == len(previous) + 1
        assert not any(line.startswith("{") for line in output.err.splitlines())
        return json.loads(lines[-1]), output

    return path, run


def test_cycle_reports_stage_counts_without_private_text(cycle, monkeypatch):
    path, run = cycle
    now = _NOW
    original = "A secret fixture telescope reported ACME-314."
    changed = f"{original} The notice was reposted."
    draft = "A new telescope identified comet ZETA-700."

    class Endpoint:
        def open(self, request, *, timeout):
            request_data = json.loads(request.data)
            data = json.loads(request_data["messages"][1]["content"])
            if "topics" in data:
                content = json.dumps(
                    {"topic": next(iter(data["topics"])), "reason": "Fixture."}
                )
                return io.BytesIO(
                    json.dumps(
                        {"choices": [{"message": {"content": content}}]}
                    ).encode()
                )
            if "first" in data:
                return _same_event_reply()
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
        # A repost, not a forward: a forward would join without comparison.
        save_publication(db, Publication("copies", "3", changed, now))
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
    assert stages["grouping"]["counts"] == {
        "completed": 4,
        "deferred": 0,
        "pending_after": 0,
        "oldest_after_s": 0,
    }
    # One comparison and its same-event checks in both report orders.
    assert stages["model_comparison"]["counts"] == {"requests": 3}
    assert stages["profile_selection"]["counts"]["saved"] == 2
    for stage in [event, *stages.values()]:
        assert datetime.fromisoformat(stage["started_at"]).utcoffset() == timedelta(0)
        assert datetime.fromisoformat(stage["ended_at"]).utcoffset() == timedelta(0)
        assert stage["elapsed_ms"] >= 0
    assert "secret fixture" not in output.err
    assert "t.me" not in output.err
    assert "secret fixture" not in json.dumps(event)
    assert "t.me" not in json.dumps(event)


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
        # Another channel: a same-channel post with another opening is a series.
        save_publication(db, Publication("copies", "2", changed, now))
        save_publication(db, Publication("copies", "3", changed, now))

    event, output = run(Endpoint())
    assert event["stages"]["model_comparison"]["failures"] == {"timeout": 1}
    assert event["counts"]["deferred"] == 2
    assert "private endpoint diagnostic" not in output.err
    with closing(open_database(path)) as db:
        assert {
            item.publication.native_id for item in pending_publications(db, limit=5)
        } == {
            "2",
            "3",
        }


@pytest.mark.parametrize(
    "content",
    [
        "{private malformed reply",
        json.dumps(
            {
                "decision": "repeat",
                "story_id": "private-unknown-story",
                "publication_ids": [2, 1],
            }
        ),
    ],
    ids=["malformed_json", "invalid_reference"],
)
def test_cycle_counts_invalid_comparison_and_preserves_pending(
    cycle, monkeypatch, content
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
                "copies",
                "2",
                "The telescope privately corrected ACME-314.",
                _NOW,
                original_url="https://private.example.org/correction",
            ),
        )

    event, output = run(Endpoint())
    comparison = event["stages"]["model_comparison"]
    assert comparison["failures"] == {"invalid_response": 1}
    assert comparison["counts"] == {"requests": 1}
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


def test_a_model_failure_is_logged_with_stage_model_and_publications(
    cycle, monkeypatch
):
    path, run = cycle

    class Endpoint:
        def open(self, request, *, timeout):
            envelope = {"choices": [{"message": {"content": "None</think> {bad"}}]}
            return io.BytesIO(json.dumps(envelope).encode())

    monkeypatch.setattr(app, "export_due_digest", lambda config: app.DispatchResult())
    with closing(open_database(path)) as db:
        save_publication(
            db, Publication("news", "1", "The telescope observed ACME-314.", _NOW)
        )
        save_publication(
            db, Publication("copies", "2", "The telescope corrected ACME-314.", _NOW)
        )

    _, output = run(Endpoint())
    (line,) = [
        line for line in output.err.splitlines() if "Model model_comparison" in line
    ]
    assert "failed (invalid_response)" in line
    assert "first '{' at 13" in line
    assert line.endswith("[model fixture, publications 2, 1]")
    assert "</think>" not in line


def test_cycle_distinguishes_selection_and_digest_failures(cycle, monkeypatch):
    path, run = cycle
    now = _NOW

    class Endpoint:
        def open(self, request, *, timeout):
            data = json.loads(json.loads(request.data)["messages"][1]["content"])
            text = data.get("publication", {}).get("text", "")
            if "topics" in data and "telescope" in text:
                content = json.dumps(
                    {"topic": next(iter(data["topics"])), "reason": "Fixture."}
                )
                return io.BytesIO(
                    json.dumps(
                        {"choices": [{"message": {"content": content}}]}
                    ).encode()
                )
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


def test_cycle_logs_an_unavailable_feed_without_its_query(
    tmp_path, monkeypatch, capsys
):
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
    (line,) = (
        (tmp_path / ".local/logs/processing-metrics.jsonl").read_text().splitlines()
    )
    event = json.loads(line)
    assert not any(line.startswith("{") for line in output.err.splitlines())

    assert event["stages"]["source_ingestion"]["counts"] == {
        "received": 1,
        "unavailable_feeds": 1,
    }
    assert event["counts"]["received"] == 1
    assert (
        "Feed 'down' (https://down.example.org/feed.xml) is unavailable" in output.err
    )
    assert "ConnectionError" in output.err
    assert "token=" not in output.err


def test_cycle_reports_both_queue_ages(cycle, monkeypatch):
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
    grouping = event["stages"]["grouping"]["counts"]
    assert grouping["pending_after"] == 1
    assert grouping["oldest_after_s"] == 3600
    assert grouping["completed"] == 1
    event, _ = run(Endpoint())
    assert event["stages"]["grouping"]["counts"]["completed"] == 0
    selection = event["stages"]["profile_selection"]["counts"]
    assert selection["pending_after"] == 1
    assert selection["oldest_after_s"] == 7200
    assert event["stages"]["model_selection"]["failures"] == {"timeout": 1}


def test_permission_filtered_shortlist_skips_model_call(tmp_path):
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


def test_edit_during_comparison_leaves_new_revision_in_queue(cycle, monkeypatch):
    path, run = cycle
    monkeypatch.setattr(app, "export_due_digest", lambda config: app.DispatchResult())

    class EditEndpoint:
        def open(self, request, *, timeout):
            data = json.loads(json.loads(request.data)["messages"][1]["content"])
            if "topics" in data:
                content = json.dumps(
                    {"topic": next(iter(data["topics"])), "reason": "Fixture."}
                )
                return io.BytesIO(
                    json.dumps(
                        {"choices": [{"message": {"content": content}}]}
                    ).encode()
                )
            with closing(open_database(path)) as db:
                save_publication(
                    db, Publication("copies", "2", "Telescope XR-457 retracted", _NOW)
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
        for source, i in (("news", "1"), ("copies", "2")):
            save_publication(
                db, Publication(source, i, f"Telescope XR-457 update {i}", _NOW)
            )
    event, _ = run(EditEndpoint())
    counts = event["stages"]["grouping"]["counts"]
    assert counts["completed"] == 1
    assert counts["pending_after"] == 1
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
            if "topics" in data:
                content = json.dumps(
                    {"topic": next(iter(data["topics"])), "reason": "Fixture."}
                )
                return io.BytesIO(
                    json.dumps(
                        {"choices": [{"message": {"content": content}}]}
                    ).encode()
                )
            if "first" in data:
                return _same_event_reply()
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
            source = "copies" if i else "news"
            save_publication(db, Publication(source, str(i), text, _NOW))
    first, _ = run(endpoint)
    assert first["stages"]["model_comparison"]["failures"] == {"invalid_response": 1}
    assert endpoint.calls == 1
    run(endpoint)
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


def test_concurrent_cycles_append_private_complete_reports(
    tmp_path, monkeypatch, capsys
):
    from gleanerd import metrics

    monkeypatch.chdir(tmp_path)

    def run(number):
        with metrics.observe_cycle():
            metrics.count("cycle", received=number)

    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(run, range(12)))

    path = tmp_path / ".local/logs/processing-metrics.jsonl"
    reports = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(reports) == 12
    assert len({report["cycle_id"] for report in reports}) == 12
    assert sorted(report["counts"]["received"] for report in reports) == list(range(12))
    assert path.stat().st_mode & 0o077 == 0
    assert capsys.readouterr().err == ""


def test_failed_cycle_is_written_without_exposing_the_exception(tmp_path, monkeypatch):
    from gleanerd import metrics

    monkeypatch.chdir(tmp_path)
    with (
        pytest.raises(RuntimeError, match="private exception text"),
        metrics.observe_cycle(),
    ):
        raise RuntimeError("private exception text")

    report = json.loads((tmp_path / ".local/logs/processing-metrics.jsonl").read_text())
    assert report["outcome"] == "failed"
    assert "private exception text" not in json.dumps(report)


def test_metrics_write_failure_preserves_cycle_error(tmp_path, monkeypatch, capsys):
    from gleanerd import metrics

    monkeypatch.chdir(tmp_path)
    (tmp_path / ".local").mkdir()
    (tmp_path / ".local/logs").touch()
    with (
        pytest.raises(RuntimeError, match="private exception text"),
        metrics.observe_cycle(),
    ):
        raise RuntimeError("private exception text")

    output = capsys.readouterr().err
    assert "WARN processing_metrics" in output
    assert "Could not append cycle metrics" in output
    assert "private exception text" not in output


def _same_event_reply():
    """Answer the model's same-event check of two reports as one event."""
    return io.BytesIO(
        json.dumps(
            {"choices": [{"message": {"content": json.dumps({"same_event": True})}}]}
        ).encode()
    )
