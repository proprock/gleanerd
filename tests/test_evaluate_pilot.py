import io
import json
import runpy
from pathlib import Path

import pytest

from gleanerd.config import ComparisonSettings, Config
from gleanerd.model import ModelClient, ModelSettings


@pytest.mark.parametrize(
    ("shortlist", "story", "contribution", "outcome"),
    [
        (["other-story"], "separate-story", "original", "candidate_miss"),
        (["anchor-story"], "separate-story", "unrelated", "comparison_mismatch"),
        (["anchor-story"], "anchor-story", "repeat", "expected"),
    ],
)
def test_grouping_report_separates_shortlist_failures_from_comparison_failures(
    shortlist, story, contribution, outcome
):
    repository = Path(__file__).resolve().parents[1]
    script = runpy.run_path(str(repository / "scripts" / "evaluate-pilot.py"))
    case = script["Case"]
    anchor_link = "https://news.example.org/original"
    repeat_link = "https://news.example.org/retelling"
    cases = [
        case(
            "anchor",
            "launch",
            "en",
            "original",
            True,
            1,
            "The telescope launched.",
            anchor_link,
        ),
        case(
            "retelling",
            "launch",
            "en",
            "repeat",
            True,
            1,
            "The launch took place.",
            repeat_link,
        ),
    ]
    observations = {
        "anchor": {
            "story_id": "anchor-story",
            "contribution": "original",
            "processing_state": "processed",
        },
        "retelling": {
            "story_id": story,
            "contribution": contribution,
            "processing_state": "processed",
        },
    }
    joined = story == "anchor-story"
    first_entry = {
        "article": "anchor",
        "version": 1,
        "source_links": [anchor_link, repeat_link] if joined else [anchor_link],
    }
    preview_versions = [first_entry]
    presented = [{"story_id": "anchor-story", **first_entry}]
    if not joined:
        separate_entry = {
            "article": "retelling",
            "version": 1,
            "source_links": [repeat_link],
        }
        preview_versions.append(separate_entry)
        presented.append({"story_id": story, **separate_entry})
    presented.append(
        {
            "story_id": "other-story",
            "article": "other",
            "version": 1,
            "source_links": [],
        }
    )

    (row,) = script["_grouping_diagnostics"](
        cases, {"retelling": shortlist}, observations, presented
    )
    assert row == {
        "article": "retelling",
        "expected_article": "anchor",
        "expected_contribution": "repeat",
        "candidate_hit": "anchor-story" in shortlist,
        "contribution": contribution,
        "joined_expected_story": joined,
        "outcome": outcome,
        "preview_versions": preview_versions,
    }


def test_retrieval_uses_prior_labels_and_preserves_history(tmp_path):
    from gleanerd.config import Config

    script = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "scripts/evaluate-pilot.py")
    )
    case = script["Case"]
    history = [
        case(
            "earlier",
            "other",
            "en",
            "original",
            False,
            0,
            "Camera XR-235",
            "https://example.org/h",
        )
    ]
    cases = [
        case(
            "first",
            "a",
            "en",
            "original",
            True,
            1,
            "Camera XR-235 launch",
            "https://example.org/1",
        ),
        case(
            "next",
            "a",
            "en",
            "correction",
            True,
            2,
            "XR-235 launch revised",
            "https://example.org/2",
        ),
        case(
            "another",
            "a",
            "ru",
            "repeat",
            True,
            2,
            "Уточнили время",
            "https://example.org/3",
        ),
    ]
    rows = script["_retrieval"](tmp_path / "replay.db", Config(), cases, history)
    assert rows[0]["candidates"] == ["other"]
    assert rows[0]["rank"] is None
    assert rows[1]["rank"] == 1
    assert rows[2]["rank"] is None and rows[2]["expected"] == "a"


def test_dense_replay_excludes_seeded_history_from_model_work_and_totals(tmp_path):
    import io
    import json

    from gleanerd.config import Config
    from gleanerd.model import ModelClient, ModelSettings

    scripts = Path(__file__).resolve().parents[1] / "scripts"
    script = runpy.run_path(str(scripts / "evaluate-pilot.py"))
    previous, workload = runpy.run_path(str(scripts / "dense_cases.py"))["dense_cases"](
        "tuning"
    )
    case = script["Case"]
    config = Config(
        sources={row["source"]: {"processing": "local"} for row in previous + workload},
        topics={
            "technology": {
                "keywords": [
                    "sensor network",
                    "сеть датчиков",
                    "engineering lab",
                    "software update",
                    "обновление программы",
                ]
            }
        },
        destinations={"technology": -1001234567890},
    )

    class Endpoint:
        def open(self, request, *, timeout):
            data = json.loads(json.loads(request.data)["messages"][1]["content"])
            if "incoming" in data:
                reply = {
                    "decision": "unrelated",
                    "story_id": None,
                    "publication_ids": [data["incoming"]["publication_id"]],
                }
            elif "topics" in data:
                reply = {"topic": next(iter(data["topics"])), "reason": "Fixture."}
            else:
                reply = {}
            return io.BytesIO(
                json.dumps(
                    {"choices": [{"message": {"content": json.dumps(reply)}}]}
                ).encode()
            )

    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=Endpoint()
    )
    result = script["_replay"](
        tmp_path / "replay.db",
        config,
        client,
        [case(**item) for item in workload],
        exact_only=False,
        history=[case(**item) for item in previous],
    )
    assert result["processed"] == 100
    assert len(result["observations"]) == 100
    assert len(result["grouping_diagnostics"]) == 40
    assert result["model_calls"]["comparison"] > 0
    assert result["joined_distractors"] == []
    assert result["metrics"]["redundant_entries"]


def test_replay_reports_final_queues_and_stage_costs(tmp_path):
    from gleanerd.config import Config
    from gleanerd.model import ModelClient, ModelSettings

    script = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "scripts/evaluate-pilot.py")
    )
    case = script["Case"](
        "sample",
        "event",
        "en",
        "original",
        False,
        1,
        "Ordinary report.",
        "https://example.org/1",
    )
    model = ModelClient(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
    report = script["_replay"](
        tmp_path / "test.sqlite3", Config(), model, [case], exact_only=True
    )
    assert report["queues"] == {
        "grouping": {"pending": 0, "oldest_s": 0, "retries": 0},
        # No topics are enabled, so the story still awaits selection.
        "selection": {"pending": 1, "oldest_s": 0, "retries": 0},
    }
    assert report["model_stages"] == {}
    assert report["processed_per_hour"] > 0


def test_replay_measures_alias_recovery_without_repeating_preview(tmp_path):
    from gleanerd.config import Config
    from gleanerd.model import (
        ModelClient,
        ModelDecision,
        ModelResponseError,
        ModelSettings,
    )

    script = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "scripts/evaluate-pilot.py")
    )

    class Client(ModelClient):
        calls = 0

        def compare(self, incoming, candidates, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise ModelResponseError("Bad support")
            assert kwargs["publication_aliases"]
            (key,) = candidates
            return ModelDecision("correction", key, (incoming.id, candidates[key].id))

        def choose_topic(self, source, topics):
            return next(iter(topics)), "Fixture topic."

        def _complete(self, stage, instructions, data, **kwargs):
            raise AssertionError("Unexpected model request")

    cases = [
        script["Case"](
            str(i),
            "event",
            "en",
            role,
            True,
            phase,
            f"Station AX-441 has {i} sensors.",
            f"https://example.org/{i}",
        )
        for i, role, phase in ((1, "original", 1), (2, "correction", 2))
    ]
    config = Config(
        sources={"synthetic": {"processing": "local"}},
        topics={"tech": {"keywords": ["station"]}},
        destinations={"tech": -1001234567890},
    )
    model = Client(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
    report = script["_replay"](
        tmp_path / "test.sqlite3",
        config,
        model,
        cases,
        exact_only=False,
        retry_rounds=2,
    )
    assert model.calls == 2
    assert [r["article"] for r in report["presented"]] == ["1", "2"]
    assert report["retry_passes"][0]["pending_before"] == 1
    assert len(report["retry_passes"]) == 1
    assert report["deferred"] == 0


def test_replay_counts_present_but_uninformative_correction_separately():
    script = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "scripts/evaluate-pilot.py")
    )
    case = script["Case"](
        "sample",
        "event",
        "en",
        "correction",
        True,
        2,
        "Survey results. Correction: 12 stations.",
        "https://example.org/1",
        required_excerpt="Correction: 12 stations.",
    )
    observations = {
        "sample": {
            "story_id": "s",
            "processing_state": "processed",
            "criteria_suppressed": 0,
            "topic": "tech",
        }
    }
    shown = [{"article": "sample", "description": "Survey results."}]
    report = script["_summarize"]([case], observations, shown)
    assert report["missed_important_updates"] == []
    assert report["missing_excerpt_evidence"] == ["sample"]
    shown[0]["description"] = "Correction: 12 stations."
    assert (
        script["_summarize"]([case], observations, shown)["missing_excerpt_evidence"]
        == []
    )


def test_replay_counts_criteria_even_when_the_article_is_suppressed(tmp_path):
    from gleanerd.config import Config
    from gleanerd.metrics import count
    from gleanerd.model import ModelClient, ModelSettings

    script = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "scripts/evaluate-pilot.py")
    )

    class Client(ModelClient):
        def _complete(self, stage, instructions, data, **kwargs):
            assert stage == "model_criteria"
            count(stage, requests=1)
            return {"matched": ["promotion"], "uncertain": False}

    case = script["Case"](
        "offer", "sale", "en", "original", False, 1, "Buy now!", "https://example.org/1"
    )
    config = Config(
        sources={"synthetic": {"processing": "local"}},
        criteria_mode="apply",
        criteria={"promotion": "Direct sales pitch."},
        source_criteria={"synthetic": {"promotion": "ignore"}},
    )
    client = Client(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
    report = script["_replay"](
        tmp_path / "test.sqlite3", config, client, [case], exact_only=False
    )
    assert report["model_stages"]["model_criteria"]["counts"]["requests"] == 1
    assert report["model_calls"]["criteria"] == 1
    assert sum(report["model_calls"].values()) == 1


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
        elif "topics" in data:
            reply = {"topic": "technology", "reason": "Product announcement."}
        elif "first" in data:
            return _same_event_reply()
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


def _same_event_reply():
    """Answer the model's same-event check of two reports as one event."""
    return io.BytesIO(
        json.dumps(
            {"choices": [{"message": {"content": json.dumps({"same_event": True})}}]}
        ).encode()
    )
