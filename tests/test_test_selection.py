import sqlite3
from contextlib import closing

import pytest

from gleanerd.config import ConfigError
from gleanerd.export.test_selection import read_story_versions, resolve_story_versions


def test_read_story_versions_preserves_order(tmp_path):
    manifest = tmp_path / "stories.txt"
    manifest.write_text("# manual review\n\nnews_2 3\nnews-1 1\nnews_2 2\n")

    assert read_story_versions(manifest) == (
        ("news_2", 3),
        ("news-1", 1),
        ("news_2", 2),
    )


@pytest.mark.parametrize(
    "row",
    [
        "secret@example.com 1",
        "secret -1",
        "secret 0",
        "secret 9223372036854775808",
        "secret 1 extra",
    ],
)
def test_read_story_versions_rejects_invalid_rows_without_echoing_input(tmp_path, row):
    manifest = tmp_path / "stories.txt"
    manifest.write_text(f"valid 1\n{row}\n")

    with pytest.raises(ConfigError, match="line 2") as error:
        read_story_versions(manifest)
    assert "secret" not in str(error.value)


def test_read_story_versions_rejects_duplicate_pairs(tmp_path):
    manifest = tmp_path / "stories.txt"
    manifest.write_text("news 1\nnews 01\n")

    with pytest.raises(ConfigError, match="line 2.*duplicate"):
        read_story_versions(manifest)


def test_read_story_versions_requires_an_entry(tmp_path):
    manifest = tmp_path / "stories.txt"
    manifest.write_text("# empty\n\n")

    with pytest.raises(ConfigError, match="at least one"):
        read_story_versions(manifest)


def test_read_story_versions_reports_invalid_utf8(tmp_path):
    manifest = tmp_path / "stories.txt"
    manifest.write_bytes(b"\xff")

    with pytest.raises(ConfigError, match="UTF-8"):
        read_story_versions(manifest)


def _seed_updates(db):
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE publications (id INTEGER, source_id TEXT);
        CREATE TABLE story_updates (
            story_id TEXT, number INTEGER, publication_id INTEGER, excerpt TEXT,
            contribution TEXT, shown_at TEXT, announcement TEXT
        );
        INSERT INTO publications VALUES (11, 'first'), (12, 'second');
        INSERT INTO story_updates VALUES ('news', 1, 11, 'Original', 'original', 'archived', NULL);
        INSERT INTO story_updates VALUES ('news', 2, 12, 'Updated', 'update', NULL, NULL);
        INSERT INTO story_updates VALUES ('empty', 1, 12, '  ', 'original', NULL, NULL);
    """)


def test_resolve_story_versions_reads_exact_updates_without_marking_them_sent():
    with closing(sqlite3.connect(":memory:")) as db:
        _seed_updates(db)
        changes = db.total_changes
        selected = resolve_story_versions(db, "review", (("news", 2), ("news", 1)))

        assert [
            (topic, row.number, row.excerpt, row.source_id) for topic, row in selected
        ] == [
            ("review", 2, "Updated", "second"),
            ("review", 1, "Original", "first"),
        ]
        assert db.total_changes == changes


@pytest.mark.parametrize("bad_version", [("not-found", 1), ("news", 99), ("empty", 1)])
def test_resolve_story_versions_rejects_missing_or_empty_versions(bad_version):
    with closing(sqlite3.connect(":memory:")) as db:
        _seed_updates(db)

        with pytest.raises(ConfigError, match="item 2"):
            resolve_story_versions(db, "review", (("news", 1), bad_version))
