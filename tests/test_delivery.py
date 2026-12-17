import io
import json
import re
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from gleanerd.app import export_digest, export_due_digest, preview_telegram
from gleanerd.config import Config
from gleanerd.export.telegram import DigestPart
from gleanerd.model import ModelClient, ModelDecision, ModelSettings
from gleanerd.preferences import select_stories
from gleanerd.processing.pipeline import process_batch
from gleanerd.publications import Publication
from gleanerd.storage import (
    Source,
    Story,
    open_database,
    pending_publications,
    save_processing_result,
    save_publication,
    save_source,
    story_selections,
)

_NOW = datetime(2026, 12, 11, 10, tzinfo=UTC)


_CHANNEL = -1001234567890


def _seed(db, count):
    save_source(db, Source("news", "rss", "https://news.example.org/feed"))
    for number in range(1, count + 1):
        save_publication(db, Publication("news", str(number), f"Story {number}", _NOW))
        (item,) = pending_publications(db, limit=1)
        story = Story(str(number), f"Story {number}", "science", 1, 1)
        assert save_processing_result(
            db, item, story, contribution="original", record_update=True
        )


def _parts(count):
    return [
        DigestPart("science", _CHANNEL, f"Part {number}", 6, ((str(number), 1),))
        for number in range(1, count + 1)
    ]


def test_captioned_album_is_staged_with_its_article_and_confirms_once(tmp_path):
    from gleanerd.export.delivery import (
        dispatch_pending,
        edition_deliveries,
        stage_edition,
        with_attachments,
    )
    from gleanerd.storage import export_message_ids

    media = {("1", 1): (-1000000001234, (11, 12))}
    calls = []

    class FakeSender:
        def send(self, destination, html):
            raise AssertionError("A captioned album must not send separate text.")

        def send_captioned_media(self, destination, peer, ids, html):
            calls.append((destination, peer, ids, html))
            return (801, 802)

    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        _seed(db, 2)
        parts = with_attachments(media, _parts(2)[:1])
        assert len(parts) == 1
        assert parts[0].updates == (("1", 1),)
        assert stage_edition(db, "fixture", parts, now=_NOW)
        assert tuple(
            db.execute("SELECT delivery_key FROM delivery_albums").fetchone()
        ) == ("fixture/1",)
        outcome = dispatch_pending(db, FakeSender(), clock=lambda: _NOW)
        assert outcome.sent == 1
        assert outcome.rejected == outcome.uncertain == 0
        assert edition_deliveries(db, "fixture")[0].message_id == 801
        assert export_message_ids(db, _CHANNEL, "fixture") == (801, 802)
        assert db.execute(
            "SELECT shown_at FROM story_updates WHERE story_id='1'"
        ).fetchone()[0]
        assert calls == [(_CHANNEL, -1000000001234, (11, 12), "Part 1")]


def test_rejected_captioned_media_falls_back_to_confirmed_text(tmp_path):
    from gleanerd.export.delivery import (
        dispatch_pending,
        edition_deliveries,
        stage_edition,
        with_attachments,
    )
    from gleanerd.export.telegram import RejectDelivery

    calls = []

    class FakeSender:
        def send(self, destination, html):
            calls.append((destination, html))
            return 801

        def send_captioned_media(self, destination, peer, ids, html):
            raise RejectDelivery("Private filename")

    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        _seed(db, 1)
        parts = with_attachments({("1", 1): (-1000000001234, (11,))}, _parts(1))
        assert stage_edition(db, "fixture", parts, now=_NOW)
        outcome = dispatch_pending(db, FakeSender(), clock=lambda: _NOW)
        assert outcome.sent == outcome.rejected == 1
        assert calls == [(_CHANNEL, "Part 1")]
        (delivery,) = edition_deliveries(db, "fixture")
        assert delivery.status == "sent"
        assert delivery.message_id == 801
        assert delivery.error and "Private filename" not in delivery.error


def test_partial_captioned_album_confirmation_does_not_send_text(tmp_path):
    from gleanerd.export.delivery import (
        dispatch_pending,
        edition_deliveries,
        stage_edition,
        with_attachments,
    )

    class FakeSender:
        def send(self, destination, html):
            raise AssertionError("Partial confirmation must not cause another send.")

        def send_captioned_media(self, destination, peer, ids, html):
            return (801,)

    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        _seed(db, 1)
        parts = with_attachments({("1", 1): (-1000000001234, (11, 12))}, _parts(1))
        assert stage_edition(db, "fixture", parts, now=_NOW)
        outcome = dispatch_pending(db, FakeSender(), clock=lambda: _NOW)
        assert outcome.uncertain == 1
        assert outcome.sent == outcome.rejected == 0
        assert edition_deliveries(db, "fixture")[0].status == "uncertain"
        assert db.execute("SELECT shown_at FROM story_updates").fetchone()[0] is None


def test_restart_persists_parts_and_never_resends_sent_or_uncertain(tmp_path):
    from gleanerd.export.delivery import (
        dispatch_pending,
        edition_deliveries,
        stage_edition,
    )
    from gleanerd.export.telegram import RetryDelivery, UncertainDelivery

    path = tmp_path / "test.sqlite3"
    attempts = []
    failed = True

    class FakeSender:
        def send(self, destination, html):
            assert destination == _CHANNEL
            attempts.append(html)
            if html == "Part 2" and failed:
                raise RetryDelivery("Telegram rate limit.", retry_after=90)
            if html == "Part 3":
                raise UncertainDelivery("The response was lost.")
            return 500 + len(attempts)

    with closing(open_database(path)) as db:
        _seed(db, 3)
        assert stage_edition(db, "fixture", _parts(3), now=_NOW)
        assert dispatch_pending(db, FakeSender(), clock=lambda: _NOW, limit=1).sent == 1

    with closing(open_database(path)) as db:
        outcome = dispatch_pending(db, FakeSender(), clock=lambda: _NOW)
        assert outcome.retried == 1
        assert attempts == ["Part 1", "Part 2"]
        assert (
            dispatch_pending(
                db, FakeSender(), clock=lambda: _NOW + timedelta(seconds=89)
            ).sent
            == 0
        )

    failed = False
    with closing(open_database(path)) as db:
        outcome = dispatch_pending(
            db, FakeSender(), clock=lambda: _NOW + timedelta(seconds=90)
        )
        assert outcome.sent == outcome.uncertain == 1
        assert [part.status for part in edition_deliveries(db, "fixture")] == [
            "sent",
            "sent",
            "uncertain",
        ]
        assert [part.message_id for part in edition_deliveries(db, "fixture")] == [
            501,
            503,
            None,
        ]
        assert not stage_edition(db, "fixture", _parts(3), now=_NOW)
        assert (
            dispatch_pending(
                db, FakeSender(), clock=lambda: _NOW + timedelta(days=1)
            ).sent
            == 0
        )
    assert attempts == ["Part 1", "Part 2", "Part 2", "Part 3"]


def test_in_flight_part_recovered_as_uncertain_without_sending_again(tmp_path):
    import pytest

    from gleanerd.export.delivery import (
        dispatch_pending,
        edition_deliveries,
        recover_inflight,
        stage_edition,
    )

    class InterruptedSender:
        def send(self, destination, html):
            raise KeyboardInterrupt

    path = tmp_path / "test.sqlite3"
    with closing(open_database(path)) as db:
        _seed(db, 1)
        stage_edition(db, "fixture", _parts(1), now=_NOW)
        with pytest.raises(KeyboardInterrupt):
            dispatch_pending(db, InterruptedSender(), clock=lambda: _NOW)

    with closing(open_database(path)) as db:
        assert recover_inflight(db) == 1
        assert dispatch_pending(db, InterruptedSender(), clock=lambda: _NOW).sent == 0
        assert edition_deliveries(db, "fixture")[0].status == "uncertain"


def test_bot_api_send_uses_fixed_https_endpoint_and_validates_rejections(monkeypatch):
    import json
    from types import SimpleNamespace

    import pytest

    from gleanerd.export.bot import BotSender
    from gleanerd.export.telegram import (
        RejectDelivery,
        RetryDelivery,
        UncertainDelivery,
    )

    token = "123:synthetic"
    sender = BotSender(token)
    status = 200
    reply = {"ok": True, "result": {"message_id": 41}}
    events = []

    class Connection:
        def __init__(self, host, *, timeout):
            assert host == "api.telegram.org" and timeout > 0

        def connect(self):
            events.append("connect")

        def request(self, method, path, *, body, headers):
            assert method == "POST"
            assert path == f"/bot{token}/sendMessage"
            assert json.loads(body) == {
                "chat_id": _CHANNEL,
                "text": "Test &amp;",
                "parse_mode": "HTML",
                "link_preview_options": {"is_disabled": True},
            }
            events.append("request")

        def getresponse(self):
            if status == 0:
                raise TimeoutError(token)
            return SimpleNamespace(
                status=status, read=lambda _limit: json.dumps(reply).encode()
            )

        def close(self):
            events.append("close")

    monkeypatch.setattr("gleanerd.export.bot.HTTPSConnection", Connection)
    assert sender.send(_CHANNEL, "Test &amp;") == 41

    status, reply = (
        429,
        {"ok": False, "error_code": 429, "parameters": {"retry_after": 73}},
    )
    with pytest.raises(RetryDelivery) as errored:
        sender.send(_CHANNEL, "Test &amp;")
    assert errored.value.retry_after == 73

    status, reply = 403, {"ok": False, "error_code": 403, "description": token}
    with pytest.raises(RejectDelivery) as errored:
        sender.send(_CHANNEL, "Test &amp;")
    assert token not in str(errored.value)

    status = 0
    with pytest.raises(UncertainDelivery) as errored:
        sender.send(_CHANNEL, "Test &amp;")
    assert token not in str(errored.value)
    assert events == ["connect", "request", "close"] * 4


def test_permanent_rejection_is_terminal_and_does_not_mark_story_shown(tmp_path):
    from gleanerd.export.delivery import (
        dispatch_pending,
        edition_deliveries,
        stage_edition,
    )
    from gleanerd.export.telegram import RejectDelivery
    from gleanerd.storage import eligible_story_updates

    attempts = []

    class RejectingSender:
        def send(self, destination, html):
            attempts.append(html)
            raise RejectDelivery("Telegram rejected the message (HTTP 403).")

    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        _seed(db, 1)
        stage_edition(db, "fixture", _parts(1), now=_NOW)
        assert dispatch_pending(db, RejectingSender(), clock=lambda: _NOW).rejected == 1
        assert (
            dispatch_pending(
                db, RejectingSender(), clock=lambda: _NOW + timedelta(days=1)
            ).rejected
            == 0
        )
        assert edition_deliveries(db, "fixture")[0].status == "rejected"
        assert len(eligible_story_updates(db)) == 1
    assert attempts == ["Part 1"]


def test_bot_authentication_error_keeps_parts_pending_for_corrected_token(tmp_path):
    import pytest

    from gleanerd.config import ConfigError
    from gleanerd.export.delivery import (
        dispatch_pending,
        edition_deliveries,
        stage_edition,
    )
    from gleanerd.export.telegram import TelegramAuthenticationError

    attempts = []

    class Sender:
        def send(self, destination, html):
            attempts.append(html)
            if len(attempts) == 1:
                raise TelegramAuthenticationError("Check the bot credentials.")
            return len(attempts)

    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        _seed(db, 2)
        stage_edition(db, "fixture", _parts(2), now=_NOW)
        with pytest.raises(ConfigError, match="credentials"):
            dispatch_pending(db, Sender(), clock=lambda: _NOW)
        assert [item.status for item in edition_deliveries(db, "fixture")] == [
            "pending",
            "pending",
        ]
        assert dispatch_pending(db, Sender(), clock=lambda: _NOW).sent == 2
    assert attempts == ["Part 1", "Part 1", "Part 2"]


def test_stale_edition_cannot_reserve_an_already_shown_version(tmp_path):
    from gleanerd.export.delivery import stage_edition
    from gleanerd.storage import mark_story_update_shown

    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        _seed(db, 1)
        mark_story_update_shown(db, "1", 1, shown_at=_NOW)
        assert not stage_edition(db, "stale", _parts(1), now=_NOW)
        assert db.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0] == 0


# A confirmed delivery leaves the original available only as comparison evidence.
_NOW_archive_export = datetime(2026, 12, 12, tzinfo=UTC)


_CONFIG = Config(
    sources={"news": {"processing": "local"}, "featured": {"processing": "local"}},
    topics={"science": {"keywords": ["telescope"]}},
    telegram_mode="stream",
    destinations={"science": -1001234567890},
    criteria_mode="apply",
    criteria={"spotlight": "Discovery."},
    source_criteria={"featured": {"spotlight": "highlight"}},
)


_ORIGINAL = Publication(
    "news",
    "1",
    "Telescope XR-457 found 12 stars.",
    _NOW_archive_export,
    "https://example.org/1",
)


class _Model(ModelClient):
    def choose_topic(self, source, topics):
        return next(iter(topics)), "Fixture topic."

    def _complete(self, stage, instructions, data, **kwargs):
        raise AssertionError(f"Unexpected inference during {stage}")

    def match_criteria(self, source, criteria):
        return ("spotlight",), False

    def compare(self, incoming, candidates, **kwargs):
        ((story_id, original),) = candidates.items()
        assert original.text == _ORIGINAL.text
        assert kwargs["shown"][story_id][0].text == _ORIGINAL.text
        return ModelDecision("correction", story_id, (incoming.id, original.id))


class _Sender:
    def __init__(self):
        self.sent = []

    def send(self, destination, html):
        self.sent.append((destination, html))
        return len(self.sent)


@pytest.fixture
def archived(tmp_path, monkeypatch):
    client = _Model(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
    monkeypatch.setattr("gleanerd.app.configured_model", lambda config: client)
    path = tmp_path / "gleanerd.sqlite3"
    sender = _Sender()
    with closing(open_database(path)) as db:
        for source in _CONFIG.sources:
            save_source(db, Source(source, "rss", f"https://example.org/{source}"))
        assert save_publication(db, _ORIGINAL)
        assert (
            process_batch(
                db, _CONFIG, client, now=_NOW_archive_export, limit=1
            ).processed
            == 1
        )
        assert select_stories(db, _CONFIG, client=client, limit=1) == 1
    assert (
        export_due_digest(
            _CONFIG, data_dir=tmp_path, clock=lambda: _NOW_archive_export, sender=sender
        ).sent
        == 1
    )
    assert _ORIGINAL.text in sender.sent[0][1]
    return path, client, sender


def test_native_post_edit_after_delivery_cannot_reopen_the_archive(archived):
    path, client, sender = archived
    with closing(open_database(path)) as db:
        edited = replace(
            _ORIGINAL,
            text="Telescope XR-457 found 10 stars.",
            source_updated_at=_NOW_archive_export + timedelta(days=1),
        )
        assert not save_publication(db, edited)
        assert not pending_publications(db, limit=1)
        assert tuple(
            db.execute("SELECT text, revision FROM publications").fetchone()
        ) == (_ORIGINAL.text, 1)
        assert (
            process_batch(
                db, _CONFIG, client, now=_NOW_archive_export, limit=1
            ).processed
            == 0
        )
    assert (
        export_digest(
            _CONFIG,
            data_dir=path.parent,
            clock=lambda: _NOW_archive_export,
            sender=sender,
        ).sent
        == 0
    )
    assert len(sender.sent) == 1


def test_new_destination_and_manual_export_do_not_redeliver(archived):
    path, client, sender = archived
    changed = replace(
        _CONFIG,
        destinations={"science": -1001234567891},
    )
    for export in (export_digest, export_due_digest):
        with closing(open_database(path)) as db:
            assert select_stories(db, changed, client=client, limit=10) == 0
        assert (
            export(
                changed,
                data_dir=path.parent,
                clock=lambda: _NOW_archive_export,
                sender=sender,
            ).sent
            == 0
        )
    assert len(sender.sent) == 1


def test_late_highlight_cannot_invalidate_sent_selection(archived):
    path, client, sender = archived
    with closing(open_database(path)) as db:
        before = story_selections(db)
        copy = replace(
            _ORIGINAL, source_id="featured", original_url="https://example.org/copy"
        )
        assert save_publication(db, copy)
        assert (
            process_batch(
                db, _CONFIG, client, now=_NOW_archive_export, limit=1
            ).processed
            == 1
        )
        assert select_stories(db, _CONFIG, client=client, limit=1) == 0
        assert story_selections(db) == before
    assert (
        export_due_digest(
            _CONFIG,
            data_dir=path.parent,
            clock=lambda: _NOW_archive_export,
            sender=sender,
        ).sent
        == 0
    )
    assert len(sender.sent) == 1


def test_new_correction_can_cite_archived_original_without_resending_it(archived):
    path, client, sender = archived
    correction = Publication(
        "news",
        "2",
        "Correction. Telescope XR-457 found 10 stars.",
        _NOW_archive_export,
        "https://example.org/2",
    )
    with closing(open_database(path)) as db:
        assert save_publication(db, correction)
        assert (
            process_batch(
                db, _CONFIG, client, now=_NOW_archive_export, limit=1
            ).processed
            == 1
        )
        assert select_stories(db, _CONFIG, client=client, limit=1) == 1
    assert (
        export_due_digest(
            _CONFIG,
            data_dir=path.parent,
            clock=lambda: _NOW_archive_export,
            sender=sender,
        ).sent
        == 1
    )
    assert (
        export_digest(
            _CONFIG,
            data_dir=path.parent,
            clock=lambda: _NOW_archive_export,
            sender=sender,
        ).sent
        == 0
    )
    assert len(sender.sent) == 2
    _, html = sender.sent[1]
    body = re.sub(r"<a [^>]*>.*?</a>", "", html)
    assert correction.text in body and _ORIGINAL.text not in body
    assert correction.original_url in html and _ORIGINAL.original_url in html


def test_correction_does_not_run_new_criteria_on_sent_sources(archived):
    path, client, _ = archived
    changed = replace(_CONFIG, source_criteria={"news": {"spotlight": "highlight"}})
    with closing(open_database(path)) as db:
        correction = replace(
            _ORIGINAL,
            native_id="2",
            text="Correction. Telescope XR-457 found 10 stars.",
        )
        save_publication(db, correction)
        assert (
            process_batch(
                db, changed, client, now=_NOW_archive_export, limit=1
            ).processed
            == 1
        )
        assert select_stories(db, changed, client=client, limit=1) == 1
        assert [
            row[0]
            for row in db.execute("SELECT publication_id FROM publication_criteria")
        ] == [2]


@pytest.mark.parametrize(
    ("accept_original", "accept_correction"),
    [(False, True), (True, False), (True, True)],
    ids=("correction-only", "original-only", "both-eligible"),
)
def test_unsent_versions_preserve_their_own_selection(
    tmp_path, monkeypatch, accept_original, accept_correction
):
    class UnsentModel(_Model):
        def compare(self, incoming, candidates, **kwargs):
            ((story_id, original),) = candidates.items()
            assert original.text == _ORIGINAL.text
            assert not kwargs["shown"][story_id]
            return ModelDecision("correction", story_id, (incoming.id, original.id))

    client = UnsentModel(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
    monkeypatch.setattr("gleanerd.app.configured_model", lambda config: client)
    path = tmp_path / "gleanerd.sqlite3"
    sender = _Sender()
    correction = replace(
        _ORIGINAL,
        native_id="2",
        text="Correction. Telescope XR-457 found 10 stars.",
        original_url="https://example.org/2",
    )
    # The fixture model matches "spotlight" in every post; here it ignores news.
    excluded = replace(
        _CONFIG,
        source_criteria={**_CONFIG.source_criteria, "news": {"spotlight": "ignore"}},
    )
    before = _CONFIG if accept_original else excluded
    after = _CONFIG if accept_correction else excluded
    for post, config in ((_ORIGINAL, before), (correction, after)):
        with closing(open_database(path)) as db:
            save_source(db, Source("news", "rss", "https://example.org/news"))
            assert save_publication(db, post)
            assert (
                process_batch(
                    db, config, client, now=_NOW_archive_export, limit=1
                ).processed
                == 1
            )
            assert select_stories(db, config, client=client, limit=1) == 1

    export_due_digest(
        after, data_dir=tmp_path, clock=lambda: _NOW_archive_export, sender=sender
    )
    assert (
        export_digest(
            before, data_dir=tmp_path, clock=lambda: _NOW_archive_export, sender=sender
        ).sent
        == 0
    )
    html = "\n".join(part for _, part in sender.sent)
    # Source link labels repeat each post's first line; check the article body.
    body = re.sub(r"<a [^>]*>.*?</a>", "", html)
    assert body.count(_ORIGINAL.text) == int(accept_original)
    assert body.count(correction.text) == int(accept_correction)
    assert _ORIGINAL.original_url in html
    if accept_correction:
        assert correction.original_url in html


# Settled decisions survive reloads, while actual revisions use the current profile.
_NOW_prospective = datetime(2026, 12, 12, tzinfo=UTC)


_FIRST = Config(
    sources={"news": {"processing": "local"}},
    topics={"science": {"keywords": ["telescope"]}},
    telegram_mode="stream",
    destinations={"science": -1001234567890},
)


_CHANGED = replace(
    _FIRST,
    topics={"science": {"keywords": ["galaxy"]}},
    criteria_mode="apply",
    criteria={"spotlight": "Discovery."},
    source_criteria={"news": {"spotlight": "highlight"}},
)


_POST = Publication(
    "news", "1", "Telescope found a star.", _NOW_prospective, "https://example.org/1"
)


class _NoRequests:
    def open(self, request, *, timeout):
        raise AssertionError("Unexpected inference")


class _TopicModel(ModelClient):
    def choose_topic(self, source, topics):
        return next(iter(topics)), "Fixture topic."


def _seed_prospective(db, client):
    save_source(db, Source("news", "rss", "https://example.org/feed"))
    save_publication(db, _POST)
    assert (
        process_batch(db, _FIRST, client, now=_NOW_prospective, limit=1).processed == 1
    )
    assert select_stories(db, _FIRST, client=client, limit=1) == 1


def test_restart_preserves_audit_and_delivers_existing_selection_once(tmp_path):
    client = _TopicModel(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=_NoRequests()
    )
    path = tmp_path / "gleanerd.sqlite3"
    sent = []

    class Sender:
        def send(self, destination, html):
            sent.append((destination, html))
            return len(sent)

    with closing(open_database(path)) as db:
        _seed_prospective(db, client)
        history = db.execute("SELECT * FROM decision_log ORDER BY id").fetchall()
        assert len(history) == 1 and history[0]["outcome"] == "accepted"

    for config in (_CHANGED, _FIRST):
        with closing(open_database(path)) as db:
            assert (
                process_batch(
                    db, config, client, now=_NOW_prospective, limit=1
                ).processed
                == 0
            )
            assert select_stories(db, config, client=client, limit=1) == 0
            assert (
                db.execute("SELECT * FROM decision_log ORDER BY id").fetchall()
                == history
            )
        export_due_digest(
            config, data_dir=tmp_path, clock=lambda: _NOW_prospective, sender=Sender()
        )
        assert len(sent) == 1
    ((destination, html),) = sent
    assert destination == _FIRST.destinations["science"]
    assert "https://example.org/1" in html


def test_edited_story_uses_the_new_criteria_and_topic_terms(tmp_path):
    evaluated = []

    class Model(ModelClient):
        def choose_topic(self, source, topics):
            return next(iter(topics)), "Fixture topic."

        def match_criteria(self, source, criteria):
            evaluated.append((source.text, criteria))
            return ("spotlight",), False

        def compare(self, incoming, candidates, **kwargs):
            return ModelDecision("update", next(iter(candidates)), (incoming.id,))

    client = Model(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=_NoRequests()
    )
    with closing(open_database(tmp_path / "edit.db")) as db:
        _seed_prospective(db, client)
        edited = replace(_POST, text="Telescope found a new galaxy.")
        assert save_publication(db, edited)
        assert (
            process_batch(db, _CHANGED, client, now=_NOW_prospective, limit=1).processed
            == 1
        )
        assert select_stories(db, _CHANGED, client=client, limit=1) == 1
        assert evaluated == [(edited.text, _CHANGED.criteria)]
        original, revised = db.execute("SELECT * FROM decision_log ORDER BY id")
        assert original["story_id"] == revised["story_id"]
        assert revised["story_version"] == 2 and revised["revision"] == 2
        assert revised["criterion_decision"] == "highlight"
        assert revised["outcome"] == "accepted" and revised["topic"] == "science"
        assert select_stories(db, _CHANGED, client=client, limit=1) == 0


def test_removed_route_holds_unsent_story_until_destination_returns(tmp_path):
    client = _TopicModel(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=_NoRequests()
    )
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        _seed_prospective(db, client)

    class Sender:
        def send(self, destination, html):
            assert destination == _FIRST.destinations["science"]
            return 1

    disabled = replace(_FIRST, topics={}, destinations={})
    assert export_due_digest(disabled, data_dir=tmp_path, sender=Sender()).sent == 0
    assert export_due_digest(_FIRST, data_dir=tmp_path, sender=Sender()).sent == 1


# Prepared announcements and repeats have one-way export semantics.
NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)


CONFIG = Config(
    sources={"news": {"processing": "local"}},
    topics={"science": {"keywords": ["telescope"]}},
    destinations={"science": -100123},
    announcement_mode="lead",
    announcement_max_chars=120,
)


class ModelEndpoint:
    def __init__(self):
        self.calls = []

    def open(self, request, *, timeout):
        data = json.loads(json.loads(request.data)["messages"][1]["content"])
        self.calls.append(data)
        publication = data["publication"]
        result = {
            "text": "Telescope discovered a second comet.",
            "publication_ids": [publication["publication_id"]],
        }
        return io.BytesIO(
            json.dumps(
                {"choices": [{"message": {"content": json.dumps(result)}}]}
            ).encode()
        )


class Sender:
    def __init__(self):
        self.sent = []

    def send(self, destination, html):
        self.sent.append(html)
        return len(self.sent)


def ingest(db, config, client, key, text, now=NOW):
    save_publication(
        db, Publication("news", key, text, now, f"https://example.org/{key}")
    )
    assert process_batch(db, config, client, now=now, limit=10).processed == 1
    select_stories(db, config, client=None, limit=10)


def test_announcement_is_prepared_once_and_new_settings_apply_only_to_new_stories(
    tmp_path, monkeypatch
):
    endpoint = ModelEndpoint()
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    monkeypatch.setattr("gleanerd.app.configured_model", lambda config: client)
    old_text = "Telescope discovered a planet. The observation lasted twelve hours."
    new_text = "Telescope discovered a second comet. The orbit is unusually distant."
    changed = replace(CONFIG, announcement_mode="summary", announcement_max_chars=40)
    later = NOW + timedelta(days=30)
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://example.org/feed"))
        ingest(db, CONFIG, client, "first", old_text)
        ingest(db, changed, client, "second", new_text, later)
    assert len(endpoint.calls) == 1
    sender = Sender()
    assert (
        export_digest(
            changed, data_dir=tmp_path, sender=sender, clock=lambda: later
        ).sent
        >= 1
    )
    text = "\n".join(sender.sent)
    assert old_text in text
    assert "Telescope discovered a second comet." in text
    assert "The orbit is unusually distant." not in text
    assert len(endpoint.calls) == 1


def test_late_repeat_after_send_is_never_exported(tmp_path):
    endpoint = ModelEndpoint()
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=endpoint
    )
    original = "Telescope discovered a planet near a nearby star."
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://example.org/feed"))
        ingest(db, CONFIG, client, "first", original)
    sender = Sender()
    assert (
        export_digest(CONFIG, data_dir=tmp_path, sender=sender, clock=lambda: NOW).sent
        == 1
    )
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        ingest(
            db, replace(CONFIG, announcement_mode="summary"), client, "repeat", original
        )
    assert (
        export_digest(CONFIG, data_dir=tmp_path, sender=sender, clock=lambda: NOW).sent
        == 0
    )
    assert len(sender.sent) == 1
    assert endpoint.calls == []


def test_repeat_before_send_is_included_after_preview(tmp_path):
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=ModelEndpoint()
    )
    original = "Telescope discovered a planet near a nearby star."
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        save_source(db, Source("news", "rss", "https://example.org/feed"))
        ingest(db, CONFIG, client, "first", original)
    preview = preview_telegram(CONFIG, data_dir=tmp_path, now=NOW)
    assert len(preview) == 1 and "example.org/first" in preview[0].html
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        ingest(db, CONFIG, client, "repeat", original)
    sender = Sender()
    assert (
        export_digest(CONFIG, data_dir=tmp_path, sender=sender, clock=lambda: NOW).sent
        == 1
    )
    assert "example.org/first" in sender.sent[0]
    assert "example.org/repeat" in sender.sent[0]


def test_a_telegram_wait_is_retried_exactly_then_and_stops_the_run(tmp_path):
    from gleanerd.export.delivery import (
        dispatch_pending,
        stage_edition,
    )
    from gleanerd.export.telegram import RetryDelivery

    attempts = []

    class FakeSender:
        def send(self, destination, html):
            attempts.append(html)
            raise RetryDelivery("Telegram asked to wait 30 s.", retry_after=30)

    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        _seed(db, 2)
        assert stage_edition(db, "fixture", _parts(2), now=_NOW)
        db.execute("UPDATE deliveries SET attempts = 6")
        outcome = dispatch_pending(db, FakeSender(), clock=lambda: _NOW)

        assert (outcome.retried, outcome.wait) == (1, 30)
        assert attempts == ["Part 1"]
        # A wait Telegram states is not a problem for the owner.
        assert db.execute("SELECT count(*) FROM problems").fetchone()[0] == 0
        rows = db.execute(
            "SELECT status, retry_at FROM deliveries ORDER BY part_number"
        ).fetchall()
        assert [tuple(row) for row in rows] == [
            (
                "pending",
                (_NOW + timedelta(seconds=30)).isoformat(timespec="microseconds"),
            ),
            ("pending", None),
        ]


def test_a_failure_without_a_stated_wait_backs_off(tmp_path):
    from gleanerd.export.delivery import (
        dispatch_pending,
        stage_edition,
    )
    from gleanerd.export.telegram import RetryDelivery

    class FakeSender:
        def send(self, destination, html):
            raise RetryDelivery("Could not connect to Telegram before sending.")

    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        _seed(db, 1)
        assert stage_edition(db, "fixture", _parts(1), now=_NOW)
        db.execute("UPDATE deliveries SET attempts = 2")
        outcome = dispatch_pending(db, FakeSender(), clock=lambda: _NOW)

        assert (outcome.retried, outcome.wait) == (1, 0)
        assert db.execute("SELECT retry_at FROM deliveries").fetchone()[0] == (
            _NOW + timedelta(seconds=240)
        ).isoformat(timespec="microseconds")
        ((destination, kind, message),) = db.execute(
            "SELECT destination, kind, message FROM problems"
        ).fetchall()
        assert (destination, kind) == (str(_CHANNEL), "send_backoff")
        assert message.endswith("Attempt 3, next try in 4 min.")


def test_a_running_export_waits_as_telegram_asks_and_goes_on(tmp_path):
    from gleanerd.export.delivery import dispatch_pending, stage_edition
    from gleanerd.export.telegram import RetryDelivery

    now = _NOW
    sent = []
    waits = []

    class FakeSender:
        def send(self, destination, html):
            if not waits:
                raise RetryDelivery("Telegram asked to wait 28 s.", retry_after=28)
            sent.append(html)
            return 600 + len(sent)

    def wait(seconds):
        nonlocal now
        waits.append(seconds)
        now += timedelta(seconds=seconds)

    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        _seed(db, 2)
        assert stage_edition(db, "fixture", _parts(2), now=_NOW)
        outcome = dispatch_pending(db, FakeSender(), clock=lambda: now, sleep=wait)

    assert waits == [28]
    assert sent == ["Part 1", "Part 2"]
    assert (outcome.sent, outcome.retried, outcome.wait) == (2, 0, 28)
