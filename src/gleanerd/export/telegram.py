from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from html import escape
from typing import Protocol

from gleanerd.config import ConfigError, Destination
from gleanerd.digest import DigestEntry, is_source_url

TELEGRAM_TEXT_LIMIT = 4096
_TELEGRAM_HTML_LIMIT = 32_768
type StoryVersion = tuple[str, int]


class Sender(Protocol):
    def send(self, destination: Destination, html: str, /) -> int: ...


@dataclass(frozen=True)
class DigestPart:
    topic: str
    destination: Destination
    html: str
    text_units: int
    updates: tuple[StoryVersion, ...]


def render_topic_parts(
    entries: Iterable[DigestEntry],
    destinations: Mapping[str, Destination],
    *,
    max_units: int = TELEGRAM_TEXT_LIMIT,
) -> list[DigestPart]:
    """Build Telegram messages in topic order, preserving entry boundaries."""
    if not 1 <= max_units <= TELEGRAM_TEXT_LIMIT:
        raise ValueError(
            f"Telegram text limit must be from 1 to {TELEGRAM_TEXT_LIMIT}."
        )
    by_topic: dict[str, list[DigestEntry]] = {}
    for entry in entries:
        if entry.topic not in destinations:
            raise ConfigError(
                f"Topic '{entry.topic}' is missing a Telegram destination."
            )
        by_topic.setdefault(entry.topic, []).append(entry)

    parts = []
    for topic, topic_entries in by_topic.items():
        html: list[str] = []
        updates: list[StoryVersion] = []
        units = html_bytes = 0
        for entry in topic_entries:
            body, size = _render_entry(entry, max_units)
            body_bytes = len(body.encode())
            if html and (
                units + 2 + size > max_units
                or html_bytes + 2 + body_bytes > _TELEGRAM_HTML_LIMIT
            ):
                parts.append(
                    DigestPart(
                        topic,
                        destinations[topic],
                        "\n\n".join(html),
                        units,
                        tuple(updates),
                    )
                )
                html, updates, units, html_bytes = [], [], 0, 0
            separator = 2 if html else 0
            units += size + separator
            html_bytes += body_bytes + separator
            html.append(body)
            updates.append((entry.story_id, entry.number))
        if html:
            parts.append(
                DigestPart(
                    topic, destinations[topic], "\n\n".join(html), units, tuple(updates)
                )
            )
    return parts


def _render_entry(entry: DigestEntry, max_units: int) -> tuple[str, int]:
    description = entry.description.strip()
    links = [
        (link.source_id or entry.source_id, link.url)
        for link in entry.source_links
        if is_source_url(link.url)
        and len(_anchor("1", link.url).encode()) <= _TELEGRAM_HTML_LIMIT
    ]
    if not links:
        body = _shorten(description or entry.source_id or "…", max_units)
        return escape(body, quote=False), _units(body)

    label, url = links[0]
    label = _shorten(label or "1", max_units)
    anchor = _anchor(label, url)
    if len(anchor.encode()) > _TELEGRAM_HTML_LIMIT:
        label = "1"
        anchor = _anchor(label, url)
    anchors = [anchor]
    anchor_bytes = len(anchor.encode())
    desc_bytes = len(escape(description, quote=False).encode())
    link_units = _units(label)
    description_units = _units(description)
    separator = 2 if description else 0
    for extra_label, extra_url in links[1:]:
        extra_label = extra_label or str(len(anchors) + 1)
        size = 1 + _units(extra_label)
        extra_anchor = _anchor(extra_label, extra_url)
        extra_bytes = 1 + len(extra_anchor.encode())
        if (
            description_units + separator + link_units + size > max_units
            or desc_bytes + separator + anchor_bytes + extra_bytes
            > _TELEGRAM_HTML_LIMIT
        ):
            break
        anchors.append(extra_anchor)
        link_units += size
        anchor_bytes += extra_bytes

    if description:
        description = _shorten(description, max_units - link_units - 2)
        description = _shorten_escaped(
            description, _TELEGRAM_HTML_LIMIT - anchor_bytes - 2
        )
    if description:
        return "\n\n".join(
            (escape(description, quote=False), "\n".join(anchors))
        ), _units(description) + 2 + link_units
    return "\n".join(anchors), link_units


def _anchor(label: str, url: str) -> str:
    return f'<a href="{escape(url, quote=True)}">{escape(label, quote=False)}</a>'


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _shorten(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if _units(text) <= limit:
        return text
    # Decoding with ignore omits any surrogate split by the UTF-16 boundary.
    prefix = text.encode("utf-16-le")[: (limit - 1) * 2].decode(
        "utf-16-le", errors="ignore"
    )
    return prefix.rstrip() + "…"


def _shorten_escaped(text: str, byte_limit: int) -> str:
    if len(escape(text, quote=False).encode()) <= byte_limit:
        return text
    if byte_limit < 3:
        return ""
    size = 3  # UTF-8 bytes for the ellipsis.
    end = 0
    for character in text:
        size += len(escape(character, quote=False).encode())
        if size > byte_limit:
            break
        end += 1
    return text[:end].rstrip() + "…"


class RetryDelivery(RuntimeError):
    def __init__(self, message: str, *, retry_after: int = 0):
        super().__init__(message)
        self.retry_after = retry_after


class RejectDelivery(RuntimeError):
    """Telegram confirmed a permanent rejection."""


class UncertainDelivery(RuntimeError):
    """A message may have been accepted without a usable confirmation."""


class BotAuthenticationError(RuntimeError):
    """The bot credentials must be fixed before any queued part can be sent."""
