"""Journal Telegram test messages so they can be removed without touching delivery."""

import json
from collections.abc import Sequence
from sqlite3 import Connection
from typing import Literal, Protocol, cast

from gleanerd.config import ConfigError, Destination
from gleanerd.export.delivery import (
    DispatchResult,
    check_album_copyable,
    send_captioned_part,
)
from gleanerd.export.telegram import (
    BotAuthenticationError,
    DigestPart,
    RejectDelivery,
    RetryDelivery,
    Sender,
    UncertainDelivery,
)
from gleanerd.reactions import register_reaction_target, retire_test_reaction_targets
from gleanerd.storage import write_transaction

type TestRunTransport = Literal["bot", "mtproto"]


class TestRunSender(Sender, Protocol):
    def copy_album_messages(
        self,
        destination: Destination,
        from_chat_id: int,
        message_ids: tuple[int, ...],
        /,
    ) -> tuple[int, ...]: ...

    def delete_messages(
        self, destination: int, message_ids: tuple[int, ...], /
    ) -> None: ...


def require_no_test_run(db: Connection) -> None:
    if test_run_transport(db) is not None:
        raise ConfigError("A test export already exists. Run --undo-test-digest first.")


def test_run_transport(db: Connection) -> TestRunTransport | None:
    row = db.execute("SELECT transport FROM telegram_test_parts LIMIT 1").fetchone()
    return cast(TestRunTransport, row["transport"]) if row is not None else None


def send_test_parts(
    db: Connection,
    sender: TestRunSender,
    destination: int,
    parts: Sequence[DigestPart],
    *,
    transport: TestRunTransport = "bot",
) -> DispatchResult:
    """Send one sample while holding the export lock, journaling each API call."""
    sent = uncertain = rejected = 0
    article_sent = False
    versions = ()
    for number, part in enumerate(parts, 1):
        album = part.album
        captioned = album is not None and bool(part.updates)
        if album is None or captioned:
            article_sent = False
            versions = part.updates
        elif not article_sent:
            rejected += 1
            continue
        db.execute(
            "INSERT INTO telegram_test_parts (part_number, destination, transport) VALUES (?, ?, ?)",
            (number, destination, transport),
        )
        media_error = None
        try:
            if album is None:
                ids = (sender.send(destination, part.html),)
                article_sent = True
            elif captioned:
                ids, media_error = send_captioned_part(
                    db, sender, destination, part.html, album
                )
            else:
                peer, source_ids = album
                check_album_copyable(db, peer, source_ids)
                ids = sender.copy_album_messages(destination, peer, source_ids)
        except (RetryDelivery, RejectDelivery, BotAuthenticationError) as error:
            db.execute("DELETE FROM telegram_test_parts WHERE part_number=?", (number,))
            if isinstance(error, (RetryDelivery, BotAuthenticationError)):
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
                register_reaction_target(db, destination, ids, versions, is_test=True)
            if media_error:
                sent += 1
                rejected += 1
            elif album is not None and len(ids) != len(album[1]):
                uncertain += 1
            else:
                sent += 1
    return DispatchResult(sent=sent, uncertain=uncertain, rejected=rejected)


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
            BotAuthenticationError,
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
