import io
import json
from contextlib import closing
from datetime import UTC, datetime

import pytest

from gleanerd.config import Config
from gleanerd.digest import build_digest_entries
from gleanerd.metrics import observe_cycle
from gleanerd.model import ModelClient, ModelSettings
from gleanerd.preferences import select_stories
from gleanerd.processing.pipeline import process_batch
from gleanerd.publications import Publication
from gleanerd.storage import (
    Source,
    eligible_story_updates,
    open_database,
    save_publication,
    save_source,
)

_NOW = datetime(2026, 12, 11, 12, tzinfo=UTC)
_CONFIG = Config(
    sources={"news": {"processing": "local"}},
    topics={"science": {"terms": ["telescope"]}},
)
_HEADLINE = "AR-117 telescope announcement."
_FIELDS = (
    "- Location: North Ridge",
    "- Aperture: 2 m",
    "- Version: 2.1",
    "- Launch: May",
)


class _ComparisonEndpoint:
    def __init__(self, decision):
        self.decision = decision
        self.comparisons = []
        self.candidates = []
        self.identity_checks = []

    def open(self, request, *, timeout):
        data = json.loads(json.loads(request.data)["messages"][1]["content"])
        if "first" in data:
            self.identity_checks.append((data["first"], data["second"]))
            result = {"same_event": True}
        else:
            incoming = data["incoming"]
            (candidate,) = data["candidates"]
            self.comparisons.append(incoming["text"])
            self.candidates.append(candidate)
            result = {
                "decision": self.decision,
                "story_id": candidate["story_id"],
                "publication_ids": [
                    incoming["publication_id"],
                    candidate["publication_id"],
                ],
            }
        return io.BytesIO(
            json.dumps(
                {"choices": [{"message": {"content": json.dumps(result)}}]}
            ).encode()
        )


def _report(*lines):
    return "\n".join((_HEADLINE, *lines))


def _ingest(db, number, text, client):
    save_publication(
        db,
        Publication(
            "news",
            str(number),
            text,
            _NOW,
            f"https://news.example.org/{number}",
        ),
    )
    assert process_batch(db, _CONFIG, client, now=_NOW, limit=10).processed == 1


def test_reordered_report_fields_attach_all_links_without_model_comparison(tmp_path):
    endpoint = _ComparisonEndpoint("repeat")
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed.xml"))
        with observe_cycle(emit=False) as stages:
            _ingest(db, 1, _report(*_FIELDS), client)
            _ingest(db, 2, _report(*reversed(_FIELDS)), client)
            _ingest(db, 3, _report(*_FIELDS[1:], _FIELDS[0]), client)
        (update,) = eligible_story_updates(db)
        assert update.number == 1

        select_stories(db, _CONFIG, client=None, limit=10)
        (entry,) = build_digest_entries(db, _CONFIG, client=None)
        assert [link.url for link in entry.source_links] == [
            "https://news.example.org/1",
            "https://news.example.org/2",
            "https://news.example.org/3",
        ]

    assert endpoint.comparisons == []
    assert stages["evidenced_repeat"].counts["bypassed"] == 2


@pytest.mark.parametrize(
    ("changed", "decision"),
    [
        (_report(_FIELDS[0], "- Aperture: 3 m", *_FIELDS[2:]), "correction"),
        (_report(*_FIELDS[:2], "- Version: 2.2", _FIELDS[3]), "correction"),
        (_report(*_FIELDS[:3], "- Launch: Not in May"), "correction"),
        (_report(*reversed(_FIELDS), "The telescope also gained a sensor."), "update"),
    ],
    ids=["number", "version", "negation", "commentary"],
)
def test_changed_report_facts_fall_back_to_model_comparison(
    tmp_path, changed, decision
):
    endpoint = _ComparisonEndpoint(decision)
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed.xml"))
        with observe_cycle(emit=False) as stages:
            _ingest(db, 1, _report(*_FIELDS), client)
            _ingest(db, 2, changed, client)
        original, revised = eligible_story_updates(db)
        assert revised.story_id == original.story_id
        assert (revised.number, revised.contribution, revised.excerpt) == (
            2,
            decision,
            changed,
        )

    assert endpoint.comparisons == [changed]
    assert stages["evidenced_repeat"].counts["fallback"] == 1


def test_reordered_old_fields_are_compared_after_a_story_correction(tmp_path):
    endpoint = _ComparisonEndpoint("correction")
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    original = _report(*_FIELDS)
    corrected = _report(_FIELDS[0], "- Aperture: 3 m", *_FIELDS[2:])
    retelling = _report(*reversed(_FIELDS))
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed.xml"))
        _ingest(db, 1, original, client)
        _ingest(db, 2, corrected, client)
        endpoint.decision = "repeat"
        with observe_cycle(emit=False) as stages:
            _ingest(db, 3, retelling, client)
        _, latest = eligible_story_updates(db)
        assert latest.excerpt == corrected

    assert endpoint.comparisons == [corrected, retelling]
    assert endpoint.candidates[-1]["text"] == original
    assert endpoint.candidates[-1]["current"]["text"] == corrected
    assert endpoint.identity_checks == [(original, retelling)]
    assert stages["evidenced_repeat"].counts["fallback"] == 1


def test_reordered_version_heading_requires_identical_remaining_claims(tmp_path):
    endpoint = _ComparisonEndpoint("repeat")
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    with closing(open_database(tmp_path / "db")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed.xml"))
        original = "Astra 6.3\nAR-117 telescope announcement. Launch in May."
        retelling = "6.3 Astra\nAR-117 telescope announcement. Launch in May."
        for i, text in enumerate((original, retelling)):
            save_publication(db, Publication("news", str(i), text, _NOW))
        assert process_batch(db, _CONFIG, client, now=_NOW, limit=10).processed == 2
        assert endpoint.comparisons == []
        changed = retelling.replace("May", "June")
        _ingest(db, 3, changed, client)
        assert endpoint.comparisons == [changed]


def test_shortened_excerpt_cannot_hide_a_later_conflicting_claim(tmp_path):
    endpoint = _ComparisonEndpoint("correction")
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    with closing(open_database(tmp_path / "db")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed.xml"))
        fields = (*_FIELDS, "- Archive: " + "x" * 1200)
        _ingest(db, 1, _report(*fields), client)
        changed = _report(*reversed(fields), "- Launch: Cancelled")
        _ingest(db, 2, changed, client)
        assert endpoint.comparisons == [changed]


def test_disabled_and_ambiguous_sources_do_not_bridge_two_stories(tmp_path):
    from dataclasses import replace

    from gleanerd.storage import Story, pending_publications, save_processing_result

    config = replace(
        _CONFIG, sources={**_CONFIG.sources, "blocked": {"processing": "disabled"}}
    )
    with closing(open_database(tmp_path / "db")) as db:
        for source in ("news", "blocked"):
            save_source(db, Source(source, "rss", f"https://example.org/{source}"))
        for index, text in enumerate(
            (_report(*_FIELDS), _report(*_FIELDS[1:], _FIELDS[0]))
        ):
            save_publication(db, Publication("news", str(index), text, _NOW))
            (item,) = pending_publications(db, limit=1)
            assert save_processing_result(
                db,
                item,
                Story(str(index), text, "", 0, 1),
                contribution="original",
                record_update=True,
            )

        class Reject:
            def open(self, request, *, timeout):
                data = json.loads(json.loads(request.data)["messages"][1]["content"])
                assert len(data["candidates"]) == 2
                raise TimeoutError

        client = ModelClient(
            ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=Reject()
        )
        for source, text in (
            ("blocked", _report(*reversed(_FIELDS))),
            ("news", _report(*_FIELDS[2:], *_FIELDS[:2])),
        ):
            save_publication(db, Publication(source, "3", text, _NOW))
        with observe_cycle(emit=False) as stages:
            result = process_batch(db, config, client, now=_NOW, limit=10)
        assert (result.processed, result.deferred) == (1, 1)
        assert stages["evidenced_repeat"].counts["fallback"] == 1
        assert len(eligible_story_updates(db)) == 3


def test_common_footer_link_cannot_prove_two_unnamed_notices_are_one(tmp_path):
    endpoint = _ComparisonEndpoint("repeat")
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    with closing(open_database(tmp_path / "db")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed.xml"))
        _ingest(
            db,
            1,
            "Daily telescope report\n- Status: Clear\n- News: https://example.org/news",
            client,
        )
        second = (
            "Daily telescope report\n- News: https://example.org/news\n- Status: Clear"
        )
        _ingest(db, 2, second, client)
        assert endpoint.comparisons == [second]


@pytest.mark.parametrize(
    "change", ["- Opinion: An excellent investment", "- Source: Another laboratory"]
)
def test_distinct_interpretation_or_attribution_is_not_silently_merged(
    tmp_path, change
):
    class OpinionEndpoint:
        def open(self, request, *, timeout):
            data = json.loads(json.loads(request.data)["messages"][1]["content"])
            result = {
                "decision": "opinion",
                "story_id": None,
                "publication_ids": [data["incoming"]["publication_id"]],
            }
            return io.BytesIO(
                json.dumps(
                    {"choices": [{"message": {"content": json.dumps(result)}}]}
                ).encode()
            )

    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=OpinionEndpoint()
    )
    with closing(open_database(tmp_path / "db")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed.xml"))
        _ingest(db, 1, _report(*_FIELDS, "- Source: Observatory"), client)
        _ingest(db, 2, _report(*reversed(_FIELDS), change), client)
        first, second = eligible_story_updates(db)
        assert first.story_id != second.story_id
        assert second.contribution == "opinion"
