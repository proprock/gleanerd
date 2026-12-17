import json
from contextlib import closing
from datetime import UTC, datetime, timedelta

from gleanerd.config import load_config
from gleanerd.export.delivery import dispatch_pending, stage_edition
from gleanerd.export.telegram import DigestPart, RetryDelivery
from gleanerd.publications import Publication
from gleanerd.storage import (
    Source,
    Story,
    open_database,
    pending_publications,
    save_processing_result,
    save_publication,
    save_source,
)

NOW = datetime(2026, 12, 13, tzinfo=UTC)
DESTINATION = -1001234567890


def story(db, name):
    save_source(db, Source("news", "rss", "https://example.test/"))
    save_publication(db, Publication("news", name, name, NOW))
    (pending,) = pending_publications(db, limit=1)
    save_processing_result(
        db,
        pending,
        Story(name, name, "news.tech", 1, 1),
        contribution="original",
        record_update=True,
    )
    return (name, 1)


class Sender:
    def send(self, destination, html):
        return 31

    def send_captioned_media(self, destination, peer, ids, html):
        return (31, 32)


def test_confirmed_album_reaction_is_linked_and_changes_are_recorded(tmp_path):
    from gleanerd.reactions import sync_reactions

    class Reader:
        def __init__(self):
            self.reactions: dict[int, str | None] = {31: None, 32: "👍"}

        def read_reactions(self, destination, ids):
            assert destination == DESTINATION
            assert ids == (31, 32)
            return self.reactions

    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        version = story(db, "first")
        part = DigestPart(
            "news.tech", DESTINATION, "News", 4, (version,), (DESTINATION, (11, 12))
        )
        assert stage_edition(db, "edition", [part], now=NOW)
        assert dispatch_pending(db, Sender(), clock=lambda: NOW).sent == 1
        reader = Reader()
        assert sync_reactions(db, (DESTINATION,), reader, now=NOW).changed == 1
        assert (
            sync_reactions(
                db, (DESTINATION,), reader, now=NOW + timedelta(minutes=5)
            ).changed
            == 0
        )
        reader.reactions = {31: None}
        assert (
            sync_reactions(
                db, (DESTINATION,), reader, now=NOW + timedelta(minutes=10)
            ).changed
            == 0
        )
        reader.reactions = {31: None, 32: None}
        assert (
            sync_reactions(
                db, (DESTINATION,), reader, now=NOW + timedelta(minutes=15)
            ).changed
            == 1
        )
        rows = db.execute("""
            SELECT t.story_id, t.number, r.message_id, r.reaction
            FROM telegram_reaction_observations r JOIN telegram_reaction_targets t USING (destination, message_id)
            ORDER BY r.id
            """).fetchall()
        assert [tuple(row) for row in rows] == [
            ("first", 1, 32, "👍"),
            ("first", 1, 32, None),
        ]


def test_shared_message_has_no_article_reaction_target(tmp_path):
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        versions = (story(db, "first"), story(db, "second"))
        part = DigestPart("news.tech", DESTINATION, "Grouped", 7, versions)
        assert stage_edition(db, "edition", [part], now=NOW)
        assert dispatch_pending(db, Sender(), clock=lambda: NOW).sent == 1
        assert (
            db.execute("SELECT count(*) FROM telegram_reaction_targets").fetchone()[0]
            == 0
        )


def test_reader_failure_does_not_block_regular_export(tmp_path):
    from gleanerd.app import export_digest

    class Reader(Sender):
        calls = 0

        def read_reactions(self, destination, ids):
            self.calls += 1
            raise RetryDelivery("fixture")

        def send(self, destination, html):
            return 32

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        f'[telegram.folders.news]\ntitle = "News"\n[telegram.folders.news.topics.tech]\n[export.telegram]\n[telegram.folders.news.topics.tech.telegram]\nchannel = {DESTINATION}\n'
    )
    config = load_config(config_path)
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        first = DigestPart("news.tech", DESTINATION, "First", 5, (story(db, "first"),))
        assert stage_edition(db, "first", [first], now=NOW)
        assert dispatch_pending(db, Sender(), clock=lambda: NOW).sent == 1
        second = DigestPart(
            "news.tech", DESTINATION, "Second", 6, (story(db, "second"),)
        )
        assert stage_edition(db, "second", [second], now=NOW)
    reader = Reader()
    assert (
        export_digest(config, data_dir=tmp_path, sender=reader, clock=lambda: NOW).sent
        == 1
    )
    assert reader.calls == 1


def test_undo_retires_test_target_and_keeps_reaction_history(tmp_path):
    from gleanerd.export.test_run import send_test_parts, undo_test_parts
    from gleanerd.reactions import sync_reactions

    class TestSender(Sender):
        def copy_album_messages(self, destination, peer, ids):
            raise AssertionError("This fixture only sends text.")

        def delete_messages(self, destination, ids):
            assert (destination, ids) == (DESTINATION, (31,))

        def read_reactions(self, destination, ids):
            return {31: "👍"}

    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        sender = TestSender()
        part = DigestPart("news.tech", DESTINATION, "News", 4, (story(db, "first"),))
        assert send_test_parts(db, sender, DESTINATION, [part]).sent == 1
        assert sync_reactions(db, (DESTINATION,), sender, now=NOW).changed == 1
        assert undo_test_parts(db, sender) == 1
        assert sync_reactions(db, (DESTINATION,), sender, now=NOW).checked == 0
        assert (
            db.execute(
                "SELECT count(*) FROM telegram_reaction_observations"
            ).fetchone()[0]
            == 1
        )


def test_test_export_waits_for_repeated_pauses_and_resends_the_part(
    tmp_path, monkeypatch
):
    from gleanerd.export import test_run

    waits = []
    monkeypatch.setattr(test_run, "sleep", waits.append)

    class PausingSender(Sender):
        calls = 0

        def send(self, destination, html):
            self.calls += 1
            if self.calls in (2, 3):
                raise RetryDelivery("Wait.", retry_after=3600 * self.calls)
            return 40 + self.calls

        def delete_messages(self, destination, ids):
            pass

    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        parts = [
            DigestPart("news.tech", DESTINATION, name, 4, (story(db, name),))
            for name in ("first", "second")
        ]
        sender = PausingSender()
        assert test_run.send_test_parts(db, sender, DESTINATION, parts).sent == 2
        assert waits == [7200, 10800]
        assert [
            json.loads(row[0])
            for row in db.execute(
                "SELECT message_ids FROM telegram_test_parts ORDER BY part_number"
            )
        ] == [[41], [44]]


def test_failed_reaction_read_names_the_channel_and_its_reason(tmp_path):
    from gleanerd.reactions import sync_reactions

    class Reader:
        def read_reactions(self, destination, ids):
            raise RetryDelivery(
                "Telegram MTProto could not read the channel "
                "(get_messages: ChannelPrivateError)."
            )

    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        part = DigestPart(
            "news.tech",
            DESTINATION,
            "News",
            4,
            (story(db, "first"),),
            (DESTINATION, (11, 12)),
        )
        assert stage_edition(db, "edition", [part], now=NOW)
        assert dispatch_pending(db, Sender(), clock=lambda: NOW).sent == 1
        result = sync_reactions(db, (DESTINATION,), Reader(), now=NOW)

    assert result.failed_channels == 1
    ((destination, reason, pending),) = result.failures
    assert destination == DESTINATION
    assert pending == 2
    assert reason.startswith("RetryDelivery: ")
    assert "ChannelPrivateError" in reason


def _sent_part(db, destination, name):
    part = DigestPart(
        "news.tech", destination, "News", 4, (story(db, name),), (destination, (11, 12))
    )
    assert stage_edition(db, name, [part], now=NOW)
    assert dispatch_pending(db, Sender(), clock=lambda: NOW).sent == 1


def test_a_short_telegram_wait_is_waited_out_and_the_channel_read_again(tmp_path):
    from gleanerd.reactions import sync_reactions

    class Reader:
        def __init__(self):
            self.calls = 0

        def read_reactions(self, destination, ids):
            self.calls += 1
            if self.calls == 1:
                raise RetryDelivery("Telegram asked to wait 15 s.", retry_after=15)
            return {31: "👍"}

    waits = []
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        _sent_part(db, DESTINATION, "first")
        result = sync_reactions(
            db, (DESTINATION,), Reader(), now=NOW, sleep=waits.append
        )

    assert waits == [15]
    assert (result.changed, result.failed_channels) == (1, 0)


def test_a_long_telegram_wait_leaves_the_other_channels_for_later(tmp_path):
    from gleanerd.reactions import sync_reactions

    other = DESTINATION - 1
    asked = []

    class Reader:
        def read_reactions(self, destination, ids):
            asked.append(destination)
            raise RetryDelivery("Telegram asked to wait 600 s.", retry_after=600)

    waits = []
    with closing(open_database(tmp_path / "test.sqlite3")) as db:
        _sent_part(db, DESTINATION, "first")
        _sent_part(db, other, "second")
        result = sync_reactions(
            db, (DESTINATION, other), Reader(), now=NOW, sleep=waits.append
        )

    assert (asked, waits) == ([DESTINATION], [])
    assert (result.failed_channels, result.deferred_channels) == (1, 1)
