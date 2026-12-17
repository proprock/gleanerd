import io
import json

import pytest

from gleanerd.metrics import observe_cycle
from gleanerd.model import (
    ModelClient,
    ModelPolicyError,
    ModelResponseError,
    ModelSettings,
    ModelSource,
)

_SETTINGS = ModelSettings("http://127.0.0.1:8080/v1", "fixture")


class _Endpoint:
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
    endpoint = _Endpoint({"publication_id": 41, "start": 2, "end": 3})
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
    endpoint = _Endpoint({"publication_id": 1, "start": 1, "end": 1, **override})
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
    endpoint = _Endpoint({"publication_id": 1, "start": 1, "end": 2})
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
    endpoint = _Endpoint({"publication_id": 1, "start": 1, "end": 2})
    with pytest.raises(ModelResponseError):
        ModelClient(_SETTINGS, opener=endpoint).select_excerpt(source, sentences)
    assert not endpoint.requests


def test_disabled_source_never_reaches_the_model():
    endpoint = _Endpoint({"publication_id": 1, "start": 1, "end": 1})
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
    endpoint = _Endpoint({"publication_id": 41, "start": n, "end": n})
    source = ModelSource(41, " ".join(sentences), "local")
    result = ModelClient(_SETTINGS, opener=endpoint).select_excerpt(source, sentences)
    assert result == " ".join(sentences[expected_start:])
    assert len(endpoint.requests) == 1
