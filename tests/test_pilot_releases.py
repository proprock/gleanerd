import io
import json
import runpy
from pathlib import Path

import pytest

from gleanerd.config import ComparisonSettings, Config
from gleanerd.model import ModelClient, ModelSettings


@pytest.fixture
def pilot():
    return runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "scripts/evaluate-pilot.py")
    )


def test_releases_extend_the_unchanged_stream_baseline(pilot):
    load = pilot["_load_fixture"]
    baseline = load("baseline")["publications"]
    releases = load("releases")["publications"]
    assert len(baseline) == 30
    assert len(releases) == 9
    combined = load()["publications"]
    assert combined == baseline + releases
    assert len({item["id"] for item in combined}) == 39


def test_release_labels_preserve_version_variants_and_only_one_forward(pilot):
    rows = pilot["_load_fixture"]("releases")["publications"]
    engine, astra = rows[:3], rows[3:]
    assert all(item["language"] == "ru" for item in rows)
    for group, event in ((engine, "unreal-engine-5-9"), (astra, "astra-6-3")):
        assert {item["event"] for item in group} == {event}
        assert [item["role"] for item in group] == ["original"] + ["repeat"] * (
            len(group) - 1
        )
    assert "5.9" not in engine[1]["text"]
    assert all("6.3 Astra" in item["text"] for item in astra[:4])
    assert all("Astra 6.3" in item["text"] for item in astra[4:])
    assert not any(item.get("forward_reference") for item in rows[:-1])
    assert astra[-1]["forward_reference"] == astra[-2]["link"]
    assert astra[-1]["text"] == astra[-2]["text"]
    assert len({item["text"] for item in rows}) == 8


class _ReleaseEndpoint:
    def open(self, request, *, timeout):
        data = json.loads(json.loads(request.data)["messages"][1]["content"])
        if "incoming" in data:
            incoming = data["incoming"]
            product = (
                "Unreal Engine" if "Unreal Engine" in incoming["text"] else "Astra"
            )
            matches = [
                candidate
                for candidate in data["candidates"]
                if product in (candidate.get("text") or candidate["current"]["text"])
            ]
            ids = [incoming["publication_id"]]
            if matches:
                ids.append(matches[0]["publication_id"])
            reply = {
                "decision": "repeat" if matches else "unrelated",
                "story_id": matches[0]["story_id"] if matches else None,
                "publication_ids": ids,
            }
        elif "profile" in data:
            reply = {
                "primary_topic": "technology",
                "secondary_tags": [],
                "relevance": 1,
                "reason": "Product announcement.",
            }
        else:
            source = data["publication"]
            reply = {
                "text": source["text"],
                "publication_ids": [source["publication_id"]],
            }
        return io.BytesIO(
            json.dumps(
                {"choices": [{"message": {"content": json.dumps(reply)}}]}
            ).encode()
        )


def test_two_candidate_replay_retains_both_releases_and_all_sources(pilot, tmp_path):
    fixture = pilot["_load_fixture"]("releases")
    cases = [pilot["Case"](**item) for item in fixture["publications"]]
    config = Config(
        sources={case.source: {"processing": "local"} for case in cases},
        interests=fixture["interests"],
        topics=fixture["topics"],
        destinations={"technology": -1001234567890},
        comparison=ComparisonSettings(candidate_limit=2),
    )
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=_ReleaseEndpoint()
    )
    result = pilot["_replay"](
        tmp_path / "releases.db", config, client, cases, exact_only=False
    )
    assert result["processed"] == 9
    assert result["deferred"] == 0
    assert not result["metrics"]["redundant_entries"]
    assert not result["metrics"]["incorrect_merges"]
    assert len(result["presented"]) == 2
    for entry, group in zip(result["presented"], (cases[:3], cases[3:]), strict=True):
        assert entry["article"] == group[0].id
        assert entry["version"] == 1
        assert entry["topic"] == "technology"
        links = {case.link for case in group}
        assert len(entry["source_links"]) == len(links) == len(group)
        assert set(entry["source_links"]) == links
        assert (
            set(fixture["stream_expectations"][entry["article"]]["source_links"])
            == links
        )
