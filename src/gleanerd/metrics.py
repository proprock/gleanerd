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
    details: Counter[str] = field(default_factory=Counter)
    failures: Counter[str] = field(default_factory=Counter)
    latencies: list[float] = field(default_factory=list)

    def report(self) -> dict[str, object]:
        result: dict[str, object] = {
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "elapsed_ms": round(self.elapsed * 1000, 3),
            "runs": self.runs,
            "counts": dict(self.counts),
            "details": dict(self.details),
            "failures": dict(self.failures),
        }
        if self.latencies:
            # Nearest rank over all measured attempts, including failures.
            result["p95_ms"] = round(
                sorted(self.latencies)[-1 - len(self.latencies) // 20] * 1000, 3
            )
        return result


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
def observe_cycle(*, emit: bool = True) -> Generator[dict[str, _Stage]]:
    stages: dict[str, _Stage] = {}
    token = _cycle.set(stages)
    cycle_id = uuid4().hex
    outcome = "completed"
    try:
        with measure("cycle"):
            yield stages
    except BaseException:
        outcome = "failed"
        raise
    finally:
        _cycle.reset(token)
        cycle = stages.pop("cycle")
        if emit:
            report = {
                "event": "processing_cycle",
                "cycle_id": cycle_id,
                "outcome": outcome,
                **cycle.report(),
                "stages": {name: stage.report() for name, stage in stages.items()},
            }
            print(json.dumps(report), file=sys.stderr, flush=True)


@contextmanager
def measure(name: str) -> Generator[None]:
    stage = _stage(name)
    if stage is None:
        yield
        return
    if stage.started_at is None:
        stage.started_at = _utc_timestamp()
    start = perf_counter()
    failed = False
    try:
        yield
    except Exception:
        failed = True
        raise
    finally:
        elapsed = perf_counter() - start
        stage.elapsed += elapsed
        if name.startswith("model_"):
            stage.latencies.append(elapsed)
            if failed:
                stage.details["failed_ms"] += round(elapsed * 1000)
            bucket = next(
                (f"lt_{s}s" for s in (1, 5, 15, 30, 60) if elapsed < s), "ge_60s"
            )
            stage.details[f"latency_{bucket}"] += 1
        stage.ended_at = _utc_timestamp()
        stage.runs += 1


def count(name: str, **counts: int) -> None:
    if stage := _stage(name):
        stage.counts.update(counts)


def detail(name: str, **values: int) -> None:
    if stage := _stage(name):
        stage.details.update(values)


def queue_details(
    name: str, snapshot: tuple[int, int, int, int], *, attempts: int | None = None
) -> None:
    pending, age, retries, invalidated = snapshot
    if attempts is None:
        detail(name, pending_after=pending, oldest_after_s=age)
    else:
        # Both queues order never-attempted work before retries.
        fresh = min(attempts, pending - retries)
        detail(
            name,
            pending_before=pending,
            oldest_before_s=age,
            fresh_attempts=fresh,
            retry_attempts=attempts - fresh,
            profile_invalidations=invalidated,
        )


def model_failure(name: str, reason: str) -> None:
    if stage := _stage(name):
        stage.failures[reason] += 1
