from pathlib import Path

import pytest


def test_example_configuration_loads():
    from gleanerd.config import load_config

    config = load_config(Path("config.example.toml"))

    assert config.destinations == {
        "news.technology": -1001234567890,
        "news.science": "@example_science",
    }
    source = config.sources["example_rss"]
    assert isinstance(source, dict)
    assert source["kind"] == "rss"
    assert config.model["endpoint"] == "http://127.0.0.1:8080/v1"


def test_the_removed_interests_table_is_rejected(tmp_path):
    from gleanerd.config import ConfigError, load_config

    path = tmp_path / "config.toml"
    path.write_text('[interests]\nexclude = ["advertisement"]\n')

    with pytest.raises(ConfigError, match="interests table was removed"):
        load_config(path)


@pytest.mark.parametrize(
    ("destination", "expected"),
    [
        ("-1001234567890", -1001234567890),
        ('"https://t.me/c/1234567890/42"', -1001234567890),
        ("-1250000000000", -1250000000000),
        ('"https://t.me/c/250000000000/42"', -1250000000000),
        ('"https://t.me/c/123/42?single"', -1000000000123),
        ('"https://t.me/Example_Science"', "@example_science"),
    ],
)
def test_configuration_resolves_channel_destinations(tmp_path, destination, expected):
    from gleanerd.config import load_config

    path = tmp_path / "config.toml"
    path.write_text(
        f'[telegram.folders.news]\ntitle = "News"\n[telegram.folders.news.topics.science]\nenabled = true\n'
        f"[telegram.folders.news.topics.science.telegram]\nchannel = {destination}\n"
    )

    assert load_config(path).destinations == {"news.science": expected}


@pytest.mark.parametrize(
    "destination",
    [
        '"https://t.me/+secretInviteExample"',
        '"https://t.me/joinchat/secretInviteExample"',
        '"https://outside.example/secretInviteExample"',
    ],
)
def test_cli_rejects_invalid_channel_without_exposing_link(
    tmp_path, capsys, destination
):
    from gleanerd.app import main

    path = tmp_path / "config.toml"
    path.write_text(
        f'[telegram.folders.news]\ntitle = "News"\n[telegram.folders.news.topics.science]\n[telegram.folders.news.topics.science.telegram]\nchannel = {destination}\n'
    )

    with pytest.raises(SystemExit) as exc_info:
        main(["--config", str(path)])

    assert exc_info.value.code == 2
    error = capsys.readouterr().err
    assert "science" in error
    assert "secretInviteExample" not in error


def test_topic_without_a_channel_needs_a_title(tmp_path):
    from gleanerd.config import ConfigError, load_config

    path = tmp_path / "config.toml"
    path.write_text(
        "[telegram.folders.news]\ntitle = 'News'\n"
        "[telegram.folders.news.topics.science]\nenabled = true\n"
    )

    with pytest.raises(ConfigError, match="needs telegram.channel, or a title"):
        load_config(path)


def test_topics_without_channels_are_managed_by_title(tmp_path):
    from gleanerd.config import ConfigError, load_config

    path = tmp_path / "config.toml"
    path.write_text(
        "[telegram]\noutput_folder = 'Out'\n"
        "[telegram.folders.news]\ntitle = 'News'\n"
        "[telegram.folders.news.topics.science]\ntitle = 'News.Science'\n"
        "[telegram.folders.news.topics.tech]\ntitle = 'News.Tech'\n"
        "[telegram.folders.news.topics.tech.telegram]\nchannel = -1001234567890\n"
    )
    config = load_config(path)
    assert config.managed_topics == {"news.science": "News.Science"}
    assert config.destinations == {"news.tech": -1001234567890}
    assert config.output_folder == "Out"

    path.write_text(
        "[telegram.folders.news]\ntitle = 'News'\n"
        "[telegram.folders.news.topics.a]\ntitle = 'Same'\n"
        "[telegram.folders.news.topics.b]\ntitle = 'Same'\n"
    )
    with pytest.raises(ConfigError, match="titled 'Same'"):
        load_config(path)


def test_removed_channel_table_names_the_new_place(tmp_path):
    from gleanerd.config import ConfigError, load_config

    path = tmp_path / "config.toml"
    path.write_text(
        '[telegram.folders.news]\ntitle = "News"\n[telegram.folders.news.topics.science]\n[export.telegram.channels]\nscience = -1001234567890\n'
    )

    with pytest.raises(
        ConfigError,
        match=r"telegram\.folders\.<folder>\.topics\.<key>\.telegram\.channel",
    ):
        load_config(path)


def test_topics_may_share_a_channel_and_disabled_ones_stay_outputs(tmp_path):
    from gleanerd.config import load_config

    path = tmp_path / "config.toml"
    path.write_text(
        '[telegram.folders.news]\ntitle = "News"\n'
        '[telegram.folders.news.topics.tech]\ntitle = "IT"\n'
        "[telegram.folders.news.topics.tech.telegram]\nchannel = -1001234567890\n"
        "[telegram.folders.news.topics.games.telegram]\nchannel = -1001234567890\n"
        "[telegram.folders.news.topics.old]\nenabled = false\n"
        "[telegram.folders.news.topics.old.telegram]\nchannel = -1001234567891\n"
    )

    config = load_config(path)
    assert config.destinations == {
        "news.tech": -1001234567890,
        "news.games": -1001234567890,
    }
    assert config.export_channels == {-1001234567890, -1001234567891}


@pytest.mark.parametrize(
    ("toml", "message"),
    [
        (
            (
                "[telegram.folders.news]\ntitle = 'News'\n"
                "[telegram.folders.news.topics.misc]\nuncertain = true\nkeywords = ['misc']\n"
            ),
            "Remove keywords",
        ),
        (
            (
                "[telegram.folders.news]\ntitle = 'News'\n"
                "[telegram.folders.news.topics.science]\nterms = ['telescope']\n"
            ),
            "terms was removed",
        ),
        (
            (
                "[telegram.folders.news]\ntitle = 'News'\nfixed = true\n"
                "[telegram.folders.news.topics.science]\ntitle = 'Science'\n"
            ),
            "is fixed: remove its topics",
        ),
        (
            "[telegram.folders.news]\ntitle = 'News'\nrequire = ['Digest']\n",
            "require applies only to a fixed folder",
        ),
        (
            (
                "[telegram.folders.news]\ntitle = 'News'\n"
                "[telegram.folders.news.topics.misc]\nuncertain = true\n"
                "[telegram.folders.news.topics.misc.telegram]\nchannel = -1001234567890\n"
                "[telegram.folders.news.topics.science.telegram]\nchannel = -1001234567891\n"
                "[sources.feed]\nkind = 'rss'\nurl = 'https://a.test/rss'\n"
                "folder = 'news'\ntopic = 'misc'\n"
            ),
            "topic must name an enabled topic of its folder",
        ),
        (
            (
                "[sources.feed]\nkind = 'rss'\nurl = 'https://a.test/rss'\n"
                "require = ['']\n"
            ),
            "requires require as nonempty strings",
        ),
        (
            "[telegram]\ninitial_history_unread = 1\n",
            "initial_history_unread must be true or false",
        ),
        ("[processing]\nkeyword_weight = 2\n", "keyword_weight must be a number"),
        ("[processing]\ntopic_margin = true\n", "topic_margin must be a number"),
        (
            (
                "[telegram.folders.news]\ntitle = 'News'\n"
                "[telegram.folders.news.topics.a]\nuncertain = true\n"
                "[telegram.folders.news.topics.a.telegram]\nchannel = -1001234567890\n"
                "[telegram.folders.news.topics.b]\nuncertain = true\n"
            ),
            "keep one",
        ),
        (
            (
                "[telegram.folders.news]\ntitle = 'News'\n"
                "[telegram.folders.news.topics.misc]\nuncertain = true\ntitle = 'misc'\n"
            ),
            "folder 'news' has no output topic",
        ),
        (
            (
                "[telegram.folders.news]\ntitle = 'News'\n"
                "[telegram.folders.other]\ntitle = 'Other'\n"
                "[telegram.folders.other.topics.x]\ntitle = 'X'\n"
            ),
            "folder 'news' has no output topic",
        ),
        (
            (
                "[telegram.folders.news]\ntitle = 'News'\n"
                "[telegram.folders.news.topics.a]\ntitle = 'Same'\n"
                "[telegram.folders.news.topics.b]\ntitle = 'Same'\n"
            ),
            "already has a topic titled 'Same'",
        ),
        ("[topics.science]\n", r"telegram\.folders\.<folder>\.topics"),
        (
            (
                "[sources.feed]\nkind = 'rss'\nurl = 'https://a.test/rss'\n"
                "[telegram.folders.news]\ntitle = 'News'\n"
                "[telegram.folders.news.topics.x.telegram]\nchannel = -1001234567890\n"
            ),
            "requires folder",
        ),
        (
            "[telegram.folders.news]\ntitle = \"News\"\n[telegram.folders.news.topics.science]\ntitle = ' '\n",
            "nonempty title",
        ),
    ],
)
def test_topic_settings_are_validated(tmp_path, toml, message):
    from gleanerd.config import ConfigError, load_config

    path = tmp_path / "config.toml"
    path.write_text(toml)

    with pytest.raises(ConfigError, match=message):
        load_config(path)


def test_disabled_topic_can_omit_destination(tmp_path):
    from gleanerd.config import load_config

    path = tmp_path / "config.toml"
    path.write_text(
        '[telegram.folders.news]\ntitle = "News"\n[telegram.folders.news.topics.science]\nenabled = false\n'
    )

    assert load_config(path).destinations == {}


def test_telegram_history_settings_load_with_defaults(tmp_path):
    from gleanerd.config import TelegramHistory, load_config

    path = tmp_path / "config.toml"
    path.touch()
    assert load_config(path).telegram_history == TelegramHistory(
        page_size=50, initial=0
    )

    path.write_text("[telegram]\nhistory_page_size = 20\ninitial_history = 120\n")
    assert load_config(path).telegram_history == TelegramHistory(
        page_size=20, initial=120
    )


@pytest.mark.parametrize(
    ("setting", "message"),
    [
        ("history_page_size = 0", "history_page_size.*1 to 100"),
        ("history_page_size = 101", "history_page_size.*1 to 100"),
        ("history_page_size = true", "history_page_size.*1 to 100"),
        ("initial_history = -1", "initial_history.*zero or more"),
        ('initial_history = "10"', "initial_history.*zero or more"),
    ],
)
def test_invalid_telegram_history_setting_is_rejected(tmp_path, setting, message):
    from gleanerd.config import ConfigError, load_config

    path = tmp_path / "config.toml"
    path.write_text(f"[telegram]\n{setting}\n")
    with pytest.raises(ConfigError, match=message):
        load_config(path)


@pytest.mark.parametrize("value", ["19", "true", '"120"'])
def test_invalid_link_title_length_is_rejected(tmp_path, value):
    from gleanerd.config import ConfigError, load_config

    path = tmp_path / "config.toml"
    path.write_text(f"[export.telegram]\nlink_title_length = {value}\n")
    with pytest.raises(ConfigError, match="link_title_length.*at least 20"):
        load_config(path)


def test_folders_may_reuse_topic_keys(tmp_path):
    from gleanerd.config import load_config

    path = tmp_path / "config.toml"
    path.write_text(
        "[telegram.folders.it]\ntitle = 'IT'\n"
        "[telegram.folders.it.topics.ai]\ntitle = 'AI'\n"
        "[telegram.folders.it.topics.misc]\ntitle = 'IT.misc'\nuncertain = true\n"
        "[telegram.folders.politics]\ntitle = 'Politics'\n"
        "[telegram.folders.politics.topics.ai]\ntitle = 'Politics.AI'\n"
        "[telegram.folders.politics.topics.misc]\ntitle = 'Politics.misc'\n"
        "uncertain = true\n"
    )

    config = load_config(path)
    assert config.managed_topics == {
        "it.ai": "AI",
        "it.misc": "IT.misc",
        "politics.ai": "Politics.AI",
        "politics.misc": "Politics.misc",
    }
    assert config.topic_folders["politics.misc"] == "politics"


def test_fixed_folder_gets_one_topic_named_by_its_channel_title(tmp_path):
    from gleanerd.config import load_config

    path = tmp_path / "config.toml"
    path.write_text(
        "[telegram.folders.humor]\ntitle = 'Humor'\nfixed = true\n"
        "[telegram.folders.mirror]\ntitle = 'Mirror'\nfixed = true\n"
        "channel_title = 'Roundup'\nrequire = ['Daily roundup']\n"
    )
    config = load_config(path)

    assert config.managed_topics == {"humor.all": "Humor", "mirror.all": "Roundup"}
    assert config.topic_folders == {"humor.all": "humor", "mirror.all": "mirror"}
    assert config.telegram_folders["mirror"].require == ("Daily roundup",)


def test_topics_of_different_folders_may_share_a_title_and_so_a_channel(tmp_path):
    from gleanerd.config import load_config

    path = tmp_path / "config.toml"
    path.write_text(
        "[telegram.folders.a]\ntitle = 'A'\n"
        "[telegram.folders.a.topics.news]\ntitle = 'News'\n"
        "[telegram.folders.a.topics.misc]\nuncertain = true\ntitle = 'misc'\n"
        "[telegram.folders.b]\ntitle = 'B'\n"
        "[telegram.folders.b.topics.news]\ntitle = 'News'\n"
        "[telegram.folders.b.topics.misc]\nuncertain = true\ntitle = 'misc'\n"
    )

    assert load_config(path).managed_topics == {
        "a.news": "News",
        "a.misc": "misc",
        "b.news": "News",
        "b.misc": "misc",
    }
