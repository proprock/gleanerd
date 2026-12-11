"""Aggregate activity for one CLI cycle without logging source or model data."""

import json
import sys
from collections import Counter
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from time import perf_counter
from uuid import uuid4


@dataclass
class _Stage:
    started_at: str | None = None
    ended_at: str | None = None
    elapsed: float = 0
    runs: int = 0
    counts: Counter[str] = field(default_factory=Counter)
    failures: Counter[str] = field(default_factory=Counter)

    def report(self) -> dict[str, object]:
        return {
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "elapsed_ms": round(self.elapsed * 1000, 3),
            "runs": self.runs,
            "counts": dict(self.counts),
            "failures": dict(self.failures),
        }


_cycle: ContextVar[dict[str, _Stage] | None] = ContextVar("cycle_metrics", default=None)


def _utc_timestamp() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _stage(name: str) -> _Stage | None:
    stages = _cycle.get()
    if stages is None:
        return None
    if (stage := stages.get(name)) is None:
        stage = stages[name] = _Stage()
    return stage


def observing_cycle() -> bool:
    return _cycle.get() is not None


@contextmanager
def observe_cycle() -> Generator[None]:
    stages: dict[str, _Stage] = {}
    token = _cycle.set(stages)
    cycle_id = uuid4().hex
    outcome = "completed"
    try:
        with measure("cycle"):
            yield
    except BaseException:
        outcome = "failed"
        raise
    finally:
        _cycle.reset(token)
        cycle = stages.pop("cycle")
        print(
            json.dumps(
                {
                    "event": "processing_cycle",
                    "cycle_id": cycle_id,
                    "outcome": outcome,
                    **cycle.report(),
                    "stages": {name: stage.report() for name, stage in stages.items()},
                }
            ),
            file=sys.stderr,
            flush=True,
        )


@contextmanager
def measure(name: str) -> Generator[None]:
    stage = _stage(name)
    if stage is None:
        yield
        return
    if stage.started_at is None:
        stage.started_at = _utc_timestamp()
    start = perf_counter()
    try:
        yield
    finally:
        stage.elapsed += perf_counter() - start
        stage.ended_at = _utc_timestamp()
        stage.runs += 1


def count(name: str, **counts: int) -> None:
    if stage := _stage(name):
        stage.counts.update(counts)


def model_failure(name: str, reason: str) -> None:
    if stage := _stage(name):
        stage.failures[reason] += 1
