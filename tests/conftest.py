from pathlib import Path

import pytest


def pytest_addoption(parser):
    parser.addoption(
        "--l68-data",
        type=Path,
        help="Run L68 acceptance checks against the private owner-labeled originals.",
    )


@pytest.fixture(scope="session")
def l68_data(pytestconfig):
    path = pytestconfig.getoption("--l68-data")
    if path is None:
        pytest.skip("Pass --l68-data PATH to run the real L68 checks.")
    if not path.is_dir():
        pytest.fail("--l68-data must point to the private L68 corpus directory.")
    return path.resolve()


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "export_close: run the real export summary and unread mark"
    )


@pytest.fixture(autouse=True)
def _offline_export_close(request, monkeypatch):
    """Keep tests offline and leave export closing to the tests that cover it."""
    monkeypatch.delenv("GLEANERD_TELEGRAM_BOT_TOKEN", raising=False)
    if request.node.get_closest_marker("export_close") is None:
        monkeypatch.setattr("gleanerd.app._close_exports", lambda *args: ())
