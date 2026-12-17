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


@pytest.fixture
def downgrade_to_v12():
    """Remove newer metadata and decision history before reconstructing an older test database."""

    def downgrade(db):
        db.execute("DROP TABLE comparison_failures")
        for name in (
            "selection",
            "reselection",
            "repeat",
            "repeat_edit",
            "skip",
            "ignore",
        ):
            db.execute(f"DROP TRIGGER record_{name}")
        db.execute("DROP VIEW current_decisions")
        db.execute("DROP TABLE decision_log")
        db.execute("ALTER TABLE publications DROP COLUMN has_media")
        db.execute("ALTER TABLE sources DROP COLUMN title")
        db.execute("ALTER TABLE telegram_test_parts DROP COLUMN transport")
        db.execute("ALTER TABLE story_updates DROP COLUMN announcement")
        db.execute("PRAGMA user_version=12")

    return downgrade
