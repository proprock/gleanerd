import pytest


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
        db.execute("PRAGMA user_version=12")

    return downgrade
