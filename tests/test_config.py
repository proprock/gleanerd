from pathlib import Path

import pytest


def test_example_configuration_loads():
    from gleanerd.config import load_config

    config = load_config(Path("config.example.toml"))

    assert config.destinations == {
        "technology": -1001234567890,
        "science": "@example_science",
    }
    source = config.sources["example_rss"]
    assert isinstance(source, dict)
    assert source["kind"] == "rss"
    assert config.interests["exceptions"]
    assert config.model["endpoint"] == "http://127.0.0.1:8080/v1"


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
        f"[topics.science]\nenabled = true\n"
        f"[export.telegram.channels]\nscience = {destination}\n"
    )

    assert load_config(path).destinations == {"science": expected}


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
        f"[topics.science]\n[export.telegram.channels]\nscience = {destination}\n"
    )

    with pytest.raises(SystemExit) as exc_info:
        main(["--config", str(path)])

    assert exc_info.value.code == 2
    error = capsys.readouterr().err
    assert "science" in error
    assert "secretInviteExample" not in error


def test_enabled_topic_requires_a_destination(tmp_path):
    from gleanerd.config import ConfigError, load_config

    path = tmp_path / "config.toml"
    path.write_text("[topics.science]\nenabled = true\n")

    with pytest.raises(ConfigError, match="science.*destination"):
        load_config(path)


def test_disabled_topic_can_omit_destination(tmp_path):
    from gleanerd.config import load_config

    path = tmp_path / "config.toml"
    path.write_text("[topics.science]\nenabled = false\n")

    assert load_config(path).destinations == {}
