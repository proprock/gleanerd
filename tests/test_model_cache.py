"""The development model cache answers repeated requests without the model."""

import io
import json
import runpy
from contextlib import contextmanager
from pathlib import Path

import pytest

from gleanerd.model import ModelClient, ModelSettings

with_cache = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "scripts/model_cache.py")
)["with_cache"]


class _Endpoint:
    def __init__(self):
        self.calls = 0
        self.fail = False

    @contextmanager
    def open(self, request, *, timeout):
        self.calls += 1
        if self.fail:
            raise TimeoutError
        reply = {"same_event": json.loads(request.data)["messages"][1]["content"]}
        yield io.BytesIO(
            json.dumps(
                {"choices": [{"message": {"content": json.dumps(reply)}}]}
            ).encode()
        )


def _client(endpoint):
    return ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )


def test_identical_request_is_answered_from_the_cache(tmp_path):
    endpoint = _Endpoint()
    client = _client(endpoint)
    cache = with_cache(client, tmp_path / "cache.sqlite3")

    first = client._complete("model_comparison", "Compare.", {"x": 1})
    again = client._complete("model_comparison", "Compare.", {"x": 1})
    other = client._complete("model_comparison", "Compare.", {"x": 2})

    assert first == again != other
    assert endpoint.calls == 2
    assert cache.stats() == {"model_cache_hits": 1, "model_cache_misses": 2}


def test_timeout_is_not_cached(tmp_path):
    from gleanerd.model import ModelTimeout

    endpoint = _Endpoint()
    client = _client(endpoint)
    with_cache(client, tmp_path / "cache.sqlite3")
    endpoint.fail = True
    with pytest.raises(ModelTimeout):
        client._complete("model_comparison", "Compare.", {"x": 1})
    endpoint.fail = False

    assert client._complete("model_comparison", "Compare.", {"x": 1})
    assert endpoint.calls == 2
