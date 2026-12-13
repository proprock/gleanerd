import socket
from contextlib import closing
from datetime import UTC, datetime

import pytest

from gleanerd.app import main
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


@pytest.fixture
def local_cli(tmp_path, monkeypatch):
    def reject_network(*args, **kwargs):
        pytest.fail("A feedback command attempted to access the network")

    monkeypatch.setattr(socket, "socket", reject_network)
    monkeypatch.chdir(tmp_path)
    local_dir = tmp_path / ".local"
    local_dir.mkdir()
    config = local_dir / "config.toml"
    original = b'[interests]\ninclude = ["science"]\nexclude = ["advertising"]\n'
    config.write_bytes(original)
    database = local_dir / "gleanerd.sqlite3"
    now = datetime(2026, 12, 11, tzinfo=UTC)
    with closing(open_database(database)) as db:
        save_source(db, Source("synthetic", "rss", "https://example.org/rss"))
        for story_id, text in [
            ("story-a", "Space telescope report."),
            ("story-b", "Space telescope mission update."),
            ("story-c", "Space telescope calibration."),
        ]:
            save_publication(db, Publication("synthetic", story_id, text, now))
            (item,) = pending_publications(db, limit=1)
            assert save_processing_result(
                db, item, Story(story_id, text, "", 0, 1), contribution="original"
            )

    def run(*args):
        return main(["--config", str(config), *args])

    return run, config, original, database


def test_repeated_feedback_suggests_a_phrase_and_leaves_profile_intact(
    local_cli, capsys
):
    run, config, original, _ = local_cli
    assert run("--feedback-stories") == 0
    assert "story-a" in capsys.readouterr().out

    assert (
        run(
            "--feedback", "story-a", "interesting", "--feedback-term", "Space telescope"
        )
        == 0
    )
    assert (
        run(
            "--feedback", "story-a", "interesting", "--feedback-term", "Space telescope"
        )
        == 0
    )
    assert run("--suggest-profile") == 0
    assert "No profile edits suggested." in capsys.readouterr().out

    assert (
        run(
            "--feedback", "story-b", "interesting", "--feedback-term", "space telescope"
        )
        == 0
    )
    assert run("--suggest-profile") == 0
    output = capsys.readouterr().out
    assert "interests.include" in output
    assert '"Space telescope"' in output
    assert "2 stories" in output
    assert config.read_bytes() == original


def test_conflicting_feedback_suppresses_a_suggestion(local_cli, capsys):
    run, _, _, _ = local_cli
    assert (
        run(
            "--feedback", "story-a", "interesting", "--feedback-term", "space telescope"
        )
        == 0
    )
    assert (
        run(
            "--feedback", "story-b", "interesting", "--feedback-term", "space telescope"
        )
        == 0
    )
    assert (
        run("--feedback", "story-c", "irrelevant", "--feedback-term", "space telescope")
        == 0
    )
    assert run("--suggest-profile") == 0
    assert "No profile edits suggested." in capsys.readouterr().out


def test_grouping_feedback_is_persisted_by_story_after_schema_upgrade(
    downgrade_to_v12, local_cli
):
    run, _, _, database = local_cli
    with closing(open_database(database)) as db:
        downgrade_to_v12(db)
        db.execute("DROP TABLE IF EXISTS story_feedback")
        db.execute("ALTER TABLE publications DROP COLUMN skip_reason")
        db.execute("PRAGMA user_version = 8")
    assert run("--feedback", "story-a", "incorrectly-grouped") == 0
    with closing(open_database(database)) as db:
        row = db.execute("SELECT story_id, judgment FROM story_feedback").fetchone()
        assert tuple(row) == ("story-a", "incorrectly-grouped")
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_feedback_rejects_unknown_story(local_cli, capsys):
    run, _, _, _ = local_cli
    with pytest.raises(SystemExit) as exc_info:
        run("--feedback", "missing-story", "interesting")
    assert exc_info.value.code == 2
    assert "Unknown story ID" in capsys.readouterr().err


def test_story_lookup_does_not_render_terminal_controls(local_cli, capsys):
    run, _, _, database = local_cli
    with closing(open_database(database)) as db:
        db.execute(
            "UPDATE stories SET description = ? WHERE id = 'story-a'",
            ("\x1b[2JPublication story",),
        )
    assert run("--feedback-stories") == 0
    output = capsys.readouterr().out
    assert "Publication story" in output
    assert "\x1b" not in output


def test_story_lookup_accepts_a_count_larger_than_a_sqlite_integer(local_cli, capsys):
    run, _, _, _ = local_cli
    assert run("--feedback-stories", str(2**63)) == 0
    assert "story-a" in capsys.readouterr().out
