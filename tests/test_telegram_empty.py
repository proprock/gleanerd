import asyncio
from contextlib import closing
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

from gleanerd.config import Config
from gleanerd.digest import build_digest_entries
from gleanerd.model import ModelClient, ModelSettings
from gleanerd.preferences import select_stories
from gleanerd.processing.pipeline import process_batch
from gleanerd.sources.telegram import reconcile_history, register_updates
from gleanerd.storage import (
    Source,
    eligible_story_updates,
    open_database,
    pending_publications,
    read_history_cursor,
    save_publication,
    save_source,
)

_DATE = datetime(2026, 12, 1, tzinfo=UTC)
_EDIT = _DATE + timedelta(minutes=1)
_CHANNEL = Channel(1234, "Fixture", ChatPhotoEmpty(), _DATE, broadcast=True)
_CONFIG = Config(
    sources={"news": {"processing": "local"}},
    topics={"science": {"terms": ["telescope"]}},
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

    async def get_messages(self, channel, *, limit, min_id, reverse):
        assert channel is _CHANNEL and reverse
        return [post for post in self.messages if post.id > min_id][:limit]

    def recover(self, db):
        return asyncio.run(reconcile_history(self, db, "news", _CHANNEL, page_size=2))


@pytest.fixture
def db(tmp_path):
    with closing(open_database(tmp_path / "test.sqlite3")) as connection:
        save_source(connection, Source("news", "telegram", "1234", cursor="10"))
        yield connection


class _NoInference:
    def open(self, request, *, timeout):
        pytest.fail("Unexpected model request")


def _process(db):
    client = ModelClient(
        ModelSettings("http://127.0.0.1:8080/v1", "fixture"), opener=_NoInference()
    )
    return process_batch(
        db, _CONFIG, client, now=datetime(2099, 1, 1, tzinfo=UTC), limit=10
    ).processed


def test_captioned_album_spanning_history_pages_yields_one_digest_entry(db):
    telegram = _Telegram(
        _photo(11, grouped_id=44, edit_date=_EDIT),
        _photo(12, "Telescope found", grouped_id=44),
        _photo(13, grouped_id=44, edit_date=_EDIT),
        _photo(14, grouped_id=44),
    )
    assert telegram.recover(db) == 4
    assert _process(db) == 1
    assert read_history_cursor(db, "news") == 14
    assert telegram.recover(db) == 0
    assert _process(db) == 0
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
    assert select_stories(db, _CONFIG, client=None, limit=5) == 1
    (entry,) = build_digest_entries(db, _CONFIG, client=None)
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
    assert _process(db) == 2
    assert len({update.story_id for update in eligible_story_updates(db)}) == 2


def test_live_caption_removal_survives_stale_history_replay(db):
    original = _photo(11, "Telescope found", grouped_id=44)
    telegram = _Telegram(original)
    register_updates(
        telegram, {"news": _CHANNEL}, lambda post: save_publication(db, post)
    )
    asyncio.run(telegram.handlers[events.NewMessage](SimpleNamespace(message=original)))
    assert _process(db) == 1
    removed = _photo(11, grouped_id=44, edit_date=_EDIT)
    asyncio.run(
        telegram.handlers[events.MessageEdited](SimpleNamespace(message=removed))
    )
    assert telegram.recover(db) == 0
    assert read_history_cursor(db, "news") == 11
    assert _process(db) == 1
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
    assert _process(db) == 3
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
