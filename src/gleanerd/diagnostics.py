"""Log text that is enough to diagnose a failure on the owner's machine.

Logs stay on the owner's computer, so channel titles, IDs and feed URLs may
appear. Tokens, keys, passwords, session data and publication text may not:
a URL loses its query and fragment, where access keys travel.
"""

import sys
import traceback
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit, urlunsplit

if TYPE_CHECKING:
    from gleanerd.config import Config


def _one_line(value: object) -> str:
    return str(value).replace("\r", r"\r").replace("\n", r"\n").replace("\t", r"\t")


def log(
    stage: str,
    message: str,
    *,
    level: Literal["INFO", "WARN", "ERROR"] = "INFO",
    source_id: object | None = None,
    source_title: str | None = None,
) -> None:
    """Write one timestamped operational line, leaving CLI reports on stdout."""
    timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
    source = _one_line(source_id) if source_id is not None else "-"
    if source_title:
        title = _one_line(source_title).replace('"', r"\"")
        source = f'{source} "{title}"'
    print(
        f"{timestamp} {level} {stage} [{source}] {_one_line(message)}",
        file=sys.stderr,
        flush=True,
    )


def describe(error: BaseException) -> str:
    """The error's class and message, followed by its causes."""
    parts = []
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen and len(parts) < 4:
        seen.add(id(current))
        text = str(current).strip()
        name = type(current).__name__
        notes = "; ".join(getattr(current, "__notes__", ()))
        parts.append(
            (f"{name}: {text}" if text else name) + (f" [{notes}]" if notes else "")
        )
        current = current.__cause__ or (
            None if current.__suppress_context__ else current.__context__
        )
    return " <- ".join(parts)


def describe_failure(error: BaseException) -> str:
    """Describe an unexpected failure without logging source code or locals."""
    details = describe(error)
    frames = traceback.extract_tb(error.__traceback__)
    if frames:
        locations = " ← ".join(
            f"{Path(frame.filename).name}:{frame.lineno}" for frame in frames
        )
        details = f"{details} ({locations})"
    if isinstance(error, BaseExceptionGroup):
        children = "; ".join(describe_failure(child) for child in error.exceptions)
        details = f"{details}: {children}"
    return details


def without_query(url: str) -> str:
    """A URL without query, fragment or user information, for a log line."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<invalid URL>"
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


def channel_title(config: Config, destination: object) -> str | None:
    """The configured topics routed to an output channel, for a log line."""
    names = []
    for topic, routed in sorted(config.destinations.items()):
        if str(routed) == str(destination):
            settings = config.topics.get(topic)
            title = settings.get("title") if isinstance(settings, dict) else None
            title = title or config.managed_topics.get(topic)
            names.append(f"{topic} '{title}'" if title else topic)
    return ", ".join(names) if names else None


def channel_label(config: Config, destination: object) -> str:
    """An output channel's ID with the topics routed to it, for a log line."""
    title = channel_title(config, destination)
    return f"{destination} ({title})" if title else str(destination)
