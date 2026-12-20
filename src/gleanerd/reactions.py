"""Collect owner reactions on messages with a known article version."""

import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from sqlite3 import Connection
from typing import Protocol, runtime_checkable

from gleanerd.config import ConfigError, Destination
from gleanerd.diagnostics import describe
from gleanerd.export.telegram import (
    RejectDelivery,
    RetryDelivery,
    StoryVersion,
    TelegramAuthenticationError,
    UncertainDelivery,
)
from gleanerd.storage import write_transaction

ROUTINE_REACTION = "🥱"
REACTION_MEANINGS = {
    "👍": "yes",
    "👎": "no",
    "🤔": "unsure",
    "✍": "discuss",
    ROUTINE_REACTION: "routine",
}
"""The reactions an output channel allows, by stored symbol."""

_QUESTIONNAIRE_PUBLICATIONS = """
    SELECT u.publication_id FROM labels l
    JOIN story_updates u USING (story_id, number)
"""


@runtime_checkable
class ReactionReader(Protocol):
    def read_reactions(
        self, destination: Destination, message_ids: tuple[int, ...], /
    ) -> dict[int, str | None]:
        """Return each readable message's reaction, None for none.

        A message whose reactions cannot be read is left out.
        """
        ...


@dataclass(frozen=True)
class ReactionSync:
    checked: int = 0
    changed: int = 0
    failed_channels: int = 0
    # One entry per failed channel: its destination, the error and the
    # number of messages that were to be read.
    failures: tuple[tuple[Destination, str, int], ...] = ()
    # Channels left for the next run after Telegram asked for a long wait.
    deferred_channels: int = 0


def register_reaction_target(
    db: Connection,
    destination: Destination,
    ids: Sequence[int],
    versions: Sequence[StoryVersion],
    *,
    is_test: bool = False,
) -> None:
    if len(versions) != 1:
        return
    ((story, number),) = versions
    db.executemany(
        """
        INSERT INTO telegram_reaction_targets
            (destination, message_id, story_id, number, is_test)
        VALUES (?, ?, ?, ?, ?) ON CONFLICT (destination, message_id) DO NOTHING
        """,
        ((str(destination), mid, story, number, is_test) for mid in ids),
    )


def register_rejected_target(
    db: Connection,
    destination: Destination,
    ids: Sequence[int],
    rejected: Sequence[tuple[int, int]],
) -> None:
    """Follow the owner's reaction on a trash message of one rejected publication."""
    if len(rejected) != 1:
        return
    ((publication, revision),) = rejected
    db.executemany(
        """
        INSERT INTO telegram_reaction_targets
            (destination, message_id, publication_id, revision, is_test)
        VALUES (?, ?, ?, ?, 0) ON CONFLICT (destination, message_id) DO NOTHING
        """,
        ((str(destination), mid, publication, revision) for mid in ids),
    )


def rejection_reactions(db: Connection) -> dict[tuple[int, int], str]:
    """The owner's latest reaction on each rejected publication revision."""
    rows = db.execute(
        """
        SELECT t.publication_id, t.revision, o.reaction
        FROM telegram_reaction_targets t
        JOIN telegram_reaction_observations o ON o.id = (
            SELECT max(id) FROM telegram_reaction_observations
            WHERE destination = t.destination AND message_id = t.message_id
        )
        WHERE t.publication_id IS NOT NULL AND o.reaction IS NOT NULL
        """
    )
    return {
        (publication, revision): reaction for publication, revision, reaction in rows
    }


def reaction_counts(db: Connection) -> dict[str, Counter[str | None]]:
    """Each output channel's posts by the owner's latest reaction on them.

    The key is the channel ID as stored; ``None`` counts the posts without a
    reaction. Posts of removed exports count too, their reactions were read
    before the deletion. Test posts are left out.
    """
    counts: dict[str, Counter[str | None]] = {}
    for destination, reaction in db.execute(
        """
        SELECT t.destination, o.reaction
        FROM telegram_reaction_targets t
        LEFT JOIN telegram_reaction_observations o ON o.id = (
            SELECT max(id) FROM telegram_reaction_observations
            WHERE destination = t.destination AND message_id = t.message_id
        )
        WHERE t.is_test = 0
        """
    ):
        counts.setdefault(destination, Counter())[reaction] += 1
    return counts


def trash_outcomes(db: Connection, destination: str) -> dict[str, Counter[str]]:
    """The owner's verdicts on rejected posts of the trash channel, by reason.

    The reason is the first sentence of the decision's reason, without its
    figures and quoted markers. A verdict is ``wrong`` (👎, a false
    rejection), ``right`` (👍, or deleted without a reaction) or ``other``
    (any other reaction). A post not yet judged is left out.
    """
    agreed = trash_agreements(db)
    outcomes: dict[str, Counter[str]] = {}
    for publication, revision, reaction, reason in db.execute(
        """
        SELECT t.publication_id, t.revision, o.reaction, c.reason
        FROM telegram_reaction_targets t
        LEFT JOIN telegram_reaction_observations o ON o.id = (
            SELECT max(id) FROM telegram_reaction_observations
            WHERE destination = t.destination AND message_id = t.message_id
        )
        LEFT JOIN current_decisions c
            ON c.publication_id = t.publication_id AND c.revision = t.revision
        WHERE t.destination = ? AND t.publication_id IS NOT NULL AND t.is_test = 0
        """,
        (destination,),
    ):
        if reaction == "👎":
            verdict = "wrong"
        elif reaction == "👍":
            verdict = "right"
        elif reaction is not None:
            verdict = "other"
        elif (publication, revision) in agreed:
            verdict = "right"
        else:
            continue
        label = re.split(r"[.']", reason or "")[0].strip()[:24] or "unknown"
        outcomes.setdefault(label, Counter())[verdict] += 1
    return outcomes


def last_reaction_check(db: Connection) -> str | None:
    """When the newest reaction read happened, or ``None`` if there was none."""
    row = db.execute(
        "SELECT max(checked_at) FROM telegram_reaction_targets WHERE is_test = 0"
    ).fetchone()
    return row[0] if row else None


def record_trash_agreements(
    db: Connection,
    destination: Destination,
    ids: Sequence[int],
    readings: Mapping[int, str | None],
    timestamp: str,
) -> None:
    """Record agreement for trash posts of ``ids`` read without a reaction.

    Call once the export is deleted. A post whose reactions could not be read
    is left out, as is a publication already labeled in a questionnaire.
    """
    with write_transaction(db):
        db.executemany(
            f"""
            INSERT INTO trash_agreements (destination, message_id, agreed_at)
            SELECT destination, message_id, ? FROM telegram_reaction_targets
            WHERE destination = ? AND message_id = ? AND publication_id IS NOT NULL
              AND publication_id NOT IN ({_QUESTIONNAIRE_PUBLICATIONS})
            ON CONFLICT DO NOTHING
            """,
            (
                (timestamp, str(destination), mid)
                for mid in ids
                if mid in readings and readings[mid] is None
            ),
        )


def trash_agreements(db: Connection) -> set[tuple[int, int]]:
    """Rejected publication revisions the owner deleted without a reaction.

    Explicit trash reactions and completed questionnaires take precedence,
    even if they were recorded after the agreement.
    """
    rows = db.execute(
        f"""
        SELECT t.publication_id, t.revision
        FROM trash_agreements a
        JOIN telegram_reaction_targets t USING (destination, message_id)
        WHERE t.publication_id NOT IN ({_QUESTIONNAIRE_PUBLICATIONS})
        """
    )
    reacted = rejection_reactions(db)
    return {
        (publication, revision)
        for publication, revision in rows
        if (publication, revision) not in reacted
    }


def retire_test_reaction_targets(
    db: Connection, destination: int, ids: Sequence[int]
) -> None:
    db.executemany(
        """
        UPDATE telegram_reaction_targets SET active = 0
        WHERE destination = ? AND message_id = ? AND is_test = 1
        """,
        ((str(destination), mid) for mid in ids),
    )


def has_reaction_targets(db: Connection, destinations: Sequence[Destination]) -> bool:
    return any(
        db.execute(
            "SELECT 1 FROM telegram_reaction_targets WHERE destination = ? AND active = 1 LIMIT 1",
            (str(destination),),
        ).fetchone()
        for destination in destinations
    )


# Telegram's waits are account-wide: a wait this short is waited out, a longer
# one ends the run and leaves the remaining channels for the next export.
MAX_REACTION_WAIT = 60


def sync_reactions(
    db: Connection,
    destinations: Sequence[Destination],
    reader: ReactionReader,
    *,
    now: datetime,
    sleep: Callable[[float], None] | None = None,
) -> ReactionSync:
    """Read the owner's reactions channel by channel.

    With ``sleep`` a Telegram wait of up to MAX_REACTION_WAIT seconds is
    waited out and the same channel is read again; a longer wait, or any wait
    without ``sleep``, stops the run so the other channels are not asked in
    vain.
    """
    checked = changed = 0
    failures: list[tuple[Destination, str, int]] = []
    timestamp = now.astimezone(UTC).isoformat()
    channels = list(dict.fromkeys(destinations))
    for position, destination in enumerate(channels):
        key = str(destination)
        ids = tuple(
            row[0]
            for row in db.execute(
                """
                SELECT message_id FROM telegram_reaction_targets
                WHERE destination = ? AND active = 1
                ORDER BY checked_at, message_id LIMIT 100
                """,
                (key,),
            )
        )
        if not ids:
            continue
        waited = False
        while True:
            try:
                readings = reader.read_reactions(destination, ids)
            except RetryDelivery as error:
                wait = error.retry_after
                if (
                    wait
                    and sleep is not None
                    and not waited
                    and wait <= MAX_REACTION_WAIT
                ):
                    sleep(wait)
                    waited = True
                    continue
                failures.append((destination, describe(error), len(ids)))
                if wait:
                    return ReactionSync(
                        checked,
                        changed,
                        len(failures),
                        tuple(failures),
                        deferred_channels=len(channels) - position - 1,
                    )
                readings = None
            except (
                ConfigError,
                TelegramAuthenticationError,
                RejectDelivery,
                UncertainDelivery,
            ) as error:
                failures.append((destination, describe(error), len(ids)))
                readings = None
            break
        if readings is None:
            continue
        checked += sum(mid in readings for mid in ids)
        changed += record_reactions(db, destination, ids, readings, timestamp)
    return ReactionSync(checked, changed, len(failures), tuple(failures))


def active_reaction_targets(
    db: Connection, destination: Destination, ids: Sequence[int]
) -> tuple[int, ...]:
    """Those of ``ids`` whose owner reaction is still followed."""
    return tuple(
        mid
        for mid in ids
        if db.execute(
            """SELECT 1 FROM telegram_reaction_targets
            WHERE destination = ? AND message_id = ? AND active = 1""",
            (str(destination), mid),
        ).fetchone()
    )


def record_reactions(
    db: Connection,
    destination: Destination,
    ids: Sequence[int],
    readings: Mapping[int, str | None],
    timestamp: str,
) -> int:
    """Store the reactions read for ``ids``; returns how many changed."""
    key = str(destination)
    changed = 0
    with write_transaction(db):
        for mid in ids:
            db.execute(
                """
                UPDATE telegram_reaction_targets SET checked_at = ?
                WHERE destination = ? AND message_id = ? AND active = 1
                """,
                (timestamp, key, mid),
            )
            if mid not in readings:
                continue
            new = readings[mid]
            previous = db.execute(
                """
                SELECT reaction FROM telegram_reaction_observations
                WHERE destination = ? AND message_id = ? ORDER BY id DESC LIMIT 1
                """,
                (key, mid),
            ).fetchone()
            if new == (previous[0] if previous else None):
                continue
            db.execute(
                """
                INSERT INTO telegram_reaction_observations
                    (destination, message_id, observed_at, reaction)
                VALUES (?, ?, ?, ?)
                """,
                (key, mid, timestamp, new),
            )
            changed += 1
    return changed
