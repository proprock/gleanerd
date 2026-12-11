import io
import json
from contextlib import closing
from datetime import UTC, datetime

import pytest

from gleanerd.config import Config
from gleanerd.publications import Publication
from gleanerd.storage import (
    Source,
    open_database,
    pending_publications,
    save_publication,
    save_source,
)


class _Endpoint:
    def __init__(self, content=None, *, fail=False):
        self.content = content
        self.fail = fail
        self.requests = []

    def open(self, request, *, timeout):
        self.requests.append((request, timeout))
        if self.fail:
            raise TimeoutError
        body = {"choices": [{"message": {"content": self.content}}]}
        return io.BytesIO(json.dumps(body).encode())


def test_model_validates_and_sends_only_bounded_publication_data(tmp_path):
    from gleanerd.model import ModelClient, ModelSettings, ModelSource

    result = {"decision": "repeat", "story_id": "S1", "publication_ids": [1, 2]}
    endpoint = _Endpoint(json.dumps(result))
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "test-model"), opener=endpoint
    )

    decision = client.compare(
        ModelSource(1, "Строка " * 3000, "local"),
        {"story1": ModelSource(2, "Evidence", "local")},
    )

    assert decision.label == "repeat" and decision.story_id == "story1"
    ((request, timeout),) = endpoint.requests
    assert request.full_url == "http://127.0.0.1:8080/v1/chat/completions"
    assert timeout == 20
    content = json.loads(json.loads(request.data)["messages"][1]["content"])
    assert 0 < len(content["incoming"]["text"]) <= 3000
    assert content["candidates"][0]["story_id"] == "S1"


@pytest.mark.parametrize(
    "reply",
    [
        "not JSON",
        '{"decision":"invented","story_id":null,"publication_ids":[1]}',
        '{"decision":"repeat","story_id":"invented","publication_ids":[1,2]}',
        '{"decision":"repeat","story_id":"S1","publication_ids":[1,999]}',
        '{"decision":"repeat","story_id":"S1","publication_ids":[1]}',
    ],
)
def test_malformed_model_decisions_are_rejected(reply):
    from gleanerd.model import (
        ModelClient,
        ModelResponseError,
        ModelSettings,
        ModelSource,
    )

    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "test-model"), opener=_Endpoint(reply)
    )
    with pytest.raises(ModelResponseError):
        client.compare(
            ModelSource(1, "Incoming", "local"),
            {"story1": ModelSource(2, "Evidence", "local")},
        )


def test_remote_endpoint_never_receives_local_only_evidence():
    from gleanerd.model import ModelClient, ModelPolicyError, ModelSettings, ModelSource

    endpoint = _Endpoint()
    client = ModelClient(
        ModelSettings("https://remote.example/v1", "test-model"), opener=endpoint
    )

    with pytest.raises(ModelPolicyError):
        client.compare(
            ModelSource(1, "External allowed", "external"),
            {"story1": ModelSource(2, "Local only", "local")},
        )
    assert endpoint.requests == []


def test_timeout_leaves_publication_pending_for_retry(tmp_path):
    from gleanerd.model import ModelClient, ModelSettings, ModelTimeout
    from gleanerd.processing.comparison import compare_publication

    config = Config(sources={"source": {"processing": "local"}})
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("source", "rss", "https://news.example.org/feed.xml"))
        now = datetime.now(UTC)
        save_publication(db, Publication("source", "1", "Source text", now))
        (item,) = pending_publications(db, limit=1)
        client = ModelClient(
            ModelSettings("http://127.0.0.1:8080/v1", "fixture"),
            opener=_Endpoint(fail=True),
        )

        with pytest.raises(ModelTimeout):
            compare_publication(db, config, client, item, now=now)
        assert pending_publications(db, limit=1) == [item]


def test_valid_topic_selection_keeps_result_when_reason_is_too_long():
    from gleanerd.model import ModelClient, ModelSettings, ModelSource

    reason = "The publication matches the configured interest. " * 12
    response = {
        "primary_topic": "science",
        "secondary_tags": [],
        "relevance": 1,
        "reason": reason,
    }
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"),
        opener=_Endpoint(json.dumps(response)),
    )

    selection = client.select(
        ModelSource(1, "A new telescope.", "local"), {}, ("science",)
    )

    assert selection.primary_topic == "science"
    assert 0 < len(selection.reason) <= 300 and selection.reason.endswith("…")


def test_comparison_resolves_candidate_alias_to_stored_story():
    from gleanerd.model import ModelClient, ModelSettings, ModelSource

    result = {"decision": "correction", "story_id": "S2", "publication_ids": [1, 3]}
    endpoint = _Endpoint(json.dumps(result))
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "test-model"), opener=endpoint
    )
    decision = client.compare(
        ModelSource(1, "Incoming", "local"),
        {
            "ba917a2107c8405992131b91fb687300": ModelSource(2, "Unrelated", "local"),
            "c1fd780342934df2979ff43c699a9b13": ModelSource(3, "Evidence", "local"),
        },
    )
    assert decision.story_id == "c1fd780342934df2979ff43c699a9b13"
    assert decision.publication_ids == (1, 3)


def test_comparison_sends_shared_text_once_and_keeps_distinct_history():
    from gleanerd.model import ModelClient, ModelSettings, ModelSource

    result = {"decision": "correction", "story_id": "S1", "publication_ids": [1, 2]}
    endpoint = _Endpoint(json.dumps(result))
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    current = ModelSource(2, "The confirmed count is 52.", "local")
    older_revision = ModelSource(2, "The announced count was 25.", "local")
    independent_copy = ModelSource(3, current.text, "local")

    decision = client.compare(
        ModelSource(1, "The count was corrected to 53.", "local"),
        {"story": current},
        current={"story": current},
        shown={"story": [current, older_revision, independent_copy]},
    )

    assert decision.story_id == "story"
    ((request, _),) = endpoint.requests
    messages = json.loads(request.data)["messages"]
    (candidate,) = json.loads(messages[1]["content"])["candidates"]
    assert candidate["publication_id"] == 2
    assert "text" not in candidate
    assert candidate["current"] == {"publication_id": 2, "text": current.text}
    assert candidate["shown"] == [
        {"publication_id": 2, "text": older_revision.text},
        {"publication_id": 3, "text": independent_copy.text},
    ]
