import asyncio
import io
import json
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from telethon import events
from telethon.tl.types import (
    Channel,
    ChatPhotoEmpty,
    Message,
    MessageFwdHeader,
    MessageMediaPhoto,
    PeerChannel,
)

from gleanerd import app
from gleanerd.config import Config
from gleanerd.decisions import IGNORE_REASON
from gleanerd.digest import build_digest_entries
from gleanerd.metrics import observe_cycle
from gleanerd.model import ModelClient, ModelSettings
from gleanerd.preferences import select_stories
from gleanerd.processing.pipeline import ProcessingResult, process_batch
from gleanerd.publications import Publication
from gleanerd.sources.telegram import reconcile_history, register_updates
from gleanerd.storage import (
    Source,
    Story,
    eligible_story_updates,
    mark_story_update_shown,
    open_database,
    pending_publications,
    read_history_cursor,
    save_processing_result,
    save_publication,
    save_source,
    store_history_page,
    story_for_publication,
    story_publications,
)

_NOW = datetime(2026, 12, 10, 10, tzinfo=UTC)


class _ReplayEndpoint:
    def __init__(self):
        self.payloads = []

    def open(self, request, *, timeout):
        data = json.loads(json.loads(request.data)["messages"][1]["content"])
        if "first" in data:
            return _same_event_reply()
        self.payloads.append(data)
        incoming = data["incoming"]
        (candidate,) = data["candidates"]
        label = "correction" if "52" in incoming["text"] else "repeat"
        result = {
            "decision": label,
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


def test_replay_preserves_correction_and_only_material_versions_are_eligible(tmp_path):
    from gleanerd.processing.pipeline import process_batch
    from gleanerd.storage import eligible_story_updates, mark_story_update_shown

    endpoint = _ReplayEndpoint()
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    config = Config(sources={"news": {"processing": "local"}})
    items = [
        "Acme reported 25 participants in trial ACME-314.",
        "The ACME-314 trial from Acme included 25 participants.",
        "Acme corrected ACME-314 to 52 participants.",
        "Acme announced it would open an office in Warsaw.",
    ]
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed.xml"))

        def ingest(number):
            save_publication(
                db,
                Publication(
                    "news",
                    str(number),
                    items[number - 1],
                    _NOW,
                    f"https://news.example.org/{number}",
                ),
            )
            process_batch(db, config, client, now=_NOW, limit=10)

        ingest(1)
        (announced,) = eligible_story_updates(db)
        mark_story_update_shown(db, announced.story_id, announced.number, shown_at=_NOW)
        ingest(2)
        assert eligible_story_updates(db) == []
        ingest(3)
        ingest(4)

        correction, separate = eligible_story_updates(db)
        assert correction.story_id == announced.story_id
        assert correction.number == 2 and correction.contribution == "correction"
        assert correction.excerpt == items[2]
        assert correction.publication_id == 3
        assert separate.story_id != announced.story_id and separate.number == 1
        assert (
            db.execute(
                "SELECT COUNT(*) FROM story_sources WHERE story_id = ?",
                (announced.story_id,),
            ).fetchone()[0]
            == 3
        )

    assert len(endpoint.payloads) == 2
    (candidate,) = endpoint.payloads[1]["candidates"]
    assert "25 participants" in candidate["current"]["text"]


def test_exact_repeat_attaches_link_without_inference(tmp_path):
    from gleanerd.processing.pipeline import process_batch
    from gleanerd.storage import eligible_story_updates

    endpoint = _ReplayEndpoint()
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    config = Config(sources={"news": {"processing": "local"}})
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed.xml"))
        for number, body in enumerate(("New telescope", "New\n telescope"), 1):
            save_publication(
                db,
                Publication(
                    "news",
                    str(number),
                    body,
                    _NOW,
                    original_url=f"https://news.example.org/{number}",
                ),
            )
        assert process_batch(db, config, client, now=_NOW, limit=10).processed == 2
        (update,) = eligible_story_updates(db)
        assert (
            db.execute(
                "SELECT COUNT(*) FROM story_sources WHERE story_id = ?",
                (update.story_id,),
            ).fetchone()[0]
            == 2
        )
    assert endpoint.payloads == []


def test_deferred_publication_does_not_starve_new_work_at_batch_limit(tmp_path):
    from gleanerd.processing.pipeline import process_batch

    class TimeoutEndpoint:
        def open(self, request, *, timeout):
            raise TimeoutError

    model = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=TimeoutEndpoint()
    )
    config = Config(sources={"news": {"processing": "local"}})
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed.xml"))
        save_publication(
            db, Publication("news", "1", "Acme reported 25 in ACME-314.", _NOW)
        )
        assert process_batch(db, config, model, now=_NOW, limit=1).processed == 1
        save_publication(
            db, Publication("news", "2", "Acme corrected ACME-314 to 52.", _NOW)
        )
        save_publication(
            db, Publication("news", "3", "An unrelated comet appeared.", _NOW)
        )

        assert process_batch(db, config, model, now=_NOW, limit=1).deferred == 1
        assert process_batch(db, config, model, now=_NOW, limit=1).processed == 1


def test_exact_batch_copy_retains_its_separate_prior_story_for_correction(tmp_path):
    from gleanerd.processing.pipeline import process_batch
    from gleanerd.storage import Story, eligible_story_updates, save_processing_result

    corrected = "Acme reported 52 in ACME-314."

    class CorrectionEndpoint:
        def open(self, request, *, timeout):
            data = json.loads(json.loads(request.data)["messages"][1]["content"])
            prior = data["candidates"][0]
            assert prior["story_id"] == "S1"
            reply = {
                "decision": "correction",
                "story_id": prior["story_id"],
                "publication_ids": sorted(
                    {data["incoming"]["publication_id"], prior["publication_id"]}
                ),
            }
            return io.BytesIO(
                json.dumps(
                    {"choices": [{"message": {"content": json.dumps(reply)}}]}
                ).encode()
            )

    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"),
        opener=CorrectionEndpoint(),
    )
    config = Config(sources={"news": {"processing": "local"}})
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed.xml"))

        def ingest(number, text):
            save_publication(db, Publication("news", str(number), text, _NOW))

        ingest(1, corrected)
        ingest(2, corrected)
        primary_other = pending_publications(db, limit=10)[-1]
        assert save_processing_result(
            db,
            primary_other,
            Story("other", corrected, "", 0, 1),
            contribution="original",
            record_update=True,
        )
        ingest(3, "Acme reported 25 in ACME-314.")
        primary_prior = pending_publications(db, limit=10)[-1]
        assert save_processing_result(
            db,
            primary_prior,
            Story("prior", primary_prior.publication.text, "", 0, 1),
            contribution="original",
            record_update=True,
        )
        ingest(3, corrected)

        assert process_batch(db, config, client, now=_NOW, limit=10).processed == 2
        correction = eligible_story_updates(db)[-1]
        assert correction.story_id == "prior"
        assert correction.contribution == "correction"


def test_edited_story_restarts_comparison_limit_and_retains_prior_version(tmp_path):
    from gleanerd.processing.pipeline import process_batch
    from gleanerd.storage import eligible_story_updates

    class Broken:
        def open(self, request, *, timeout):
            raise TimeoutError

    config = Config(sources={"news": {}})
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=Broken()
    )
    with closing(open_database(tmp_path / "edits.db")) as db:
        save_source(db, Source("news", "rss", "https://example.org"))

        def run():
            return process_batch(db, config, client, now=_NOW, limit=1)

        for n in (1, 2, 3):
            save_publication(
                db, Publication("news", "same", f"Line AX-221 now has {n} stops.", _NOW)
            )
            if n == 1:
                assert run().processed == 1
            else:
                assert run().deferred == 1
                assert run().deferred == 1
        assert run().processed == 1
        old, new = list(eligible_story_updates(db))
        assert old.story_id == new.story_id
        assert new.number == 2 and new.contribution == "comparison_fallback"
        assert "3 stops" in new.excerpt


@pytest.mark.parametrize(
    ("label", "versions", "contribution"),
    [("repeat", 1, "original"), ("correction", 2, "correction")],
)
def test_edit_of_a_storys_only_post_compares_with_its_first_version(
    tmp_path, label, versions, contribution
):
    from gleanerd.processing.pipeline import process_batch
    from gleanerd.storage import eligible_story_updates

    class SelfEndpoint:
        """Names the same post twice: the candidate is its own first version (L119)."""

        def __init__(self):
            self.comparisons = 0

        def open(self, request, *, timeout):
            data = json.loads(json.loads(request.data)["messages"][1]["content"])
            if "first" in data:
                return _same_event_reply()
            self.comparisons += 1
            (candidate,) = data["candidates"]
            incoming = data["incoming"]["publication_id"]
            assert candidate["publication_id"] == incoming
            reply = {
                "decision": label,
                "story_id": candidate["story_id"],
                "publication_ids": [incoming, incoming],
            }
            return io.BytesIO(
                json.dumps(
                    {"choices": [{"message": {"content": json.dumps(reply)}}]}
                ).encode()
            )

    endpoint = SelfEndpoint()
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    config = Config(sources={"news": {"processing": "local"}})
    with closing(open_database(tmp_path / "self.db")) as db:
        save_source(db, Source("news", "rss", "https://example.org"))
        for text in ("Line AX-221 has 3 stops.", "Line AX-221 has 4 stops."):
            save_publication(db, Publication("news", "same", text, _NOW))
            assert process_batch(db, config, client, now=_NOW, limit=1).processed == 1

        assert endpoint.comparisons == 1
        updates = list(eligible_story_updates(db))
        assert len(updates) == versions
        assert updates[-1].contribution == contribution
        (row,) = db.execute("SELECT contribution FROM story_sources")
        assert row[0] == contribution


_NOW_blank_posts = datetime(2026, 12, 10, tzinfo=UTC)


_CONFIG = Config(
    sources={"news": {"processing": "local"}, "other": {"processing": "local"}},
    topics={"science": {"keywords": ["telescope"]}},
    destinations={"science": -1001234567890},
    criteria_mode="apply",
    criteria={"ad": "A commercial promotion."},
    source_criteria={"other": {"ad": "ignore"}},
)


class _NoInference:
    def open(self, request, *, timeout):
        pytest.fail("A blank publication reached inference")


class _TopicClient(ModelClient):
    def choose_topic(self, source, topics):
        assert source.text.strip(), "A blank publication reached topic choice"
        return next(iter(topics)), "Fixture topic."


_CLIENT = _TopicClient(
    ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=_NoInference()
)


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "test.sqlite3"
    with closing(open_database(path)) as db:
        save_source(db, Source("news", "telegram", "1234"))
        save_source(db, Source("other", "telegram", "2345"))
    return path


def _process(db):
    return process_batch(db, _CONFIG, _CLIENT, now=_NOW_blank_posts, limit=20)


def test_blanks_survive_restart_and_caption_reopens_once(database):
    empty = Publication("news", "1", " \n\t", _NOW_blank_posts)
    with closing(open_database(database)) as db:
        store_history_page(
            db,
            "news",
            previous=None,
            covered_through=2,
            publications=[empty, Publication("other", "2", "", _NOW_blank_posts)],
        )
        assert _process(db).processed == 2
        assert read_history_cursor(db, "news") == 2
        assert not eligible_story_updates(db)
    with closing(open_database(database)) as db:
        assert not save_publication(db, empty)
        assert _process(db).processed == 0
        assert (
            db.execute(
                "SELECT COUNT(*) FROM publications WHERE skip_reason='no_text'"
            ).fetchone()[0]
            == 2
        )
        save_publication(
            db, Publication("news", "1", "Telescope found", _NOW_blank_posts)
        )
        assert _process(db).processed == 1
        assert _process(db).processed == 0
        assert len(eligible_story_updates(db)) == 1
        assert (
            db.execute(
                "SELECT skip_reason FROM publications WHERE source_id='news'"
            ).fetchone()[0]
            is None
        )


@pytest.mark.parametrize("reverse", [False, True])
def test_forward_without_caption_keeps_attribution_without_a_story(database, reverse):
    original = Publication(
        "news", "1", "Telescope found", _NOW_blank_posts, "https://t.me/news/1"
    )
    forward = Publication(
        "other",
        "2",
        "",
        _NOW_blank_posts,
        "https://t.me/other/2",
        forward_reference="https://t.me/c/1234/1",
    )
    with closing(open_database(database)) as db:
        for post in [forward, original] if reverse else [original, forward]:
            save_publication(db, post)
            _process(db)
        assert select_stories(db, _CONFIG, client=None, limit=5) == 1
        (entry,) = build_digest_entries(db, _CONFIG, client=None)
        assert [link.url for link in entry.source_links] == [
            original.original_url,
            forward.original_url,
        ]
        assert entry.source_links[1].contribution == "forward"


def test_removed_caption_keeps_shown_version(database):
    with closing(open_database(database)) as db:
        save_publication(
            db, Publication("news", "1", "Telescope found", _NOW_blank_posts)
        )
        _process(db)
        (update,) = eligible_story_updates(db)
        mark_story_update_shown(db, update.story_id, 1, shown_at=_NOW_blank_posts)
        assert not save_publication(db, Publication("news", "1", "", _NOW_blank_posts))
        assert _process(db).processed == 0
        assert not eligible_story_updates(db)
        assert (
            db.execute(
                "SELECT COUNT(*) FROM story_updates WHERE shown_at IS NOT NULL"
            ).fetchone()[0]
            == 1
        )
        assert tuple(
            db.execute("SELECT text, revision FROM publications").fetchone()
        ) == ("Telescope found", 1)


def test_legacy_empty_story_does_not_consume_a_selection_slot(database):
    with closing(open_database(database)) as db:
        save_publication(db, Publication("other", "1", "", _NOW_blank_posts))
        (item,) = pending_publications(db, limit=1)
        save_processing_result(
            db,
            item,
            Story("old", "", "", 0, 1),
            contribution="original",
            record_update=True,
        )
        save_publication(
            db, Publication("news", "2", "Telescope found", _NOW_blank_posts)
        )
        _process(db)
        assert select_stories(db, _CONFIG, client=_CLIENT, limit=1) == 1
        assert select_stories(db, _CONFIG, client=_CLIENT, limit=1) == 0


def test_caption_added_to_a_legacy_blank_has_no_empty_comparison_target(database):
    with closing(open_database(database)) as db:
        save_publication(db, Publication("news", "1", "", _NOW_blank_posts))
        (item,) = pending_publications(db, limit=1)
        save_processing_result(
            db,
            item,
            Story("old", "", "", 0, 1),
            contribution="original",
            record_update=True,
        )
        save_publication(
            db, Publication("news", "1", "Telescope found", _NOW_blank_posts)
        )
        assert _process(db).processed == 1
        assert select_stories(db, _CONFIG, client=None, limit=1) == 1
        (entry,) = build_digest_entries(db, _CONFIG, client=None)
        assert entry.description == "Telescope found"


_NOW_retry_limit = datetime(2026, 12, 12, 10, tzinfo=UTC)


_CONFIG_retry_limit = Config(sources={"news": {"processing": "local"}})


_SETTINGS = ModelSettings("http://127.0.0.1:8080/v1", "fixture")


class _Endpoint:
    def __init__(self, mode):
        self.mode = mode
        self.calls = 0

    def open(self, request, *, timeout):
        self.calls += 1
        if self.mode == "timeout":
            raise TimeoutError
        if self.mode == "unavailable":
            raise OSError
        data = json.loads(json.loads(request.data)["messages"][1]["content"])
        if "first" in data:
            return _same_event_reply()
        (candidate,) = data["candidates"]
        reply = {
            "decision": "repeat",
            "story_id": candidate["story_id"],
            "publication_ids": [
                data["incoming"]["publication_id"],
                999 if self.mode == "invalid" else candidate["publication_id"],
            ],
        }
        return io.BytesIO(
            json.dumps(
                {"choices": [{"message": {"content": json.dumps(reply)}}]}
            ).encode()
        )


def _cycle(path, endpoint):
    with closing(open_database(path)) as db:
        return process_batch(
            db,
            _CONFIG_retry_limit,
            ModelClient(_SETTINGS, opener=endpoint),
            now=_NOW_retry_limit,
            limit=1,
        )


@pytest.fixture
def queued(tmp_path):
    path = tmp_path / "test.sqlite3"
    with closing(open_database(path)) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed.xml"))
        save_publication(
            db,
            Publication(
                "news", "original", "ACME-314 entered service.", _NOW_retry_limit
            ),
        )
        save_publication(
            db,
            Publication(
                "news", "copy", "Service began for ACME-314.", _NOW_retry_limit
            ),
        )
    assert _cycle(path, _Endpoint("valid")) == ProcessingResult(processed=1)
    return path


@pytest.mark.parametrize("failure", ["invalid", "timeout"])
def test_third_comparison_failure_creates_one_reviewable_story(queued, failure):
    endpoint = _Endpoint(failure)
    for _ in range(2):
        assert _cycle(queued, endpoint) == ProcessingResult(deferred=1)
    assert _cycle(queued, endpoint) == ProcessingResult(processed=1)
    assert _cycle(queued, endpoint) == ProcessingResult()
    assert endpoint.calls == 3
    with closing(open_database(queued)) as db:
        original, fallback = eligible_story_updates(db)
        assert original.story_id != fallback.story_id
        assert fallback.contribution == "comparison_fallback"
        (decision,) = db.execute(
            "SELECT contribution FROM current_decisions WHERE publication_id=?",
            (fallback.publication_id,),
        )
        assert decision["contribution"] == "comparison_fallback"


def test_unavailable_endpoint_leaves_work_pending_until_valid_reply(queued):
    endpoint = _Endpoint("unavailable")
    for _ in range(4):
        assert _cycle(queued, endpoint) == ProcessingResult(deferred=1)
    with closing(open_database(queued)) as db:
        (copy,) = pending_publications(db, limit=2)
        assert len(eligible_story_updates(db)) == 1
    endpoint.mode = "valid"
    assert _cycle(queued, endpoint) == ProcessingResult(processed=1)
    assert _cycle(queued, endpoint) == ProcessingResult()
    # Four failed attempts, then the comparison and its same-event checks
    # in both report orders (the first report is the shorter one).
    assert endpoint.calls == 7
    with closing(open_database(queued)) as db:
        (original,) = eligible_story_updates(db)
        (link,) = db.execute(
            "SELECT story_id, contribution FROM story_sources WHERE publication_id=?",
            (copy.id,),
        )
        assert tuple(link) == (original.story_id, "repeat")
        assert (
            db.execute(
                "SELECT COUNT(*) FROM decision_log WHERE publication_id=? AND outcome='duplicate'",
                (copy.id,),
            ).fetchone()[0]
            == 1
        )


def test_retry_aliases_are_local_and_mapped_to_the_correct_story(queued):
    class Inspect(_Endpoint):
        def open(self, request, *, timeout):
            data = json.loads(json.loads(request.data)["messages"][1]["content"])
            if "first" in data:
                return _same_event_reply()
            assert data["incoming"]["publication_id"] == 1
            assert data["candidates"][0]["publication_id"] == 2
            return super().open(request, timeout=timeout)

    assert _cycle(queued, _Endpoint("invalid")) == ProcessingResult(deferred=1)
    assert _cycle(queued, Inspect("valid")) == ProcessingResult(processed=1)
    with closing(open_database(queued)) as db:
        assert (
            db.execute("select count(distinct story_id) from story_sources").fetchone()[
                0
            ]
            == 1
        )
        assert (
            db.execute(
                "select count(*) from decision_log where outcome='duplicate'"
            ).fetchone()[0]
            == 1
        )


def test_current_review_explains_deferred_comparison_without_raw_response(
    queued, capsys
):
    from gleanerd.decisions import print_decisions

    assert _cycle(queued, _Endpoint("invalid")) == ProcessingResult(deferred=1)
    with closing(open_database(queued)) as db:
        print_decisions(db, limit=1, publication_id=2, outcome="pending", history=False)
    record = json.loads(capsys.readouterr().out)
    assert record["comparison_failures"] == 1
    assert record["last_comparison_error"] == "invalid_reference"


_NOW_evidenced_repeats = datetime(2026, 12, 11, 12, tzinfo=UTC)


_CONFIG_evidenced_repeats = Config(
    sources={"news": {"processing": "local"}},
    topics={"science": {"keywords": ["telescope"]}},
)


_HEADLINE = "AR-117 telescope announcement."


_FIELDS = (
    "- Location: North Ridge",
    "- Aperture: 2 m",
    "- Version: 2.1",
    "- Launch: May",
)


class _ComparisonEndpoint:
    def __init__(self, decision, *, same_event=True):
        self.decision = decision
        self.same_event = same_event
        self.comparisons = []
        self.candidates = []
        self.identity_checks = []

    def open(self, request, *, timeout):
        data = json.loads(json.loads(request.data)["messages"][1]["content"])
        if "first" in data:
            pair = (data["first"], data["second"])
            self.identity_checks.append(pair)
            same = self.same_event
            result = {"same_event": same(*pair) if callable(same) else same}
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
            _NOW_evidenced_repeats,
            f"https://news.example.org/{number}",
        ),
    )
    assert (
        process_batch(
            db, _CONFIG_evidenced_repeats, client, now=_NOW_evidenced_repeats, limit=10
        ).processed
        == 1
    )


def test_reordered_report_fields_attach_all_links_without_model_comparison(tmp_path):
    endpoint = _ComparisonEndpoint("repeat")
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed.xml"))
        _ingest(db, 1, _report(*_FIELDS), client)
        _ingest(db, 2, _report(*reversed(_FIELDS)), client)
        _ingest(db, 3, _report(*_FIELDS[1:], _FIELDS[0]), client)
        (update,) = eligible_story_updates(db)
        assert update.number == 1

        select_stories(db, _CONFIG_evidenced_repeats, client=None, limit=10)
        (entry,) = build_digest_entries(db, _CONFIG_evidenced_repeats, client=None)
        assert [link.url for link in entry.source_links] == [
            "https://news.example.org/1",
            "https://news.example.org/2",
            "https://news.example.org/3",
        ]

    assert endpoint.comparisons == []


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


def test_first_version_match_starts_a_new_story_when_events_differ(tmp_path):
    endpoint = _ComparisonEndpoint("repeat", same_event=False)
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    original = _report(*_FIELDS)
    other = "AR-117 telescope team publishes an essay on observatory funding."
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed.xml"))
        _ingest(db, 1, original, client)
        _ingest(db, 2, other, client)
        first, second = eligible_story_updates(db)
        assert first.story_id != second.story_id

    assert endpoint.comparisons == [other]
    assert endpoint.identity_checks == [(original, other)]


def test_match_is_audited_once_when_the_first_report_is_not_shorter(tmp_path):
    original = _report(*_FIELDS)
    other = "AR-117 telescope team publishes an essay on observatory funding."
    assert len(original) >= len(other)
    endpoint = _ComparisonEndpoint(
        "repeat", same_event=lambda first, second: first == original
    )
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed.xml"))
        _ingest(db, 1, original, client)
        _ingest(db, 2, other, client)
        (story,) = db.execute("SELECT count(DISTINCT story_id) FROM story_sources")
        assert story[0] == 1

    assert endpoint.identity_checks == [(original, other)]


def test_match_with_a_shorter_first_report_must_agree_in_both_orders(tmp_path):
    opinion = "New milestone: AR-117 is better than before."
    release = _report(*_FIELDS)
    assert len(opinion) < len(release)
    endpoint = _ComparisonEndpoint(
        "repeat", same_event=lambda first, second: first == opinion
    )
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://news.example.org/feed.xml"))
        _ingest(db, 1, opinion, client)
        _ingest(db, 2, release, client)
        first, second = eligible_story_updates(db)
        assert first.story_id != second.story_id

    assert endpoint.identity_checks == [(opinion, release), (release, opinion)]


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
        _ingest(db, 3, retelling, client)
        _, latest = eligible_story_updates(db)
        assert latest.excerpt == corrected

    assert endpoint.comparisons == [corrected, retelling]
    assert endpoint.candidates[-1]["text"] == original
    assert endpoint.candidates[-1]["current"]["text"] == corrected
    assert endpoint.identity_checks == [
        (original, corrected),
        (original, retelling),
    ]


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
            save_publication(
                db, Publication("news", str(i), text, _NOW_evidenced_repeats)
            )
        assert (
            process_batch(
                db,
                _CONFIG_evidenced_repeats,
                client,
                now=_NOW_evidenced_repeats,
                limit=10,
            ).processed
            == 2
        )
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
        _CONFIG_evidenced_repeats,
        sources={
            **_CONFIG_evidenced_repeats.sources,
            "blocked": {"processing": "disabled"},
        },
    )
    with closing(open_database(tmp_path / "db")) as db:
        for source in ("news", "blocked"):
            save_source(db, Source(source, "rss", f"https://example.org/{source}"))
        for index, text in enumerate(
            (_report(*_FIELDS), _report(*_FIELDS[1:], _FIELDS[0]))
        ):
            save_publication(
                db, Publication("news", str(index), text, _NOW_evidenced_repeats)
            )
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
            save_publication(db, Publication(source, "3", text, _NOW_evidenced_repeats))
        result = process_batch(db, config, client, now=_NOW_evidenced_repeats, limit=10)
        assert (result.processed, result.deferred) == (1, 1)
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


_NOW_criteria_application = datetime(2026, 12, 11, 12, tzinfo=UTC)


_DESTINATION = -1000000001234


_CONFIG_criteria_application = Config(
    sources={
        source: {"processing": "local"} for source in ("news", "filtered", "featured")
    },
    topics={"science": {"keywords": ["telescope"]}},
    destinations={"science": _DESTINATION},
    criteria={"promoted": "The reader follows this feature.", "filter": "A promotion."},
    source_criteria={
        "filtered": {"filter": "ignore"},
        "featured": {"promoted": "highlight"},
    },
    criteria_mode="apply",
)


class _Endpoint_criteria_application:
    def __init__(self, expected_candidates=1, label="correction"):
        self.expected_candidates = expected_candidates
        self.label = label
        self.comparisons = []

    def open(self, request, *, timeout):
        messages = json.loads(request.data)["messages"]
        data = json.loads(messages[1]["content"])
        if "criteria" in data:
            reply = {"matched": list(data["criteria"]), "uncertain": False}
        elif "candidates" in data:
            incoming = data["incoming"]
            assert len(data["candidates"]) == self.expected_candidates
            candidate = data["candidates"][0]
            self.comparisons.append(incoming["text"])
            assert candidate["story_id"] == "S1"
            if self.label == "unrelated":
                reply = {
                    "decision": "unrelated",
                    "story_id": None,
                    "publication_ids": [incoming["publication_id"]],
                }
                content = json.dumps(reply)
                return io.BytesIO(
                    json.dumps(
                        {"choices": [{"message": {"content": content}}]}
                    ).encode()
                )
            reply = {
                "decision": self.label,
                "story_id": "S1",
                "publication_ids": [
                    incoming["publication_id"],
                    candidate["publication_id"],
                ],
            }
        elif "first" in data:
            return _same_event_reply()
        elif "topics" in data:
            reply = {"topic": next(iter(data["topics"])), "reason": "Fixture topic."}
        else:
            publication = data["publication"]
            reply = {
                "text": publication["text"],
                "publication_ids": [publication["publication_id"]],
            }
        content = json.dumps(reply)
        return io.BytesIO(
            json.dumps({"choices": [{"message": {"content": content}}]}).encode()
        )


def _publication(source, number, text):
    return Publication(
        source,
        str(number),
        text,
        _NOW_criteria_application,
        f"https://news.example.org/{source}/{number}",
    )


def test_ignored_story_is_rejected_and_highlights_route(tmp_path, monkeypatch):
    endpoint = _Endpoint_criteria_application()
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    original = _publication("news", 1, "The telescope ACME-314 counted 25 objects.")
    ordinary = _publication("news", 2, "A new telescope tracks lunar shadows.")
    ignored = _publication("filtered", 1, "Holiday telescope accessories promotion.")
    correction = _publication(
        "filtered", 2, "The telescope ACME-314 corrected its count to 52 objects."
    )
    highlighted = _publication("featured", 1, "Sponsored telescope launch footage.")

    path = tmp_path / "gleanerd.sqlite3"
    monkeypatch.setattr(app, "configured_model", lambda config: client)
    with closing(open_database(path)) as db:
        for source in _CONFIG_criteria_application.sources:
            save_source(db, Source(source, "rss", f"https://news.example.org/{source}"))
        save_publication(db, original)
        process_batch(
            db,
            _CONFIG_criteria_application,
            client,
            now=_NOW_criteria_application,
            limit=10,
        )
        (announced,) = eligible_story_updates(db)
        mark_story_update_shown(
            db, announced.story_id, announced.number, shown_at=_NOW_criteria_application
        )

        save_publication(db, ordinary)
        process_batch(
            db,
            _CONFIG_criteria_application,
            client,
            now=_NOW_criteria_application,
            limit=10,
        )
        select_stories(db, _CONFIG_criteria_application, client=client, limit=10)
        (draft,) = app.preview_telegram(
            _CONFIG_criteria_application,
            data_dir=tmp_path,
            now=_NOW_criteria_application,
        )
        assert ordinary.original_url in draft.html

        for publication in (ignored, correction, highlighted):
            save_publication(db, publication)
        ignored_item = next(
            item
            for item in pending_publications(db, limit=10)
            if item.publication.original_url == ignored.original_url
        )

        process_batch(
            db,
            _CONFIG_criteria_application,
            client,
            now=_NOW_criteria_application,
            limit=10,
        )
        assert endpoint.comparisons == [correction.text]
        assert story_for_publication(db, ignored_item.id) is not None

        select_stories(db, _CONFIG_criteria_application, client=client, limit=10)
        entries = build_digest_entries(db, _CONFIG_criteria_application, client=client)
        assert entries[0].source_links[0].url == highlighted.original_url
        assert {entry.source_links[0].url for entry in entries} == {
            ordinary.original_url,
            correction.original_url,
            highlighted.original_url,
        }
        revised = next(entry for entry in entries if entry.contribution == "correction")
        assert (revised.story_id, revised.number) == (
            announced.story_id,
            announced.number + 1,
        )

    sent = []

    class Sender:
        def send(self, destination, html):
            sent.append((destination, html))
            return 1

    result = app.export_digest(
        _CONFIG_criteria_application,
        data_dir=tmp_path,
        clock=lambda: _NOW_criteria_application,
        sender=Sender(),
    )
    # One message per source, in the order of each source's first news.
    assert result.sent == len(sent) == 3
    assert {destination for destination, _ in sent} == {_DESTINATION}
    html = "\n".join(text for _, text in sent)
    assert ordinary.original_url in html
    assert ignored.original_url not in html
    assert html.index(highlighted.original_url) < html.index(ordinary.original_url)


def test_ignore_applies_to_a_story_after_comparison(tmp_path):
    endpoint = _Endpoint_criteria_application(label="unrelated")
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    original = _publication("news", 1, "The telescope ACME-314 counted 25 objects.")
    ignored = _publication(
        "filtered", 1, "The telescope ACME-314 accessories promotion: 25 objects off."
    )
    config = _CONFIG_criteria_application
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        for source in ("news", "filtered"):
            save_source(db, Source(source, "rss", f"https://news.example.org/{source}"))
        save_publication(db, original)
        process_batch(db, config, client, now=_NOW_criteria_application, limit=10)
        select_stories(db, config, client=client, limit=10)
        (announced,) = build_digest_entries(db, config, client=client)
        mark_story_update_shown(
            db, announced.story_id, announced.number, shown_at=_NOW_criteria_application
        )

        save_publication(db, ignored)
        process_batch(db, config, client, now=_NOW_criteria_application, limit=10)
        assert endpoint.comparisons == [ignored.text]
        assert select_stories(db, config, client=client, limit=10) == 1
        assert build_digest_entries(db, config, client=client) == []
        assert tuple(
            db.execute(
                "SELECT outcome, reason, matched FROM current_decisions"
                " WHERE original_url = ?",
                (ignored.original_url,),
            ).fetchone()
        ) == ("rejected", IGNORE_REASON, '["filter"]')


def test_removing_ignore_does_not_reselect_a_rejected_story(tmp_path):
    endpoint = _Endpoint_criteria_application()
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    config = replace(
        _CONFIG_criteria_application,
        sources={"filtered": _CONFIG_criteria_application.sources["filtered"]},
        source_criteria={"filtered": {"filter": "ignore"}},
    )
    incoming = _publication("filtered", 1, "Holiday telescope accessories promotion.")
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        save_source(db, Source("filtered", "rss", "https://news.example.org/filtered"))
        save_publication(db, incoming)
        process_batch(db, config, client, now=_NOW_criteria_application, limit=10)
        assert select_stories(db, config, client=client, limit=10) == 1
        assert not build_digest_entries(db, config, client=client)

        # A decided selection is not revisited when the criteria change.
        updated = replace(config, source_criteria={})
        assert select_stories(db, updated, client=client, limit=10) == 0
        assert not build_digest_entries(db, updated, client=client)


def test_highlighted_exact_copy_reselects_an_existing_excluded_story(tmp_path):
    endpoint = _Endpoint_criteria_application()
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    original = _publication("filtered", 1, "Sponsored telescope launch footage.")
    highlighted_copy = _publication("featured", 1, original.text)
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        for source in ("filtered", "featured"):
            save_source(db, Source(source, "rss", f"https://news.example.org/{source}"))

        save_publication(db, original)
        process_batch(
            db,
            _CONFIG_criteria_application,
            client,
            now=_NOW_criteria_application,
            limit=10,
        )
        (announced,) = eligible_story_updates(db)
        assert (
            select_stories(db, _CONFIG_criteria_application, client=client, limit=10)
            == 1
        )
        assert (
            build_digest_entries(db, _CONFIG_criteria_application, client=client) == []
        )

        save_publication(db, highlighted_copy)
        process_batch(
            db,
            _CONFIG_criteria_application,
            client,
            now=_NOW_criteria_application,
            limit=10,
        )
        assert (
            select_stories(db, _CONFIG_criteria_application, client=client, limit=10)
            == 1
        )
        (entry,) = build_digest_entries(db, _CONFIG_criteria_application, client=client)
        assert (entry.story_id, entry.number) == (announced.story_id, announced.number)
        assert {link.url for link in entry.source_links} == {
            original.original_url,
            highlighted_copy.original_url,
        }
        another = _publication("featured", 2, original.text)
        save_publication(db, another)
        process_batch(
            db,
            _CONFIG_criteria_application,
            client,
            now=_NOW_criteria_application,
            limit=10,
        )
        assert (
            select_stories(db, _CONFIG_criteria_application, client=client, limit=10)
            == 0
        )
        (updated,) = build_digest_entries(
            db, _CONFIG_criteria_application, client=client
        )
        assert another.original_url in {link.url for link in updated.source_links}

    assert endpoint.comparisons == []


def test_reordered_highlight_preserves_archived_priority_and_selection(tmp_path):
    from gleanerd.storage import mark_story_update_shown, story_selections

    endpoint = _Endpoint_criteria_application()
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    with closing(open_database(tmp_path / "db")) as db:
        for key in ("news", "featured"):
            save_source(db, Source(key, "rss", f"https://news.example.org/{key}"))
        first = _publication(
            "news", 1, "AR-117 telescope\n- Launch: May\n- Country: France"
        )
        save_publication(db, first)
        process_batch(
            db,
            _CONFIG_criteria_application,
            client,
            now=_NOW_criteria_application,
            limit=10,
        )
        select_stories(db, _CONFIG_criteria_application, client=client, limit=10)
        (update,) = eligible_story_updates(db)
        mark_story_update_shown(
            db, update.story_id, 1, shown_at=_NOW_criteria_application
        )
        save_publication(
            db,
            _publication(
                "featured", 2, "AR-117 telescope\n- Country: France\n- Launch: May"
            ),
        )
        process_batch(
            db,
            _CONFIG_criteria_application,
            client,
            now=_NOW_criteria_application,
            limit=10,
        )
        assert (
            select_stories(db, _CONFIG_criteria_application, client=client, limit=10)
            == 0
        )
        assert story_selections(db)[0].relevance == 1
        assert not build_digest_entries(db, _CONFIG_criteria_application, client=client)
        assert not endpoint.comparisons


def test_long_ignore_is_never_applied_to_an_incomplete_input(tmp_path):
    endpoint = _Endpoint_criteria_application()
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    with closing(open_database(tmp_path / "long.sqlite3")) as db:
        save_source(db, Source("filtered", "rss", "https://news.example.org"))
        save_publication(
            db, _publication("filtered", 1, "Advertisement. " * 300 + "Correction.")
        )
        process_batch(
            db,
            _CONFIG_criteria_application,
            client,
            now=_NOW_criteria_application,
            limit=1,
        )
        assert len(list(eligible_story_updates(db))) == 1


_NOW_criteria_observation = datetime(2026, 12, 11, 12, tzinfo=UTC)


class _MatchingEndpoint:
    def __init__(self):
        self.criteria = []

    def open(self, request, *, timeout):
        messages = json.loads(request.data)["messages"]
        criteria = json.loads(messages[1]["content"])["criteria"]
        self.criteria.append(set(criteria))
        content = json.dumps({"matched": list(criteria), "uncertain": False})
        return io.BytesIO(
            json.dumps({"choices": [{"message": {"content": content}}]}).encode()
        )


@pytest.mark.parametrize("highlight_copy", [True, False])
def test_observation_shares_criteria_for_copies_and_preserves_group(
    tmp_path, highlight_copy
):
    sources = ("first", "second", "third")
    endpoint = _MatchingEndpoint()
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    config = Config(
        sources={source: {"processing": "local"} for source in sources},
        criteria={"release": "A software release.", "promo": "A promotion."},
        source_criteria={
            "first": {"promo": "ignore"},
            "second": {"promo": "ignore"},
            "third": {"release": "highlight"}
            if highlight_copy
            else {"promo": "ignore"},
        },
        criteria_mode="observe",
    )
    links = [f"https://news.example.org/{source}/1" for source in sources]
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        for source, link in zip(sources, links, strict=True):
            save_source(db, Source(source, "rss", f"https://news.example.org/{source}"))
            save_publication(
                db,
                Publication(
                    source,
                    "1",
                    "The promoted release.",
                    _NOW_criteria_observation,
                    link,
                ),
            )
        with observe_cycle(emit=False) as stages:
            result = process_batch(
                db, config, client, now=_NOW_criteria_observation, limit=10
            )

        assert (result.processed, result.deferred) == (3, 0)
        (update,) = eligible_story_updates(db)
        assert [
            item.publication.original_url
            for item, _ in story_publications(db, update.story_id)
        ] == links

    expected_requests = [{"promo"}, {"release"}] if highlight_copy else [{"promo"}]
    assert endpoint.criteria == expected_requests
    assert stages["model_criteria"].counts["requests"] == len(expected_requests)
    assert stages["early_criteria"].counts["highlighted_groups"] == int(highlight_copy)


_DATE = datetime(2026, 12, 1, tzinfo=UTC)


_EDIT = _DATE + timedelta(minutes=1)


_CHANNEL = Channel(1234, "Fixture", ChatPhotoEmpty(), _DATE, broadcast=True)


_CONFIG_telegram_empty = Config(
    sources={"news": {"processing": "local"}},
    topics={"science": {"keywords": ["telescope"]}},
    destinations={"science": -1001234567890},
)


def _photo(number, text="", **kwargs):
    return Message(
        number, PeerChannel(1234), _DATE, text, media=MessageMediaPhoto(), **kwargs
    )


class _Telegram:
    def __init__(self, *messages):
        self.messages = messages
        self.handlers = {}

    def add_event_handler(self, handler, builder):
        self.handlers[type(builder)] = handler

    async def get_entity(self, reference):
        pytest.fail("The fixture channel is already resolved")

    async def get_messages(self, channel, *, limit, min_id, reverse, offset_id=0):
        assert channel is _CHANNEL and reverse
        return [post for post in self.messages if post.id > min_id][:limit]

    def recover(self, db):
        return asyncio.run(reconcile_history(self, db, "news", _CHANNEL, page_size=2))


@pytest.fixture
def db(tmp_path):
    with closing(open_database(tmp_path / "test.sqlite3")) as connection:
        save_source(connection, Source("news", "telegram", "1234", cursor="10"))
        yield connection


class _NoInference_telegram_empty:
    def open(self, request, *, timeout):
        pytest.fail("Unexpected model request")


def _process_telegram_empty(db):
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"),
        opener=_NoInference_telegram_empty(),
    )
    return process_batch(
        db,
        _CONFIG_telegram_empty,
        client,
        now=datetime(2099, 1, 1, tzinfo=UTC),
        limit=10,
    ).processed


def test_captioned_album_spanning_history_pages_yields_one_digest_entry(db):
    telegram = _Telegram(
        _photo(11, grouped_id=44, edit_date=_EDIT),
        _photo(12, "Telescope found", grouped_id=44),
        _photo(13, grouped_id=44, edit_date=_EDIT),
        _photo(14, grouped_id=44),
    )
    assert telegram.recover(db) == 4
    assert _process_telegram_empty(db) == 1
    assert read_history_cursor(db, "news") == 14
    assert telegram.recover(db) == 0
    assert _process_telegram_empty(db) == 0
    assert [
        row[0]
        for row in db.execute(
            "SELECT message_id FROM telegram_album_members ORDER BY message_id"
        )
    ] == [11, 12, 13, 14]
    assert (
        db.execute(
            "SELECT count(*) FROM publications WHERE skip_reason='no_text'"
        ).fetchone()[0]
        == 0
    )
    assert select_stories(db, _CONFIG_telegram_empty, client=None, limit=5) == 1
    (entry,) = build_digest_entries(db, _CONFIG_telegram_empty, client=None)
    assert [link.url for link in entry.source_links] == ["https://t.me/c/1234/12"]


def test_matching_timestamps_do_not_merge_unrelated_posts(db):
    telegram = _Telegram(_photo(11, "Telescope found"), _photo(12, "Plum harvest"))
    assert telegram.recover(db) == 2
    assert {
        row.publication.text: row.publication.original_url
        for row in pending_publications(db, limit=5)
    } == {
        "Telescope found": "https://t.me/c/1234/11",
        "Plum harvest": "https://t.me/c/1234/12",
    }
    assert _process_telegram_empty(db) == 2
    assert len({update.story_id for update in eligible_story_updates(db)}) == 2


def test_live_caption_removal_survives_stale_history_replay(db):
    original = _photo(11, "Telescope found", grouped_id=44)
    telegram = _Telegram(original)
    register_updates(
        telegram, {"news": _CHANNEL}, lambda post: save_publication(db, post)
    )
    asyncio.run(telegram.handlers[events.NewMessage](SimpleNamespace(message=original)))
    assert _process_telegram_empty(db) == 1
    removed = _photo(11, grouped_id=44, edit_date=_EDIT)
    asyncio.run(
        telegram.handlers[events.MessageEdited](SimpleNamespace(message=removed))
    )
    assert telegram.recover(db) == 0
    assert read_history_cursor(db, "news") == 11
    assert _process_telegram_empty(db) == 1
    assert tuple(
        db.execute("SELECT text, revision, skip_reason FROM publications").fetchone()
    ) == ("", 2, "caption_removed")


def test_first_seen_empty_edit_and_forwards_preserve_available_evidence(db):
    telegram = _Telegram(
        _photo(11, edit_date=_EDIT),
        _photo(
            12,
            fwd_from=MessageFwdHeader(
                _DATE, from_id=PeerChannel(5678), channel_post=99
            ),
        ),
        _photo(13, fwd_from=MessageFwdHeader(_DATE, from_name="Unavailable origin")),
        _photo(14),
    )
    assert telegram.recover(db) == 3
    assert _process_telegram_empty(db) == 3
    assert telegram.recover(db) == 0
    assert read_history_cursor(db, "news") == 14
    assert [
        tuple(row)
        for row in db.execute(
            "SELECT native_id, revision, skip_reason, forward_reference FROM publications ORDER BY native_id"
        )
    ] == [
        ("11", 1, "no_text", None),
        ("12", 1, "no_text", "https://t.me/c/5678/99"),
        ("13", 1, "no_text", None),
    ]


def _same_event_reply():
    """Answer the model's same-event check of two reports as one event."""
    return io.BytesIO(
        json.dumps(
            {"choices": [{"message": {"content": json.dumps({"same_event": True})}}]}
        ).encode()
    )
