"""Journal Telegram test messages so they can be removed without touching delivery."""

import json
from collections.abc import Sequence
from sqlite3 import Connection
from time import sleep
from typing import Protocol

from gleanerd.config import ConfigError
from gleanerd.diagnostics import log
from gleanerd.export.delivery import DispatchResult, send_captioned_part
from gleanerd.export.telegram import (
    DigestPart,
    RejectDelivery,
    RetryDelivery,
    Sender,
    TelegramAuthenticationError,
    UncertainDelivery,
)
from gleanerd.reactions import register_reaction_target, retire_test_reaction_targets
from gleanerd.storage import write_transaction


class TestRunSender(Sender, Protocol):
    def delete_messages(
        self, destination: int, message_ids: tuple[int, ...], /
    ) -> None: ...


def require_no_test_run(db: Connection) -> None:
    if has_test_run(db):
        raise ConfigError("A test export already exists. Run --undo-test-digest first.")


def has_test_run(db: Connection) -> bool:
    return (
        db.execute("SELECT 1 FROM telegram_test_parts LIMIT 1").fetchone() is not None
    )


def send_test_parts(
    db: Connection,
    sender: TestRunSender,
    destination: int,
    parts: Sequence[DigestPart],
) -> DispatchResult:
    """Send one sample while holding the export lock, journaling each API call."""
    sent = uncertain = rejected = 0
    for number, part in enumerate(parts, 1):
        album = part.album
        db.execute(
            "INSERT INTO telegram_test_parts (part_number, destination) VALUES (?, ?)",
            (number, destination),
        )
        media_error = None
        try:
            if album is None:
                ids = (_send_text(sender, destination, part.html),)
            else:
                ids, media_error = send_captioned_part(
                    db, sender, destination, part.html, album
                )
        except (RetryDelivery, RejectDelivery, TelegramAuthenticationError) as error:
            db.execute("DELETE FROM telegram_test_parts WHERE part_number=?", (number,))
            if isinstance(error, (RetryDelivery, TelegramAuthenticationError)):
                raise ConfigError(
                    f"{error} Run --undo-test-digest before repeating."
                ) from None
            rejected += 1
        except UncertainDelivery:
            uncertain += 1
            break
        else:
            with write_transaction(db):
                db.execute(
                    "UPDATE telegram_test_parts SET message_ids=? WHERE part_number=?",
                    (json.dumps(ids), number),
                )
                register_reaction_target(
                    db, destination, ids, part.updates, is_test=True
                )
            if media_error:
                sent += 1
                rejected += 1
            elif album is not None and len(ids) != len(album[1]):
                uncertain += 1
            else:
                sent += 1
    return DispatchResult(sent=sent, uncertain=uncertain, rejected=rejected)


def _send_text(sender: TestRunSender, destination: int, html: str) -> int:
    while True:
        try:
            return sender.send(destination, html)
        except RetryDelivery as error:
            # FLOOD_WAIT_X asks for X seconds; no maximum is documented.
            if error.retry_after <= 0:
                raise
            log(
                "test_export",
                f"Telegram asked to pause for {error.retry_after} s sending to "
                f"channel {destination}; waiting.",
                level="WARN",
                source_id=destination,
            )
            sleep(error.retry_after)


def undo_test_parts(db: Connection, sender: TestRunSender) -> int:
    """Remove confirmed IDs, keeping interrupted sends for operator reconciliation."""
    deleted = 0
    rows = db.execute(
        """SELECT part_number, destination, message_ids FROM telegram_test_parts
        WHERE message_ids IS NOT NULL ORDER BY part_number DESC"""
    ).fetchall()
    for row in rows:
        ids = tuple(json.loads(row["message_ids"]))
        try:
            sender.delete_messages(row["destination"], ids)
        except (
            TelegramAuthenticationError,
            RejectDelivery,
            RetryDelivery,
            UncertainDelivery,
        ) as error:
            raise ConfigError(
                f"Telegram test undo stopped. {error} Retry --undo-test-digest. "
                "If you removed the remaining posts manually, use --confirm-test-removed."
            ) from None
        with write_transaction(db):
            retire_test_reaction_targets(db, row["destination"], ids)
            db.execute(
                "DELETE FROM telegram_test_parts WHERE part_number=?",
                (row["part_number"],),
            )
        deleted += len(ids)
    if db.execute("SELECT 1 FROM telegram_test_parts LIMIT 1").fetchone():
        raise ConfigError(
            "A send has no reliable confirmation. Inspect the channel and delete any "
            "remaining test posts, then run --undo-test-digest --confirm-test-removed."
        )
    return deleted
