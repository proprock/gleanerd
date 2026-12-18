"""Development aid: reuse the owner's test labels for unchanged stories.

A private JSON file records, for every test message, the set of source links
it showed and the owner's latest reactions. A later test export that shows
exactly the same links gets the remembered reactions again, so a replay does
not need relabeling. Link order does not matter.
"""

import json
import os
from collections.abc import Callable, Iterable, Mapping
from functools import partial
from pathlib import Path
from sqlite3 import Connection
from time import sleep
from typing import Protocol, runtime_checkable

from gleanerd.config import ConfigError, Destination
from gleanerd.diagnostics import log
from gleanerd.export.telegram import (
    RejectDelivery,
    RetryDelivery,
    TelegramAuthenticationError,
    UncertainDelivery,
)


@runtime_checkable
class ReactionSetter(Protocol):
    def set_reactions(
        self, destination: Destination, message_id: int, reactions: tuple[str, ...], /
    ) -> None: ...


def _load(path: Path) -> list[dict]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        messages = data["messages"]
        if not isinstance(messages, list):
            raise TypeError
    except ValueError, KeyError, TypeError:
        raise ConfigError(
            f"Reaction memory {path} is not valid; fix or remove it."
        ) from None
    return messages


def _save(path: Path, messages: list[dict]) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps({"messages": messages}, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8",
    )
    os.chmod(temporary, 0o600)
    temporary.replace(path)


def remembered_reactions(path: Path) -> dict[frozenset[str], tuple[str, ...]]:
    """The latest owner reactions per link set; a later label wins."""
    labels: dict[frozenset[str], tuple[str, ...]] = {}
    for message in _load(path):
        if message.get("reactions"):
            labels[frozenset(message["links"])] = tuple(message["reactions"])
    return labels


def record_sent(
    path: Path, destination: Destination, sent: Iterable[tuple[int, Iterable[str]]]
) -> None:
    messages = _load(path)
    known = {(m["destination"], m["message_id"]) for m in messages}
    for message_id, links in sent:
        if (str(destination), message_id) not in known:
            messages.append(
                {
                    "destination": str(destination),
                    "message_id": message_id,
                    "links": sorted(set(links)),
                    "reactions": None,
                }
            )
    _save(path, messages)


def record_reactions(db: Connection, path: Path) -> int:
    """Copy the latest observed reactions of remembered messages; count changes."""
    messages = _load(path)
    changed = 0
    for message in messages:
        row = db.execute(
            """
            SELECT reaction FROM telegram_reaction_observations
            WHERE destination = ? AND message_id = ? ORDER BY id DESC LIMIT 1
            """,
            (message["destination"], message["message_id"]),
        ).fetchone()
        if row is None:
            continue
        # The memory file keeps a list, as labels recorded before one reaction.
        reactions = [row[0]] if row[0] else None
        if reactions != message["reactions"]:
            message["reactions"] = reactions
            changed += 1
    if changed:
        _save(path, messages)
    return changed


def restore_reactions(
    path: Path,
    setter: ReactionSetter,
    destination: Destination,
    sent: Mapping[int, Iterable[str]],
) -> int:
    """Put remembered reactions on sent messages with identical link sets."""
    labels = remembered_reactions(path)
    restored = 0
    for message_id, links in sent.items():
        reactions = labels.get(frozenset(links))
        if not reactions:
            continue
        try:
            _with_waits(
                partial(setter.set_reactions, destination, message_id, reactions),
                destination,
            )
        except (
            RetryDelivery,
            RejectDelivery,
            UncertainDelivery,
            TelegramAuthenticationError,
        ) as error:
            log(
                "reaction_memory",
                f"Could not restore reactions on message {message_id} in channel "
                f"{destination}: {error}",
                level="ERROR",
                source_id=destination,
            )
            continue
        restored += 1
    return restored


def _with_waits(call: Callable[[], None], destination: Destination) -> None:
    while True:
        try:
            return call()
        except RetryDelivery as error:
            # FLOOD_WAIT_X asks for X seconds; no maximum is documented.
            if error.retry_after <= 0:
                raise
            log(
                "reaction_memory",
                f"Telegram asked to pause for {error.retry_after} s; waiting.",
                level="WARN",
                source_id=destination,
            )
            sleep(error.retry_after)
