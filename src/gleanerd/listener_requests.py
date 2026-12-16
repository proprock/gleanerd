"""Hand Telegram commands to the running listener, which owns the session.

The listener holds ``listener.lock`` while it runs. A Telegram command started
meanwhile stores a request in the database and waits; the listener runs it in
a worker thread through its own connected client and stores the outcome.
"""

import fcntl
import json
import sys
import traceback
from collections.abc import Callable, Generator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import Connection
from time import sleep

from gleanerd.diagnostics import describe
from gleanerd.storage import open_database, write_transaction

LOCK_NAME = "listener.lock"
_POLL_SECONDS = 1.0


class ListenerBusyError(RuntimeError):
    """Another listener already holds the Telegram session."""


@dataclass(frozen=True)
class RequestOutcome:
    exit_code: int
    output: str


@contextmanager
def listener_lock(data_dir: Path) -> Generator[None]:
    """Hold the listener lock for the whole run; a second listener is refused."""
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(data_dir / LOCK_NAME, "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ListenerBusyError(
                "Another Telegram listener is running. Stop it first."
            ) from None
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def listener_running(data_dir: Path) -> bool:
    path = data_dir / LOCK_NAME
    if not path.exists():
        return False
    with open(path) as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(handle, fcntl.LOCK_UN)
        return False


def _now() -> str:
    return datetime.now(UTC).isoformat()


def submit_request(
    db: Connection, command: str, arguments: Mapping[str, object]
) -> int:
    with write_transaction(db):
        cursor = db.execute(
            """INSERT INTO telegram_requests (command, arguments, created_at)
            VALUES (?, ?, ?)""",
            (command, json.dumps(dict(arguments), ensure_ascii=False), _now()),
        )
    assert cursor.lastrowid is not None
    return cursor.lastrowid


def wait_for_request(
    database: Path,
    request_id: int,
    *,
    alive: Callable[[], bool],
    poll: float = _POLL_SECONDS,
) -> RequestOutcome:
    """Wait for the listener's outcome; give up if the listener stops first."""
    with closing(open_database(database)) as db:
        while True:
            row = db.execute(
                "SELECT status, exit_code, output FROM telegram_requests WHERE id = ?",
                (request_id,),
            ).fetchone()
            if row is not None and row["status"] in {"done", "failed"}:
                return RequestOutcome(row["exit_code"], row["output"] or "")
            if not alive():
                with write_transaction(db):
                    taken = db.execute(
                        """UPDATE telegram_requests
                        SET status = 'failed', exit_code = 1, finished_at = ?,
                            output = 'The listener stopped before the request ran.'
                        WHERE id = ? AND status = 'pending'""",
                        (_now(), request_id),
                    ).rowcount
                if taken:
                    return RequestOutcome(
                        1, "The Telegram listener stopped. Run the command again."
                    )
            sleep(poll)


def claim_request(db: Connection) -> tuple[int, str, dict[str, object]] | None:
    with write_transaction(db):
        row = db.execute(
            """SELECT id, command, arguments FROM telegram_requests
            WHERE status = 'pending' ORDER BY id LIMIT 1"""
        ).fetchone()
        if row is None:
            return None
        db.execute(
            "UPDATE telegram_requests SET status = 'running' WHERE id = ?", (row["id"],)
        )
    return row["id"], row["command"], json.loads(row["arguments"])


def finish_request(db: Connection, request_id: int, outcome: RequestOutcome) -> None:
    with write_transaction(db):
        db.execute(
            """UPDATE telegram_requests
            SET status = ?, exit_code = ?, output = ?, finished_at = ?
            WHERE id = ?""",
            (
                "done" if outcome.exit_code == 0 else "failed",
                outcome.exit_code,
                outcome.output,
                _now(),
                request_id,
            ),
        )


def fail_stale_requests(db: Connection) -> None:
    """A request left running by a stopped listener did not finish."""
    with write_transaction(db):
        db.execute(
            """UPDATE telegram_requests
            SET status = 'failed', exit_code = 1, finished_at = ?,
                output = 'The listener stopped while the request ran; check --status.'
            WHERE status = 'running'""",
            (_now(),),
        )


def run_pending_request(
    database: Path, handler: Callable[[str, dict[str, object]], RequestOutcome]
) -> bool:
    """Run the oldest pending request; return whether there was one."""
    with closing(open_database(database)) as db:
        claimed = claim_request(db)
    if claimed is None:
        return False
    request_id, command, arguments = claimed
    try:
        outcome = handler(command, arguments)
    except Exception as error:  # noqa: BLE001 - the listener must keep running
        print(
            f"Telegram request {request_id} '{command}' failed: {describe(error)}\n"
            f"{traceback.format_exc().rstrip()}",
            file=sys.stderr,
        )
        outcome = RequestOutcome(1, f"{type(error).__name__}: {error}")
    with closing(open_database(database)) as db:
        finish_request(db, request_id, outcome)
    return True
