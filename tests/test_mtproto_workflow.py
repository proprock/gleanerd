from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from gleanerd.app import export_test_digest, undo_test_digest
from gleanerd.config import ConfigError, load_config
from gleanerd.preferences import select_stories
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


@pytest.mark.parametrize("transport", ["unknown", "user"])
def test_invalid_telegram_transport(tmp_path, transport):
    path = tmp_path / "config.toml"
    path.write_text(f'[export.telegram]\ntransport="{transport}"\n')
    with pytest.raises(ConfigError, match="transport"):
        load_config(path)


@pytest.mark.parametrize("debug", [False, True])
def test_mtproto_exact_test_sample_uses_original_media_and_code(
    tmp_path, monkeypatch, debug
):
    path = tmp_path / "config.toml"
    path.write_text("""
        [topics.tech]
        terms = ["python"]
        [export.telegram]
        transport = "mtproto"
        [export.telegram.channels]
        tech = -1001234567890
    """)
    config = replace(load_config(path), telegram_debug=debug)
    now = datetime(2026, 12, 12, tzinfo=UTC)
    urls = ("https://t.me/fixture/3", "https://t.me/fixture/2")

    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        save_source(db, Source("news", "telegram", "123", title="Fixture"))
        for index in ("1", "2", "3"):
            text = f"Python test {index}"
            save_publication(
                db,
                Publication(
                    "news",
                    index,
                    text,
                    now,
                    original_url=f"https://t.me/fixture/{index}",
                ),
            )
            (item,) = pending_publications(db, limit=1)
            assert save_processing_result(
                db,
                item,
                Story(index, text, "", 0, 1),
                contribution="original",
                record_update=True,
            )
        assert select_stories(db, config, client=None, limit=10) == 3

    class Sender:
        def __init__(self):
            self.parts = []
            self.deleted = []

        def has_standalone(self, peer, mid):
            return mid == 2

        def original_code(self, peer, mid):
            return "print(2 < 3)" if mid == 3 else None

        def send(self, destination, html):
            self.parts.append(html)
            return len(self.parts)

        def send_captioned_media(self, destination, peer, ids, html):
            self.parts.append((peer, ids, html))
            return (len(self.parts),)

        def delete_messages(self, destination, ids):
            self.deleted.extend(ids)

    sender = Sender()
    opened = []

    @contextmanager
    def open_sender(data_dir, destinations):
        opened.append((data_dir, destinations))
        yield sender

    monkeypatch.setattr("gleanerd.app.open_mtproto_sender", open_sender)
    result = export_test_digest(
        config, "tech", sources=urls, with_code=True, data_dir=tmp_path
    )
    assert result.sent == (4 if debug else 2)
    assert "Python test 3" in sender.parts[0]
    assert "<pre>print(2 &lt; 3)</pre>" in sender.parts[0]
    peer, ids, caption = sender.parts[2 if debug else 1]
    assert (peer, ids) == (-1000000000123, (2,))
    assert "Python test 2" in caption
    assert "https://t.me/fixture/2" in caption
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        assert {
            row[0] for row in db.execute("SELECT transport FROM telegram_test_parts")
        } == {"mtproto"}
        assert (
            db.execute(
                "SELECT COUNT(*) FROM story_updates WHERE shown_at IS NOT NULL"
            ).fetchone()[0]
            == 0
        )
    assert undo_test_digest(data_dir=tmp_path) == (4 if debug else 2)
    assert opened == [(tmp_path, (config.destinations["tech"],))] * 2
    assert sender.deleted == ([4, 3, 2, 1] if debug else [2, 1])


def test_normal_export_code_matches_preview_and_is_opt_in(tmp_path, monkeypatch):
    from dataclasses import replace

    from gleanerd.app import export_digest, preview_telegram

    config_path = tmp_path / "config.toml"
    config_path.write_text("""
        [topics.tech]
        terms = ["python"]
        [export.telegram]
        transport = "mtproto"
        include_code = true
        [export.telegram.channels]
        tech = -1001234567890
    """)
    config = load_config(config_path)
    now = datetime(2026, 12, 12, tzinfo=UTC)
    with closing(open_database(tmp_path / "gleanerd.sqlite3")) as db:
        save_source(db, Source("news", "telegram", "123", title="Fixture"))
        text = "Python test announcement."
        save_publication(
            db,
            Publication(
                "news",
                "2",
                text,
                now,
                original_url="https://t.me/fixture/2",
                has_media=False,
            ),
        )
        (item,) = pending_publications(db, limit=1)
        assert save_processing_result(
            db,
            item,
            Story("example", text, "", 0, 1),
            contribution="original",
            record_update=True,
        )
        assert select_stories(db, config, client=None, limit=10) == 1

    sent = []
    code_calls = []

    class Sender:
        def original_code(self, peer, mid):
            code_calls.append((peer, mid))
            return "print(2 < 3)"

        def send(self, destination, html):
            sent.append(html)
            return 101

    @contextmanager
    def open_sender(data_dir, destinations):
        yield Sender()

    monkeypatch.setattr("gleanerd.app.open_mtproto_sender", open_sender)
    (plain,) = preview_telegram(replace(config, include_code=False), data_dir=tmp_path)
    assert "<pre>" not in plain.html
    assert code_calls == []
    (preview,) = preview_telegram(config, data_dir=tmp_path)
    assert "<pre>print(2 &lt; 3)</pre>" in preview.html
    assert "https://t.me/fixture/2" in preview.html
    assert export_digest(config, data_dir=tmp_path, clock=lambda: now).sent == 1
    assert sent == [preview.html]
    assert set(code_calls) == {(-1000000000123, 2)}


def test_cli_exports_story_file_in_exact_order_with_debug_labels(tmp_path, monkeypatch):
    from gleanerd.app import main

    monkeypatch.chdir(tmp_path)
    config = tmp_path / "config.toml"
    config.write_text("""
        [topics.tech]
        [export.telegram]
        transport = "mtproto"
        debug = true
        [export.telegram.channels]
        tech = -1001234567890
    """)
    local = tmp_path / ".local"
    local.mkdir()
    now = datetime(2026, 12, 12, tzinfo=UTC)
    with closing(open_database(local / "gleanerd.sqlite3")) as db:
        save_source(db, Source("news", "telegram", "123", title="Fixture"))
        for name in ("first", "second"):
            save_publication(
                db,
                Publication(
                    "news",
                    name,
                    name,
                    now,
                    original_url=f"https://t.me/fixture/{1 if name == 'first' else 2}",
                ),
            )
            (item,) = pending_publications(db, limit=1)
            assert save_processing_result(
                db,
                item,
                Story(name, name, "", 0, 1),
                contribution="original",
                record_update=True,
            )
        db.execute(
            "UPDATE story_updates SET shown_at = ? WHERE story_id = 'first'",
            (now.isoformat(),),
        )
    file = tmp_path / "stories.txt"
    file.write_text("second 1\nfirst 1\n")
    sent = []

    class Sender:
        def send(self, destination, html):
            sent.append(html)
            return len(sent)

    @contextmanager
    def open_sender(data_dir, destinations):
        yield Sender()

    monkeypatch.setattr("gleanerd.app.open_mtproto_sender", open_sender)
    assert (
        main(
            [
                "--config",
                str(config),
                "--test-send-digest",
                "tech",
                "--test-digest-file",
                str(file),
            ]
        )
        == 0
    )
    assert len(sent) == 3
    assert sent[0].index("second") < sent[0].index("first")
    for html, story in zip(sent[1:], ("second", "first"), strict=True):
        assert html.index("1.") < html.index("ID:") < html.rindex(story)
    with closing(open_database(local / "gleanerd.sqlite3")) as db:
        assert db.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM telegram_test_parts").fetchone()[0] == 3
