from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from telethon.tl.types import (
    Channel,
    ChatPhotoEmpty,
    Message,
    MessageMediaPhoto,
    PeerChannel,
)

from gleanerd.app import export_digest, preview_telegram
from gleanerd.config import Config
from gleanerd.export.telegram import RetryDelivery
from gleanerd.model import ModelClient, ModelDecision, ModelSettings
from gleanerd.preferences import select_stories
from gleanerd.processing.pipeline import process_batch
from gleanerd.sources.telegram import publication_from_message
from gleanerd.storage import Source, open_database, save_publication, save_source

NOW = datetime(2026, 12, 12, tzinfo=UTC)
CONFIG = Config(
    sources={"news": {}},
    topics={"space": {"keywords": ["telescope"]}},
    destinations={"space": -1001234567890},
)


def member(n, text="", channel=12, protected=False, at=NOW):
    event = Message(
        n,
        PeerChannel(channel),
        NOW,
        text,
        grouped_id=44,
        media=MessageMediaPhoto(),
        noforwards=protected,
        edit_date=at,
    )
    mapped = publication_from_message(
        "news" if channel == 12 else "other",
        Channel(channel, "Test", ChatPhotoEmpty(), NOW, broadcast=True),
        event,
        at,
    )
    assert mapped is not None
    return mapped


class Client(ModelClient):
    def choose_topic(self, source, topics):
        return next(iter(topics)), "Fixture topic."

    def compare(self, incoming, candidates, **kwargs):
        assert incoming.text == "A correction.\n\nTelescope."
        return ModelDecision("correction", next(iter(candidates)), (incoming.id,))

    def _complete(self, stage, instructions, data, **kwargs):
        raise AssertionError("Unexpected inference")


def process(db, now=NOW + timedelta(seconds=30)):
    client = Client(ModelSettings("http://127.0.0.1:8080/v1", "fixture"))
    return process_batch(db, CONFIG, client, now=now, limit=20).processed


def test_settled_album_retains_media_flag(tmp_path):
    from gleanerd.albums import ready_publications

    with closing(open_database(tmp_path / "db")) as db, db:
        save_source(db, Source("news", "telegram", "12"))
        save_publication(db, member(1, "Telescope."))
        save_publication(db, member(2))
        (album,) = ready_publications(db, NOW + timedelta(seconds=30))
        assert album.has_media is True


def test_out_of_order_album_survives_restart_and_captionless_members(tmp_path):
    path = tmp_path / "db"
    with closing(open_database(path)) as db:
        save_source(db, Source("news", "telegram", "12"))
        save_publication(db, member(5, "Telescope."))
        assert process(db, NOW) == 0
    with closing(open_database(path)) as db:
        save_publication(db, member(3))
        save_publication(db, member(4, "A discovery."))
        assert process(db) == 1
        assert (
            db.execute("SELECT text FROM publications").fetchone()[0]
            == "A discovery.\n\nTelescope."
        )
        assert not save_publication(db, member(4, "A discovery."))
        save_publication(db, member(6))
        assert process(db) == 0
        assert db.execute("SELECT count(*) FROM publications").fetchone()[0] == 1
        save_publication(db, member(4, "A correction.", at=NOW + timedelta(minutes=1)))
        process(db, NOW + timedelta(minutes=2))
        assert (
            db.execute("SELECT text FROM publications").fetchone()[0]
            == "A correction.\n\nTelescope."
        )


def test_captionless_album_waits_for_caption_and_is_channel_scoped(tmp_path):
    with closing(open_database(tmp_path / "db")) as db:
        for sid, number in [("news", "12"), ("other", "15")]:
            save_source(db, Source(sid, "telegram", number))
        save_publication(db, member(1))
        save_publication(db, member(1, "Other", 15))
        assert process(db) == 1
        save_publication(db, member(2, "Telescope."))
        assert process(db) == 1
        assert {
            tuple(r) for r in db.execute("select source_id,text from publications")
        } == {("news", "Telescope."), ("other", "Other")}


def seed(path, protected=False):
    with closing(open_database(path)) as db:
        save_source(db, Source("news", "telegram", "12"))
        for n in (3, 1, 2):
            save_publication(
                db, member(n, "Telescope." if n == 3 else "", protected=protected)
            )
        assert process(db) == 1
        assert select_stories(db, CONFIG, client=None, limit=10) == 1


class Sender:
    def __init__(self, *, retry_first=False):
        self.texts = []
        self.media = []
        self.captions = []
        self.retry_first = retry_first

    def send(self, dest, html):
        self.texts.append(html)
        return 11

    def send_captioned_media(self, dest, peer, ids, html):
        self.media.append((dest, peer, ids))
        self.captions.append(html)
        if self.retry_first and len(self.media) == 1:
            raise RetryDelivery("Retry.")
        return tuple(range(12, 12 + len(ids)))


def test_captioned_album_retry_sends_the_article_once(tmp_path):
    seed(tmp_path / "gleanerd.sqlite3")
    sender = Sender(retry_first=True)
    preview = preview_telegram(CONFIG, data_dir=tmp_path, now=NOW)
    assert any("https://t.me/c/12/3" in p.html for p in preview)
    first = export_digest(CONFIG, data_dir=tmp_path, clock=lambda: NOW, sender=sender)
    assert first.sent == 0 and first.retried == 1
    for _ in range(2):
        export_digest(
            CONFIG,
            data_dir=tmp_path,
            clock=lambda: NOW + timedelta(hours=1),
            sender=sender,
        )
    assert not sender.texts and "https://t.me/c/12/3" in sender.captions[-1]
    assert sender.media == [(-1001234567890, -1000000000012, (1, 2, 3))] * 2


def test_protected_album_only_exports_text_and_link(tmp_path):
    seed(tmp_path / "gleanerd.sqlite3", protected=True)
    sender = Sender()
    export_digest(
        CONFIG,
        data_dir=tmp_path,
        clock=lambda: NOW,
        sender=sender,
    )
    assert len(sender.texts) == 1 and "https://t.me/c/12/3" in sender.texts[0]
    assert not sender.media


def test_exact_album_copy_attaches_to_existing_unsent_story(tmp_path):
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        save_source(db, Source("other", "telegram", "15"))
        save_publication(db, replace(member(7, "Telescope.", 15), album=None))
        assert process(db) == 1
    seed(tmp_path / "gleanerd.sqlite3")
    sender = Sender()
    export_digest(CONFIG, data_dir=tmp_path, clock=lambda: NOW, sender=sender)
    assert not sender.texts
    assert sender.media == [(-1001234567890, -1000000000012, (1, 2, 3))]


def test_album_suppression_prevents_copy_and_delivery(tmp_path):
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        save_source(db, Source("news", "telegram", "12"))
        save_publication(db, member(1))
        save_publication(db, member(2, "Sponsored telescope buy now."))
        assert process(db) == 1
        # Without a model only a keyword routes; none matches here.
        config = replace(CONFIG, topics={"space": {"keywords": ["galaxy"]}})
        assert select_stories(db, config, client=None, limit=1) == 1
    sender = Sender()
    assert (
        export_digest(CONFIG, data_dir=tmp_path, clock=lambda: NOW, sender=sender).sent
        == 0
    )
    assert not sender.texts and not sender.media


def test_unconfirmed_text_never_sends_or_retries_its_album(tmp_path):
    from gleanerd.export.telegram import UncertainDelivery

    class Interrupted(Sender):
        def send_captioned_media(self, dest, peer, ids, html):
            self.media.append((dest, peer, ids))
            raise UncertainDelivery("Lost confirmation.")

    seed(tmp_path / "gleanerd.sqlite3")
    sender = Interrupted()
    for _ in range(2):
        export_digest(CONFIG, data_dir=tmp_path, clock=lambda: NOW, sender=sender)
    assert len(sender.media) == 1 and not sender.texts


def test_archived_album_keeps_caption_and_rechecks_protection(tmp_path):
    path = tmp_path / "gleanerd.sqlite3"
    seed(path)
    sender = Sender()
    export_digest(CONFIG, data_dir=tmp_path, clock=lambda: NOW, sender=sender)
    later = NOW + timedelta(hours=1)
    with closing(open_database(path)) as db:
        assert not save_publication(db, member(3, "Changed.", at=later))
        assert not save_publication(db, member(4, at=later))
        save_publication(db, member(3, "Changed.", protected=True, at=later))
        assert process(db, later + timedelta(minutes=1)) == 0
        assert (
            db.execute(
                "SELECT caption FROM telegram_album_members WHERE message_id=3"
            ).fetchone()[0]
            == "Telescope."
        )
    export_digest(CONFIG, data_dir=tmp_path, clock=lambda: later, sender=sender)
    assert len(sender.media) == 1 and not sender.texts


def test_debug_export_rolls_back_text_and_every_album_item(tmp_path):
    from gleanerd.app import export_test_digest, undo_test_digest

    seed(tmp_path / "gleanerd.sqlite3")
    sender = DebugSender()
    for _ in range(2):
        result = export_test_digest(
            CONFIG, "space", data_dir=tmp_path, sender=sender, media_only=True
        )
        assert (result.sent, result.uncertain, result.rejected) == (1, 0, 0)
        assert undo_test_digest(data_dir=tmp_path, sender=sender) == 3

    assert sender.sent == [12, 14, 19] * 2
    assert sender.deleted == [12, 14, 19] * 2
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        assert db.execute("SELECT COUNT(*) FROM telegram_test_parts").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0] == 0
        assert db.execute("SELECT shown_at FROM story_updates").fetchone()[0] is None


def test_debug_export_rolls_back_confirmed_items_of_a_partial_album(tmp_path):
    from gleanerd.app import export_test_digest, undo_test_digest

    seed(tmp_path / "gleanerd.sqlite3")
    sender = DebugSender(album=(12, 14))
    result = export_test_digest(CONFIG, "space", data_dir=tmp_path, sender=sender)
    assert (result.sent, result.uncertain) == (0, 1)
    assert undo_test_digest(data_dir=tmp_path, sender=sender) == 2
    assert sender.deleted == [12, 14]


def test_debug_undo_retries_only_rows_telegram_has_not_confirmed(tmp_path):
    import pytest

    from gleanerd.app import export_test_digest, undo_test_digest
    from gleanerd.config import ConfigError

    seed(tmp_path / "gleanerd.sqlite3")
    sender = DebugSender()
    export_test_digest(CONFIG, "space", data_dir=tmp_path, sender=sender)
    sender.fail_delete = True
    with pytest.raises(ConfigError, match="undo"):
        undo_test_digest(data_dir=tmp_path, sender=sender)
    with pytest.raises(ConfigError, match="undo"):
        export_test_digest(CONFIG, "space", data_dir=tmp_path, sender=sender)
    sender.fail_delete = False
    assert undo_test_digest(data_dir=tmp_path, sender=sender) == 3
    assert sender.deleted == [12, 14, 19]


def test_debug_undo_retains_unconfirmed_sends_for_manual_review(tmp_path):
    import pytest

    from gleanerd.app import export_test_digest, undo_test_digest
    from gleanerd.config import ConfigError

    seed(tmp_path / "gleanerd.sqlite3")
    sender = DebugSender(lose_album_confirmation=True)
    assert export_test_digest(
        CONFIG, "space", data_dir=tmp_path, sender=sender
    ).uncertain
    with pytest.raises(ConfigError, match="confirm-test-removed"):
        undo_test_digest(data_dir=tmp_path, sender=sender)
    assert sender.deleted == []
    undo_test_digest(data_dir=tmp_path, confirmed_removed=True)
    assert (
        export_test_digest(
            CONFIG, "space", data_dir=tmp_path, sender=DebugSender()
        ).sent
        == 1
    )


class DebugSender:
    def __init__(self, album=(12, 14, 19), *, lose_album_confirmation=False):
        self.album = album
        self.lose_album_confirmation = lose_album_confirmation
        self.sent = []
        self.deleted = []
        self.fail_delete = False

    def send(self, destination, html):
        assert destination == CONFIG.destinations["space"]
        assert "Telescope." in html
        self.sent.append(11)
        return 11

    def send_captioned_media(self, destination, peer, ids, html):
        from gleanerd.export.telegram import UncertainDelivery

        assert destination == CONFIG.destinations["space"]
        assert "Telescope." in html
        assert (peer, ids) == (-1000000000012, (1, 2, 3))
        if self.lose_album_confirmation:
            raise UncertainDelivery("Response lost")
        self.sent.extend(self.album)
        return self.album

    def delete_messages(self, destination, ids):
        assert destination == CONFIG.destinations["space"]
        if self.fail_delete:
            raise RetryDelivery("Retry")
        self.deleted.extend(ids)


@pytest.mark.parametrize("test_run", [True, False])
@pytest.mark.parametrize("debug", [False, True])
def test_single_media_keeps_first_album_item_with_original_link(
    tmp_path, test_run, debug
):
    from gleanerd.app import export_test_digest
    from gleanerd.config import load_config

    path = tmp_path / "config.toml"
    path.write_text("[export.telegram]\nsingle_media = true\n")
    options = load_config(path)
    config = replace(
        CONFIG,
        single_media=options.single_media,
        telegram_debug=debug,
    )
    seed(tmp_path / "gleanerd.sqlite3")

    calls = []

    class CaptionSender(DebugSender):
        def send(self, destination, html):
            if debug and "ID:" in html:
                assert destination == CONFIG.destinations["space"]
                return 102
            return super().send(destination, html)

        def send_captioned_media(self, destination, peer, ids, html):
            calls.append((destination, peer, ids, html))
            return (101,)

    sender = CaptionSender()
    result = (
        export_test_digest(config, "space", data_dir=tmp_path, sender=sender)
        if test_run
        else export_digest(config, data_dir=tmp_path, clock=lambda: NOW, sender=sender)
    )
    assert (result.sent, result.uncertain, result.rejected) == (2 if debug else 1, 0, 0)
    ((destination, peer, ids, caption),) = calls
    assert (destination, peer, ids) == (
        CONFIG.destinations["space"],
        -1000000000012,
        (1,),
    )
    assert "Telescope." in caption and "https://t.me/c/12/3" in caption


def test_test_export_restores_remembered_label_for_the_same_links(tmp_path):
    import json

    from gleanerd.app import export_test_digest, undo_test_digest

    class Labeling(DebugSender):
        def __init__(self):
            super().__init__()
            self.reactions = []

        def set_reactions(self, destination, message_id, reactions):
            self.reactions.append((message_id, reactions))

    seed(tmp_path / "gleanerd.sqlite3")
    sender = Labeling()
    memory = tmp_path / "labels.json"
    export_test_digest(
        CONFIG, "space", data_dir=tmp_path, sender=sender, reaction_memory=memory
    )
    data = json.loads(memory.read_text())
    assert [m["message_id"] for m in data["messages"]] == [12]
    assert not sender.reactions
    data["messages"][0]["reactions"] = ["👍"]
    memory.write_text(json.dumps(data))
    undo_test_digest(data_dir=tmp_path, sender=sender)

    sender.album = (21, 22, 23)
    export_test_digest(
        CONFIG, "space", data_dir=tmp_path, sender=sender, reaction_memory=memory
    )
    assert sender.reactions == [(21, ("👍",))]


def test_test_export_can_skip_stories_already_labeled(tmp_path):
    import json

    from gleanerd.app import export_test_digest, undo_test_digest

    class Labeling(DebugSender):
        def set_reactions(self, destination, message_id, reactions):
            raise AssertionError("A skipped story has nothing to restore.")

    seed(tmp_path / "gleanerd.sqlite3")
    sender = Labeling()
    memory = tmp_path / "labels.json"
    export_test_digest(
        CONFIG, "space", data_dir=tmp_path, sender=sender, reaction_memory=memory
    )
    data = json.loads(memory.read_text())
    data["messages"][0]["reactions"] = ["👍"]
    memory.write_text(json.dumps(data))
    undo_test_digest(data_dir=tmp_path, sender=sender)
    sent = len(sender.sent)

    result = export_test_digest(
        CONFIG,
        "space",
        data_dir=tmp_path,
        sender=sender,
        reaction_memory=memory,
        skip_labeled=True,
    )
    assert result.sent == 0
    assert len(sender.sent) == sent
