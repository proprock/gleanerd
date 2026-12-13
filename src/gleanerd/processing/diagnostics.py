"""Opt-in, in-memory grouping traces without publication content."""

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar

_events: ContextVar[list[dict] | None] = ContextVar(
    "grouping_diagnostics", default=None
)


@contextmanager
def observe_grouping() -> Generator[list[dict]]:
    events: list[dict] = []
    token = _events.set(events)
    try:
        yield events
    finally:
        _events.reset(token)


def record_grouping(event: str, **fields: object) -> None:
    if (events := _events.get()) is not None:
        events.append({"event": event, **fields})


def observing_grouping() -> bool:
    return _events.get() is not None
