import io
import json
from dataclasses import replace

import pytest

from gleanerd.metrics import observe_cycle
from gleanerd.model import (
    ModelClient,
    ModelResponseError,
    ModelSettings,
    ModelSource,
    observe_model,
)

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


class _Endpoint:
    def __init__(self, value):
        self.value = value
        self.requests = []

    def open(self, request, *, timeout):
        payload = json.loads(request.data)
        self.requests.append(json.loads(payload["messages"][1]["content"]))
        body = {"choices": [{"message": {"content": json.dumps(self.value)}}]}
        return io.BytesIO(json.dumps(body).encode())


def test_publication_aliases_round_trip():
    endpoint = _Endpoint(_UPDATE)
    client = ModelClient(replace(_SETTINGS, publication_aliases=True), opener=endpoint)
    result = client.compare(_INCOMING, _CANDIDATES)

    (payload,) = endpoint.requests
    assert payload["incoming"]["publication_id"] == 1
    assert payload["candidates"][0]["publication_id"] == 2
    assert result.publication_ids == (900, 800)
    assert result.story_id == "rail"


def test_publication_aliases_do_not_accept_database_ids():
    endpoint = _Endpoint({**_UPDATE, "publication_ids": [900, 800]})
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
    endpoint = _Endpoint({**_UPDATE, "story_id": story, "publication_ids": ids})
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
    endpoint = _Endpoint(value)
    client = ModelClient(_SETTINGS, opener=endpoint)
    with (
        observe_cycle(emit=False) as stages,
        pytest.raises(ModelResponseError),
        observe_model("model_selection"),
    ):
        client.select(_INCOMING, {}, ("rail",))
    assert stages["model_selection"].details[key] == 1
    assert len(endpoint.requests) == 1
