import io
import json
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from gleanerd.config import Config
from gleanerd.metrics import observe_cycle
from gleanerd.model import (
    ModelClient,
    ModelPolicyError,
    ModelResponseError,
    ModelSettings,
    ModelSource,
    observe_model,
)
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


_SETTINGS = ModelSettings("http://127.0.0.1:8080/v1", "fixture")


_INCOMING = ModelSource(900, "The train service resumed.", "local")


_CANDIDATES = {"rail": ModelSource(800, "The train service stopped.", "local")}


_UPDATE = {"decision": "update", "story_id": "S1", "publication_ids": [1, 2]}


_SELECTION = {
    "primary_topic": "rail",
    "secondary_tags": [],
    "relevance": 1,
    "reason": "Train schedules changed.",
}


class _Endpoint_failure_details:
    def __init__(self, value):
        self.value = value
        self.requests = []

    def open(self, request, *, timeout):
        payload = json.loads(request.data)
        self.requests.append(json.loads(payload["messages"][1]["content"]))
        body = {"choices": [{"message": {"content": json.dumps(self.value)}}]}
        return io.BytesIO(json.dumps(body).encode())


def test_publication_aliases_round_trip():
    endpoint = _Endpoint_failure_details(_UPDATE)
    client = ModelClient(replace(_SETTINGS, publication_aliases=True), opener=endpoint)
    result = client.compare(_INCOMING, _CANDIDATES)

    (payload,) = endpoint.requests
    assert payload["incoming"]["publication_id"] == 1
    assert payload["candidates"][0]["publication_id"] == 2
    assert result.publication_ids == (900, 800)
    assert result.story_id == "rail"


def test_publication_aliases_do_not_accept_database_ids():
    endpoint = _Endpoint_failure_details({**_UPDATE, "publication_ids": [900, 800]})
    client = ModelClient(replace(_SETTINGS, publication_aliases=True), opener=endpoint)
    with pytest.raises(ModelResponseError):
        client.compare(_INCOMING, _CANDIDATES)
    assert len(endpoint.requests) == 1


@pytest.mark.parametrize(
    ("story", "ids", "key"),
    [
        ("S2", [900, 800], "invalid_story"),
        ("S1", [901, 800], "invalid_incoming"),
        ("S1", [900, 801], "invalid_support"),
        ("S1", [900, 800, 800], "invalid_id_set"),
    ],
)
def test_comparison_reference_failures(story, ids, key):
    endpoint = _Endpoint_failure_details(
        {**_UPDATE, "story_id": story, "publication_ids": ids}
    )
    client = ModelClient(_SETTINGS, opener=endpoint)
    with (
        observe_cycle(emit=False) as stages,
        pytest.raises(ModelResponseError),
        observe_model("model_comparison"),
    ):
        client.compare(_INCOMING, _CANDIDATES)
    stage = stages["model_comparison"]
    assert stage.details[key] == 1
    assert stage.counts["invalid_response_invalid_reference"] == 1
    assert len(endpoint.requests) == 1


@pytest.mark.parametrize(
    ("value", "key"),
    [
        ([], "invalid_shape"),
        ({**_SELECTION, "primary_topic": "foreign"}, "invalid_topic"),
        ({**_SELECTION, "secondary_tags": ["rail"]}, "invalid_tags"),
        ({**_SELECTION, "relevance": True}, "invalid_relevance"),
        ({**_SELECTION, "reason": "  "}, "invalid_reason"),
    ],
)
def test_selection_failures(value, key):
    endpoint = _Endpoint_failure_details(value)
    client = ModelClient(_SETTINGS, opener=endpoint)
    with (
        observe_cycle(emit=False) as stages,
        pytest.raises(ModelResponseError),
        observe_model("model_selection"),
    ):
        client.select(_INCOMING, {}, ("rail",))
    assert stages["model_selection"].details[key] == 1
    assert len(endpoint.requests) == 1


class _Endpoint_indexed_excerpts:
    def __init__(self, reply):
        self.reply = reply
        self.requests = []

    def open(self, request, *, timeout):
        messages = json.loads(request.data)["messages"]
        self.requests.append(json.loads(messages[1]["content"]))
        body = {"choices": [{"message": {"content": json.dumps(self.reply)}}]}
        return io.BytesIO(json.dumps(body).encode())


@pytest.mark.parametrize(
    "sentences",
    [
        ["Survey complete.", "The count was revised.", "It reached 52, not 25."],
        ["Обзор завершён.", "Число объектов уточнили.", "Их 52, а не 25."],
    ],
)
def test_selected_range_copies_original_words_inclusively(sentences):
    endpoint = _Endpoint_indexed_excerpts({"publication_id": 41, "start": 2, "end": 3})
    source = ModelSource(41, "\n  ".join(sentences), "local")
    with observe_cycle(emit=False) as stages:
        text = ModelClient(_SETTINGS, opener=endpoint).select_excerpt(source, sentences)
    assert text == " ".join(sentences[1:])
    assert stages["model_excerpt"].counts["requests"] == 1
    assert endpoint.requests == [
        {
            "publication_id": 41,
            "sentences": {str(i): s for i, s in enumerate(sentences, 1)},
        }
    ]


@pytest.mark.parametrize(
    "override",
    [
        {"publication_id": 2},
        {"publication_id": True},
        {"publication_id": 1.0},
        {"start": False},
        {"start": True},
        {"end": True},
        {"start": "1"},
        {"end": 2.0},
        {"start": 2, "end": 1},
        {"start": 0},
        {"end": 3},
        {"text": "An invented claim."},
    ],
)
def test_invalid_range_or_reference_is_rejected(override):
    endpoint = _Endpoint_indexed_excerpts(
        {"publication_id": 1, "start": 1, "end": 1, **override}
    )
    source = ModelSource(1, "A report. A correction.", "local")
    with pytest.raises(ModelResponseError):
        ModelClient(_SETTINGS, opener=endpoint).select_excerpt(
            source, ["A report.", "A correction."]
        )
    assert len(endpoint.requests) == 1


@pytest.mark.parametrize("size", [280, 281])
def test_range_length_includes_the_separator(size):
    sentences = ["А" * 138 + ".", "Б" * (size - 141) + "."]
    source = ModelSource(1, " ".join(sentences), "local")
    endpoint = _Endpoint_indexed_excerpts({"publication_id": 1, "start": 1, "end": 2})
    client = ModelClient(_SETTINGS, opener=endpoint)
    if size == 280:
        assert client.select_excerpt(source, sentences) == source.text
    else:
        with pytest.raises(ModelResponseError):
            client.select_excerpt(source, sentences)


@pytest.mark.parametrize(
    "sentences",
    [
        ["A report.", "A conclusion."],
        ["A report.", "A fabricated correction."],
        ["A correction.", "A report."],
        [],
    ],
)
def test_unverified_sentence_lists_are_never_sent(sentences):
    source = ModelSource(1, "A report. A correction. A conclusion.", "local")
    endpoint = _Endpoint_indexed_excerpts({"publication_id": 1, "start": 1, "end": 2})
    with pytest.raises(ModelResponseError):
        ModelClient(_SETTINGS, opener=endpoint).select_excerpt(source, sentences)
    assert not endpoint.requests


def test_disabled_source_never_reaches_the_model():
    endpoint = _Endpoint_indexed_excerpts({"publication_id": 1, "start": 1, "end": 1})
    source = ModelSource(1, "Private report.", "disabled")
    with pytest.raises(ModelPolicyError):
        ModelClient(_SETTINGS, opener=endpoint).select_excerpt(source, [source.text])
    assert not endpoint.requests


@pytest.mark.parametrize(
    ("sentences", "expected_start"),
    [
        (["Maple shipped a desktop app.", "It works offline."], 0),
        (["Вышла новая версия.", "Она работает без сети."], 0),
        (
            [
                "Test recordings only.",
                "It excludes packages.",
                "Keep those recordings.",
            ],
            0,
        ),
        (["Обновлены планшеты.", "Для этих устройств продлили поддержку."], 0),
        (["The service is closing.", "It denied reports of a shutdown."], 1),
        (["Сервис закрывается.", "Она опровергла слухи о закрытии."], 1),
        (["The delay is an hour.", "Correction: it is five minutes."], 1),
        (["X" * 270 + ".", "It works offline."], 1),
        (["Old news.", "A new application shipped."], 1),
    ],
)
def test_indexed_context_preserves_the_selected_fact(sentences, expected_start):
    n = len(sentences)
    endpoint = _Endpoint_indexed_excerpts({"publication_id": 41, "start": n, "end": n})
    source = ModelSource(41, " ".join(sentences), "local")
    result = ModelClient(_SETTINGS, opener=endpoint).select_excerpt(source, sentences)
    assert result == " ".join(sentences[expected_start:])
    assert len(endpoint.requests) == 1
