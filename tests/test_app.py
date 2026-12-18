import socket

import pytest


def test_empty_configuration_runs_one_cycle_without_network(
    tmp_path, monkeypatch, capsys
):
    from gleanerd.app import main

    def reject_network(*args, **kwargs):
        pytest.fail("An empty cycle attempted to open a network socket")

    monkeypatch.setattr(socket, "socket", reject_network)
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "empty.toml"
    config.touch()

    assert main(["--config", str(config)]) == 0
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err.endswith("INFO cycle [-] Received 0 items.\n")


def test_unexpected_cycle_error_is_logged_in_one_line(tmp_path, monkeypatch, capsys):
    from gleanerd.app import main

    monkeypatch.chdir(tmp_path)
    config = tmp_path / "empty.toml"
    config.touch()

    def fail(config):
        raise RuntimeError("synthetic failure\nsecond line")

    monkeypatch.setattr("gleanerd.app.run_cycle", fail)
    assert main(["--config", str(config)]) == 1
    output = capsys.readouterr()
    (line,) = output.err.splitlines()
    assert (
        "ERROR cli [-] Unexpected failure: RuntimeError: synthetic failure\\nsecond line"
        in line
    )
    assert "test_app.py:" in line


def test_cycle_is_callable_from_python(tmp_path):
    from gleanerd.app import run_cycle
    from gleanerd.config import Config

    assert run_cycle(Config(), data_dir=tmp_path).received == 0


def test_missing_configuration_exits_with_an_operator_error(tmp_path, capsys):
    from gleanerd.app import main

    with pytest.raises(SystemExit) as exc_info:
        main(["--config", str(tmp_path / "missing.toml")])

    assert exc_info.value.code == 2
    assert "Cannot read configuration" in capsys.readouterr().err


def test_history_options_override_configuration_for_the_listener(tmp_path, monkeypatch):
    from gleanerd.app import main
    from gleanerd.config import TelegramHistory

    seen = []

    async def record_listener(config):
        seen.append(config.telegram_history)

    monkeypatch.setattr("gleanerd.app.listen_telegram", record_listener)
    config = tmp_path / "config.toml"
    config.write_text("[telegram]\nhistory_page_size = 20\ninitial_history = 5\n")

    assert main(["--config", str(config), "--listen-telegram"]) == 0
    assert (
        main(
            [
                "--config",
                str(config),
                "--listen-telegram",
                "--telegram-page-size",
                "30",
                "--telegram-initial-history",
                "0",
            ]
        )
        == 0
    )
    assert seen == [TelegramHistory(20, 5), TelegramHistory(30, 0)]


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["--telegram-page-size", "10"], "require --listen-telegram"),
        (["--telegram-initial-history", "10"], "require --listen-telegram"),
        (["--listen-telegram", "--telegram-page-size", "0"], "1 to 100"),
        (["--listen-telegram", "--telegram-initial-history", "-1"], "zero or more"),
    ],
)
def test_invalid_history_options_exit_with_an_operator_error(
    tmp_path, capsys, arguments, message
):
    from gleanerd.app import main

    config = tmp_path / "config.toml"
    config.touch()
    with pytest.raises(SystemExit) as exc_info:
        main(["--config", str(config), *arguments])

    assert exc_info.value.code == 2
    assert message in capsys.readouterr().err
