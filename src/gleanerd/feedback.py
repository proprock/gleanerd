import json
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from sqlite3 import Connection

from gleanerd.config import Config, ConfigError
from gleanerd.preferences import (
    InterestProfile,
    load_profile,
    match_profile_rule,
    normalize_phrase,
)
from gleanerd.storage import (
    open_database,
    recent_feedback_stories,
    record_story_feedback,
    repeated_story_feedback,
)

_JUDGMENTS = ("interesting", "irrelevant", "incorrectly-grouped")


def run_feedback(
    config: Config,
    *,
    limit: int | None,
    rating: Sequence[str] | None,
    term: str | None,
) -> None:
    database = Path(".local/gleanerd.sqlite3")
    if not database.is_file():
        if rating:
            raise ConfigError("No story database. Run an ingestion cycle first.")
        print("No stories available." if limit else "No profile edits suggested.")
        return
    with closing(open_database(database)) as db:
        if limit is not None:
            _show_stories(db, limit)
        elif rating:
            _record_feedback(db, *rating, term=term)
        else:
            _show_suggestions(db, load_profile(config))


def _show_stories(db: Connection, limit: int) -> None:
    rows = recent_feedback_stories(db, limit=min(limit, 2**63 - 1))
    if not rows:
        print("No stories available.")
    for story_id, description, judgment in rows:
        summary = " ".join(description.split())
        summary = "".join(char for char in summary if char.isprintable())[:120]
        label = f" [{judgment}]" if judgment else ""
        print(f"{story_id}{label}\t{summary}")


def _record_feedback(
    db: Connection, story_id: str, judgment: str, *, term: str | None
) -> None:
    if judgment not in _JUDGMENTS:
        raise ConfigError("Choose interesting, irrelevant, or incorrectly-grouped.")
    phrase = phrase_key = None
    if term is not None:
        if judgment == "incorrectly-grouped":
            raise ConfigError("Grouping feedback does not take a profile phrase.")
        phrase = " ".join(term.split())
        phrase_key = normalize_phrase(phrase)
        if not phrase_key:
            raise ConfigError("Enter a feedback phrase containing letters or numbers.")
    if not record_story_feedback(db, story_id, judgment, phrase, phrase_key):
        raise ConfigError("Unknown story ID. Use --feedback-stories to find a story.")
    print("Feedback recorded.")


def _suggested_field(
    profile: InterestProfile, phrase_key: str, judgment: str
) -> str | None:
    body = f" {phrase_key} "
    if match_profile_rule(body, profile.exceptions):
        return None
    excluded = match_profile_rule(body, profile.exclude) is not None
    if judgment == "irrelevant":
        return None if excluded else "exclude"
    if excluded:
        return "exceptions"
    if profile.include and not match_profile_rule(body, profile.include):
        return "include"
    return None


def _show_suggestions(db: Connection, profile: InterestProfile) -> None:
    shown = False
    for phrase_key, phrase, judgment, count in repeated_story_feedback(db):
        field = _suggested_field(profile, phrase_key, judgment)
        if field:
            print(
                f"Add {json.dumps(phrase, ensure_ascii=False)} to "
                f"interests.{field} ({count} stories marked {judgment})."
            )
            shown = True
    if not shown:
        print("No profile edits suggested.")
