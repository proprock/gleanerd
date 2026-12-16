"""Log text that is enough to diagnose a failure on the owner's machine.

Logs stay on the owner's computer, so channel titles, IDs and feed URLs may
appear. Tokens, keys, passwords, session data and publication text may not:
a URL loses its query and fragment, where access keys travel.
"""

from typing import TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit

if TYPE_CHECKING:
    from gleanerd.config import Config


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


def channel_label(config: Config, destination: object) -> str:
    """An output channel's ID with the topics routed to it, for a log line."""
    names = []
    for topic, routed in sorted(config.destinations.items()):
        if str(routed) == str(destination):
            settings = config.topics.get(topic)
            title = settings.get("title") if isinstance(settings, dict) else None
            names.append(f"{topic} '{title}'" if title else topic)
    return f"{destination} ({', '.join(names)})" if names else str(destination)
