"""Read and validate explicitly selected versions for a test export."""

import re
from collections.abc import Sequence
from pathlib import Path
from sqlite3 import Connection

from gleanerd.config import ConfigError
from gleanerd.export.telegram import StoryVersion
from gleanerd.storage import StoryUpdate, _story_updates

_STORY_ID = re.compile(r"[A-Za-z0-9_-]+")
_VERSION = re.compile(r"[0-9]+")


def read_story_versions(path: Path) -> tuple[StoryVersion, ...]:
    try:
        contents = path.read_text(encoding="utf-8")
    except UnicodeError:
        raise ConfigError("Save the test digest list as UTF-8.") from None
    except OSError:
        raise ConfigError(
            "Cannot read the test digest list. Check the file path and permissions."
        ) from None

    versions: dict[StoryVersion, None] = {}
    for number, line in enumerate(contents.splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        fields = line.split()
        if (
            len(fields) != 2
            or not _STORY_ID.fullmatch(fields[0])
            or not _VERSION.fullmatch(fields[1])
        ):
            raise ConfigError(
                f"Test digest list line {number}: expected STORY_ID VERSION."
            )
        story_id, raw_version = fields
        digits = raw_version.lstrip("0")
        if not digits or len(digits) > 19 or (version := int(digits)) >= 2**63:
            raise ConfigError(
                f"Test digest list line {number}: use a positive SQLite integer version."
            )
        key = (story_id, version)
        if key in versions:
            raise ConfigError(
                f"Test digest list line {number}: duplicate story version."
            )
        versions[key] = None
    if not versions:
        raise ConfigError("Add at least one story version to the test digest list.")
    return tuple(versions)


def resolve_story_versions(
    db: Connection, topic: str, versions: Sequence[StoryVersion]
) -> list[tuple[str, StoryUpdate]]:
    selected = []
    for index, version in enumerate(versions, start=1):
        updates = _story_updates(
            db.execute(
                """
                SELECT u.*, p.source_id FROM story_updates u
                JOIN publications p ON p.id = u.publication_id
                WHERE u.story_id = ? AND u.number = ?
                """,
                version,
            )
        )
        if not updates or not updates[0].excerpt.strip():
            raise ConfigError(
                f"Test digest list item {index}: select an existing story version with an excerpt."
            )
        selected.append((topic, updates[0]))
    return selected
