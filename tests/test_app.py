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
    assert capsys.readouterr().out == "Received 0 items.\n"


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
