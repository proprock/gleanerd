from contextlib import closing

import pytest

from gleanerd.hashtags import make_tag, normalize_tag
from gleanerd.storage import Source, open_database, save_source, source_tags


@pytest.mark.parametrize(
    ("name", "tag"),
    [
        ("Код Орлова | Новости IT", "КодОрловаНовости"),
        ("Rust is fun", "RustIsFun"),
        ("🔥 AI news", "AINews"),
        ("Блог", "Блог"),
        ("𝐀𝐓𝐎𝐌𝐈𝐂 cherry", "ATOMICCherry"),
        ("12 345", None),
    ],
)
def test_tag_joins_the_first_words_of_a_name(name, tag):
    assert make_tag(name) == tag


def test_owner_tag_must_be_a_telegram_hashtag():
    assert normalize_tag("#Код_Орлова") == "Код_Орлова"
    with pytest.raises(ValueError, match="not a Telegram hashtag"):
        normalize_tag("Код Орлова")


def test_renamed_tag_survives_a_new_channel_title(tmp_path, monkeypatch, capsys):
    from gleanerd.app import main

    monkeypatch.chdir(tmp_path)
    (tmp_path / ".local").mkdir()
    database = tmp_path / ".local" / "gleanerd.sqlite3"
    config = tmp_path / "config.toml"
    config.touch()
    with closing(open_database(database)) as db:
        save_source(db, Source("orlov", "telegram", "1", title="Код Орлова"))

    assert main(["--config", str(config), "--set-source-tag", "orlov", "#Орлов"]) == 0
    with closing(open_database(database)) as db:
        save_source(db, Source("orlov", "telegram", "1", title="Код Орлова 2"))
        assert source_tags(db) == {"orlov": "Орлов"}
    assert "#Орлов" in capsys.readouterr().out


def test_renaming_an_unknown_source_exits_with_an_operator_error(
    tmp_path, monkeypatch, capsys
):
    from gleanerd.app import main

    monkeypatch.chdir(tmp_path)
    (tmp_path / ".local").mkdir()
    open_database(tmp_path / ".local" / "gleanerd.sqlite3").close()
    config = tmp_path / "config.toml"
    config.touch()
    with pytest.raises(SystemExit) as exc_info:
        main(["--config", str(config), "--set-source-tag", "missing", "Tag"])

    assert exc_info.value.code == 2
    assert "Unknown source 'missing'" in capsys.readouterr().err
