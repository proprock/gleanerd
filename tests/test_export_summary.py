from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest

from gleanerd.app import export_digest
from gleanerd.config import load_config
from gleanerd.export.delivery import stage_edition
from gleanerd.export.telegram import (
    DigestPart,
    RejectDelivery,
    RetryDelivery,
    UncertainDelivery,
)
from gleanerd.publications import Publication
from gleanerd.storage import (
    Source,
    Story,
    mark_export_deleted,
    open_database,
    pending_publications,
    record_problem,
    record_processing_time,
    save_processing_result,
    save_publication,
    save_source,
)

pytestmark = pytest.mark.export_close

# decision_log records real time, so the export clock follows it.
NOW = datetime.now(UTC) + timedelta(minutes=1)
DESTINATION = -1001234567890


def _story(db, name, *, repeat_of=None, topic="news.tech", relevance=1):
    save_source(db, Source("news", "rss", "https://example.test/"))
    save_publication(db, Publication("news", name, name, NOW))
    (pending,) = pending_publications(db, limit=1)
    if repeat_of is not None:
        save_processing_result(
            db,
            pending,
            Story(repeat_of, repeat_of, topic, relevance, 1),
            contribution="repeat",
        )
        return None
    save_processing_result(
        db,
        pending,
        Story(name, name, topic, relevance, 1),
        contribution="original",
        record_update=True,
    )
    # A selection logs the original's decision, as the pipeline does.
    db.execute(
        """INSERT INTO story_selections
        (story_id, update_number, profile_key, secondary_tags, reason)
        VALUES (?, 1, 'fixture', '[]', 'fixture')""",
        (name,),
    )
    return (name, 1)


def _config(tmp_path, extra=""):
    path = tmp_path / "config.toml"
    path.write_text(
        f'[telegram.folders.news]\ntitle = "News"\n[sources.news]\nkind = "rss"\nurl = "https://example.test/news"\nenabled = false\nprocessing = "disabled"\nfolder = "news"\n[telegram.folders.news.topics.tech]\n[export.telegram]\n{extra}\n'
        f"[telegram.folders.news.topics.tech.telegram]\nchannel = {DESTINATION}\n"
    )
    return load_config(path)


class Reader:
    def __init__(self, *, reject=False):
        self.sent = []
        self.marked = []
        self.reject = reject

    def send(self, destination, html):
        if self.reject:
            raise RejectDelivery("fixture")
        self.sent.append(html)
        return 100 + len(self.sent)

    def mark_unread(self, destination):
        self.marked.append(destination)


class Bot:
    def __init__(self, failures=(), keyboard_failures=()):
        self.sent = []
        self.keyboards = []
        self.failures = list(failures)
        self.keyboard_failures = list(keyboard_failures)

    def set_keyboard(self, destination, message_id, keyboard):
        if self.keyboard_failures:
            raise self.keyboard_failures.pop(0)
        self.keyboards.append((destination, message_id, keyboard))

    def send(self, destination, html):
        if self.failures:
            raise self.failures.pop(0)
        self.sent.append((destination, html))
        return 900 + len(self.sent)


def _stage(tmp_path, key, names):
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        parts = [
            DigestPart("news.tech", DESTINATION, name, 4, (_story(db, name),))
            for name in names
        ]
        assert stage_edition(db, key, parts, now=NOW)


def _export(tmp_path, config, reader, bot):
    return export_digest(
        config, data_dir=tmp_path, clock=lambda: NOW, sender=reader, bot=bot
    )


def test_export_posts_one_summary_below_news_and_marks_channel_unread(tmp_path):
    config = _config(tmp_path)
    _stage(tmp_path, "first", ["one", "two"])
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        _story(db, "copy", repeat_of="one")
        _story(db, "dull", relevance=0)
        _story(db, "elsewhere", topic="other")
        _story(db, "elsewhere copy", repeat_of="elsewhere", topic="other")
    reader, bot = Reader(), Bot()

    assert _export(tmp_path, config, reader, bot).sent == 2
    ((destination, html),) = bot.sent
    assert destination == DESTINATION
    assert "Input: 4" in html
    assert "Duplicates: 1" in html
    assert "Rejected: 1" in html
    assert "Exported: 2" in html
    assert html.endswith("\n\nUnread: 2 of 2 (1 batch)")
    assert reader.marked == [DESTINATION]

    _export(tmp_path, config, reader, bot)
    assert len(bot.sent) == 1
    assert reader.marked == [DESTINATION]


def test_topics_sharing_a_channel_get_one_summary(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        f'[telegram.folders.news]\ntitle = "News"\n[sources.news]\nkind = "rss"\nurl = "https://example.test/news"\nenabled = false\nprocessing = "disabled"\nfolder = "news"\n[telegram.folders.news.topics.tech.telegram]\nchannel = {DESTINATION}\n'
        f"[telegram.folders.news.topics.games.telegram]\nchannel = {DESTINATION}\n"
    )
    config = load_config(path)
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        parts = [
            DigestPart(topic, DESTINATION, topic, 4, (_story(db, topic, topic=topic),))
            for topic in ("news.tech", "news.games")
        ]
        assert stage_edition(db, "shared", parts, now=NOW)
    reader, bot = Reader(), Bot()

    assert _export(tmp_path, config, reader, bot).sent == 2
    ((destination, html),) = bot.sent
    assert destination == DESTINATION
    assert "Input: 2" in html
    assert "Exported: 2" in html
    assert html.count("Unread:") == 1
    assert reader.marked == [DESTINATION]


def test_next_summary_counts_only_since_the_previous_export(tmp_path):
    config = _config(tmp_path)
    reader, bot = Reader(), Bot()
    _stage(tmp_path, "first", ["one"])
    _export(tmp_path, config, reader, bot)
    _stage(tmp_path, "second", ["two"])
    later = NOW + timedelta(minutes=1)
    export_digest(
        config, data_dir=tmp_path, clock=lambda: later, sender=reader, bot=bot
    )

    assert "Input: 1" in bot.sent[0][1]
    # Nothing came in since the first export, so the line is left out.
    assert "Input:" not in bot.sent[1][1]
    assert "Duplicates:" not in bot.sent[0][1]
    assert bot.sent[1][1].endswith("Unread: 2 of 2 (2 batches)")
    assert reader.marked == [DESTINATION, DESTINATION]


def test_disabled_summary_still_marks_channel_unread(tmp_path):
    config = _config(tmp_path, "summary = false")
    _stage(tmp_path, "first", ["one", "two"])
    reader, bot = Reader(), Bot()

    _export(tmp_path, config, reader, bot)
    assert bot.sent == []
    from gleanerd.export.bot import summary_keyboard

    assert bot.keyboards == [
        (DESTINATION, 102, summary_keyboard("https://t.me/c/1234567890/101"))
    ]
    assert reader.marked == [DESTINATION]
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        row = db.execute(
            "SELECT summary_html, summary_message_id, summary_status FROM channel_exports"
        ).fetchone()
        assert tuple(row) == (None, 102, "sent")
    _export(tmp_path, config, reader, bot)
    assert len(bot.keyboards) == 1


def test_top_opens_the_oldest_message_of_the_exports_not_deleted(tmp_path):
    config = _config(tmp_path, "summary = false")
    reader, bot = Reader(), Bot()

    def export(key):
        _stage(tmp_path, key, [key])
        _export(tmp_path, config, reader, bot)
        return bot.keyboards[-1][2]["inline_keyboard"][0][0]["url"]

    assert export("first") == "https://t.me/c/1234567890/101"
    assert export("second") == "https://t.me/c/1234567890/101"
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        mark_export_deleted(db, DESTINATION, "first", (101,), NOW.isoformat())
    assert export("third") == "https://t.me/c/1234567890/102"


def test_problem_notice_not_duplicated_when_buttons_retry(tmp_path):
    config = _config(tmp_path, "summary = false\nreport_problems = true")
    _stage(tmp_path, "first", ["one"])
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        record_problem(
            db,
            "send_backoff",
            "Fixture issue",
            occurred_at=NOW,
            destination=DESTINATION,
        )
    reader, bot = Reader(), Bot(keyboard_failures=[UncertainDelivery("fixture")])
    _export(tmp_path, config, reader, bot)
    assert len(bot.sent) == 1
    assert bot.sent[0][1].startswith("<b>Problems</b>")
    assert "Export summary" not in bot.sent[0][1]
    assert bot.keyboards == []
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        row = db.execute(
            "SELECT summary_status, problem_status, problem_message_id FROM channel_exports"
        ).fetchone()
        assert tuple(row) == ("pending", "sent", 901)
    _export(tmp_path, config, reader, bot)
    assert len(bot.sent) == 1
    assert bot.keyboards[0][:2] == (DESTINATION, 101)


def test_rejected_problem_notice_still_attaches_buttons(tmp_path):
    config = _config(tmp_path, "summary = false\nreport_problems = true")
    _stage(tmp_path, "first", ["one"])
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        record_problem(
            db,
            "send_backoff",
            "Fixture issue",
            occurred_at=NOW,
            destination=DESTINATION,
        )
    reader, bot = Reader(), Bot(failures=[RejectDelivery("fixture")])
    _export(tmp_path, config, reader, bot)
    assert bot.sent == []
    assert bot.keyboards[0][:2] == (DESTINATION, 101)
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        row = db.execute(
            "SELECT summary_status, problem_status FROM channel_exports"
        ).fetchone()
        assert tuple(row) == ("sent", "rejected")


def test_failed_summary_is_retried_once_without_delaying_unread_mark(tmp_path):
    config = _config(tmp_path)
    _stage(tmp_path, "first", ["one"])
    reader, bot = Reader(), Bot([RetryDelivery("fixture")])

    _export(tmp_path, config, reader, bot)
    assert bot.sent == []
    assert reader.marked == [DESTINATION]
    _export(tmp_path, config, reader, bot)
    _export(tmp_path, config, reader, bot)
    assert len(bot.sent) == 1
    assert reader.marked == [DESTINATION]


def test_export_without_confirmed_news_has_no_summary_or_mark(tmp_path):
    config = _config(tmp_path)
    _stage(tmp_path, "first", ["one"])
    reader, bot = Reader(reject=True), Bot()

    assert _export(tmp_path, config, reader, bot).rejected == 1
    assert bot.sent == []
    assert reader.marked == []


def test_test_export_summary_is_undone_with_its_news(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from gleanerd.app import export_test_digest, undo_test_digest
    from gleanerd.preferences import select_stories

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        f'[telegram.folders.news]\ntitle = "News"\n[sources.news]\nkind = "rss"\nurl = "https://example.test/news"\nenabled = false\nprocessing = "disabled"\nfolder = "news"\n'
        f'[telegram.folders.news.topics.tech]\nkeywords = ["python"]\n'
        f"[telegram.folders.news.topics.tech.telegram]\nchannel = {DESTINATION}\n"
    )
    config = load_config(config_path)
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        save_source(db, Source("news", "telegram", "123", title="Fixture"))
        for index in (1, 2):
            text = f"Python news {index}"
            save_publication(
                db,
                Publication(
                    "news", str(index), text, NOW, f"https://t.me/fixture/{index}"
                ),
            )
            (item,) = pending_publications(db, limit=1)
            save_processing_result(
                db,
                item,
                Story(str(index), text, "", 0, 1),
                contribution="original",
                record_update=True,
            )
        assert select_stories(db, config, client=None, limit=5) == 2

    class TestReader(Reader):
        def __init__(self):
            super().__init__()
            self.deleted = []

        def delete_messages(self, destination, ids):
            self.deleted.extend(ids)

    reader, bot = TestReader(), Bot()

    @contextmanager
    def open_sender(data_dir, destinations):
        yield reader

    monkeypatch.setattr("gleanerd.app.open_mtproto_sender", open_sender)
    monkeypatch.setattr("gleanerd.app.BotSender", lambda token: bot)
    monkeypatch.setenv("GLEANERD_TELEGRAM_BOT_TOKEN", "1:fixture")

    assert export_test_digest(config, "news.tech", data_dir=tmp_path).sent == 2
    ((_, html),) = bot.sent
    assert "Exported: 2" in html
    assert reader.marked == [DESTINATION]
    assert undo_test_digest(data_dir=tmp_path) == 3
    assert sorted(reader.deleted) == [101, 102, 901]
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        assert db.execute("SELECT count(*) FROM channel_exports").fetchone()[0] == 0


def test_summary_reports_processing_time_and_sets_the_unread_line_apart(tmp_path):
    config = _config(tmp_path)
    _stage(tmp_path, "first", ["one", "two"])
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        ids = [row[0] for row in db.execute("SELECT id FROM publications")]
        for publication_id, elapsed_ms in zip(ids, (25_000, 40_000)):
            record_processing_time(db, publication_id, 1, elapsed_ms)
    reader, bot = Reader(), Bot()

    _export(tmp_path, config, reader, bot)
    ((_, html),) = bot.sent
    assert "Processing: 2 publications in 1 min 5 s, 32.5 s each, longest 40 s" in html
    assert "longest 40 s\n\nUnread: 2 of 2 (1 batch)" in html


def test_a_late_summary_stays_above_the_next_exports_news(tmp_path):
    config = _config(tmp_path)
    order = []

    class OrderedReader(Reader):
        def send(self, destination, html):
            order.append(html)
            return super().send(destination, html)

    class OrderedBot(Bot):
        def send(self, destination, html):
            message_id = super().send(destination, html)
            order.append(f"summary {message_id}")
            return message_id

    reader, bot = OrderedReader(), OrderedBot([RetryDelivery("fixture")])
    _stage(tmp_path, "first", ["one"])
    _export(tmp_path, config, reader, bot)
    _stage(tmp_path, "second", ["two"])
    _export(tmp_path, config, reader, bot)

    assert order == ["one", "summary 901", "two", "summary 902"]


def test_a_read_export_no_longer_counts_as_unread(tmp_path):
    config = _config(tmp_path)
    reader, bot = Reader(), Bot()
    _stage(tmp_path, "first", ["one", "two"])
    _export(tmp_path, config, reader, bot)
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        db.execute("UPDATE channel_exports SET read_at = 'now'")
        db.commit()
    _stage(tmp_path, "second", ["three"])
    _export(tmp_path, config, reader, bot)

    assert bot.sent[1][1].endswith("Unread: 1 of 3 (1 batch)")


def test_batch_size_caps_the_parts_sent_per_export(tmp_path):
    config = _config(tmp_path, "batch_size = 1")
    _stage(tmp_path, "first", ["one", "two"])
    reader, bot = Reader(), Bot()

    assert config.export_batch == 1
    assert _export(tmp_path, config, reader, bot).sent == 1
    assert _export(tmp_path, config, reader, bot).sent == 1
    assert reader.sent == ["one", "two"]


def _problem(tmp_path, message, destination=None):
    from gleanerd.storage import record_problem

    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        record_problem(
            db, "send_backoff", message, occurred_at=NOW, destination=destination
        )
        db.commit()


def test_problems_appear_once_in_their_channels_next_summary(tmp_path):
    config = _config(tmp_path, "report_problems = true")
    reader, bot = Reader(), Bot()
    _problem(tmp_path, "Elsewhere.", destination=-1009)
    _problem(tmp_path, "Could not connect.", destination=DESTINATION)
    _problem(tmp_path, "Could not connect again.", destination=DESTINATION)
    _problem(tmp_path, "Unscoped.")
    _stage(tmp_path, "first", ["one"])
    _export(tmp_path, config, reader, bot)
    _stage(tmp_path, "second", ["two"])
    _export(tmp_path, config, reader, bot)

    first, second = (html for _, html in bot.sent)
    assert (
        "<b>Problems</b>\nSending retried with a growing pause ×3. Last: Unscoped.\n"
    ) in first
    assert "Elsewhere." not in first
    assert first.index("Problems") < first.index("Unread:")
    assert "Problems" not in second


def test_problems_stay_out_of_summaries_by_default(tmp_path):
    config = _config(tmp_path)
    reader, bot = Reader(), Bot()
    _problem(tmp_path, "Could not connect.", destination=DESTINATION)
    _stage(tmp_path, "first", ["one"])
    _export(tmp_path, config, reader, bot)

    ((_, html),) = bot.sent
    assert "Problems" not in html


def test_controls_use_last_confirmed_album_member(tmp_path):
    from gleanerd.export.summary import close_exports, record_finished_editions

    _stage(tmp_path, "first", ["one", "two"])
    reader, bot = Reader(), Bot()
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        db.execute(
            "UPDATE deliveries SET status='sent', message_id=103, message_ids='[103,104,105]' WHERE rowid=(SELECT max(rowid) FROM deliveries)"
        )
        db.execute(
            "UPDATE deliveries SET status='sent', message_id=101, message_ids='[101,102]' WHERE rowid=(SELECT min(rowid) FROM deliveries)"
        )
        record_finished_editions(db, {"news.tech": DESTINATION}, now=NOW, summary=False)
        assert close_exports(db, reader, bot) == ()
    assert bot.sent == []
    assert bot.keyboards[0][:2] == (DESTINATION, 105)


def test_editing_identical_buttons_is_idempotent(monkeypatch):
    from gleanerd.export.bot import BotSender

    def unchanged(*args, **kwargs):
        raise RejectDelivery("Bad Request: message is not modified")

    monkeypatch.setattr(BotSender, "_request", unchanged)
    BotSender("123:test").set_keyboard(DESTINATION, 101, {})
