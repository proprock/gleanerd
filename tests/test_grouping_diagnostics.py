import io
import json
from contextlib import closing
from datetime import UTC, datetime

import pytest

from gleanerd.model import ModelClient, ModelSettings, ModelSource


class Endpoint:
    def open(self, request, *, timeout):
        response = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "decision": "repeat",
                                "story_id": "S1",
                                "publication_ids": [1, 2],
                            }
                        )
                    }
                }
            ]
        }
        return io.BytesIO(json.dumps(response).encode())


def test_comparison_trace_records_candidate_and_decision_without_text():
    from gleanerd.processing.diagnostics import observe_grouping

    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "test"), opener=Endpoint()
    )
    with observe_grouping() as events:
        client.compare(
            ModelSource(1, "private input", "local"),
            {"story-a": ModelSource(2, "private candidate", "local")},
        )

    assert events == [
        {
            "event": "model_proposal",
            "publication_id": 1,
            "candidate_ids": [2],
            "label": "repeat",
            "story_id": "story-a",
        },
        {
            "event": "model_decision",
            "publication_id": 1,
            "candidate_ids": [2],
            "label": "repeat",
            "story_id": "story-a",
        },
    ]
    assert "private" not in repr(events)


def test_trace_context_is_reset_after_exception():
    from gleanerd.processing.diagnostics import observe_grouping, record_grouping

    with pytest.raises(ValueError), observe_grouping() as events:
        record_grouping("test", publication_id=1)
        raise ValueError("failure")
    record_grouping("test", publication_id=2)
    assert events == [{"event": "test", "publication_id": 1}]


def test_pipeline_trace_records_candidates_and_failed_model_without_text(tmp_path):
    from gleanerd.config import Config
    from gleanerd.model import ModelTimeout
    from gleanerd.processing.diagnostics import observe_grouping
    from gleanerd.processing.pipeline import process_batch
    from gleanerd.publications import Publication
    from gleanerd.storage import Source, open_database, save_publication, save_source

    class Model(ModelClient):
        def compare(self, incoming, candidates, **kwargs):
            raise ModelTimeout("private error detail")

    now = datetime(2026, 12, 12, tzinfo=UTC)
    model = Model(ModelSettings("http://127.0.0.1:8080/v1", "test"))
    config = Config(sources={"news": {}})
    with closing(open_database(tmp_path / "test.db")) as db:
        save_source(db, Source("news", "rss", "https://example.org"))
        save_publication(db, Publication("news", "1", "Acme AX-221 first report", now))
        process_batch(db, config, model, now=now, limit=1)
        save_publication(
            db, Publication("news", "2", "Acme AX-221 changed report", now)
        )
        with observe_grouping() as events:
            result = process_batch(db, config, model, now=now, limit=1)
    assert result.deferred == 1
    assert next(event for event in events if event["event"] == "submitted_candidates")[
        "publication_ids"
    ] == [1]
    assert (
        next(event for event in events if event["event"] == "model_error")["error"]
        == "ModelTimeout"
    )
    assert "private" not in repr(events)


def test_diagnostics_do_not_change_candidate_shortlist_or_assignment(tmp_path):
    from gleanerd.config import ComparisonSettings, Config
    from gleanerd.model import ModelDecision
    from gleanerd.processing.diagnostics import observe_grouping
    from gleanerd.processing.pipeline import process_batch
    from gleanerd.publications import Publication
    from gleanerd.storage import Source, open_database, save_publication, save_source

    class Model(ModelClient):
        def __init__(self):
            super().__init__(ModelSettings("http://127.0.0.1:8080/v1", "test"))
            self.received = []

        def compare(self, incoming, candidates, **kwargs):
            self.received.append([item.id for item in candidates.values()])
            return ModelDecision("unrelated", None, (incoming.id,))

    now = datetime(2026, 12, 12, tzinfo=UTC)
    config = Config(
        sources={"news": {}}, comparison=ComparisonSettings(candidate_limit=1)
    )
    results = []
    for enabled in (False, True):
        model = Model()
        with closing(open_database(tmp_path / f"{enabled}.db")) as db:
            save_source(db, Source("news", "rss", "https://example.org"))
            for idx, text in enumerate(
                (
                    "Acme AX-221 third report signal extra",
                    "Acme AX-221 second report",
                    "Acme AX-221 third report signal extra confirmed",
                ),
                1,
            ):
                save_publication(db, Publication("news", str(idx), text, now))
                if enabled:
                    with observe_grouping() as trace:
                        process_batch(db, config, model, now=now, limit=1)
                else:
                    process_batch(db, config, model, now=now, limit=1)
            results.append(
                (
                    model.received,
                    [
                        row[0]
                        for row in db.execute(
                            "select contribution from story_sources order by publication_id"
                        )
                    ],
                )
            )
    assert results[0] == results[1]
    assert (
        len(
            next(event for event in trace if event["event"] == "extended_candidates")[
                "candidates"
            ]
        )
        == 2
    )
    assert (
        len(
            next(event for event in trace if event["event"] == "submitted_candidates")[
                "publication_ids"
            ]
        )
        == 1
    )
