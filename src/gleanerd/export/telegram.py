import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from html import escape
from typing import Protocol

from gleanerd.config import ConfigError, Destination
from gleanerd.digest import DigestEntry, is_source_url

TELEGRAM_TEXT_LIMIT = 4096
TELEGRAM_CAPTION_LIMIT = 1024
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
    album: tuple[int, tuple[int, ...]] | None = None


_NAME_PAIR = re.compile(r"(?=\b([A-ZА-ЯЁ][^\W_]{2,}\s+[A-ZА-ЯЁ][^\W_]{2,})\b)")


def _article_groups(
    entries: list[DigestEntry],
) -> Iterable[tuple[list[DigestEntry], bool]]:
    # All members must share one name. Avoid chaining unrelated subjects.
    subjects = [
        {
            " ".join(pair.casefold().split())
            for pair in _NAME_PAIR.findall(entry.description)
        }
        for entry in entries
    ]
    used: set[int] = set()
    for i, entry in enumerate(entries):
        if i in used:
            continue
        group = [entry]
        common = subjects[i]
        for j in range(i + 1, len(entries)):
            if j not in used and (shared := common & subjects[j]):
                common = shared
                group.append(entries[j])
                used.add(j)
        yield group, len(group) > 1


def render_topic_parts(
    entries: Iterable[DigestEntry],
    destinations: Mapping[str, Destination],
    *,
    max_units: int = TELEGRAM_TEXT_LIMIT,
    group_articles: bool = False,
    album_versions: frozenset[StoryVersion] = frozenset(),
    caption_media: bool = False,
    code_blocks: Mapping[StoryVersion, str] | None = None,
    debug: bool = False,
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
        ordered = tuple(sorted(entry.source_links, key=_source_time_key))
        by_topic.setdefault(entry.topic, []).append(
            replace(entry, source_links=ordered)
        )

    parts = []
    code_blocks = code_blocks or {}
    if group_articles:
        by_channel: dict[Destination, list[DigestEntry]] = {}
        for topic, batch in by_topic.items():
            by_channel.setdefault(destinations[topic], []).extend(batch)
        for channel, articles in by_channel.items():
            for group, listed in _article_groups(articles):
                parts.extend(
                    _render_parts(
                        group,
                        channel,
                        max_units,
                        listed,
                        album_versions,
                        caption_media,
                        code_blocks,
                    )
                )
    else:
        for topic, batch in by_topic.items():
            parts.extend(
                _render_parts(
                    batch,
                    destinations[topic],
                    max_units,
                    False,
                    album_versions,
                    caption_media,
                    code_blocks,
                )
            )
    if not debug:
        return parts
    return add_debug_parts(
        parts,
        [entry for batch in by_topic.values() for entry in batch],
        max_units=max_units,
    )


def add_debug_parts(
    parts: list[DigestPart],
    entries: Iterable[DigestEntry],
    *,
    max_units: int = TELEGRAM_TEXT_LIMIT,
) -> list[DigestPart]:
    """Add current local-time diagnostics without changing ordinary parts."""
    by_version = {
        (entry.story_id, entry.number): replace(
            entry, source_links=tuple(sorted(entry.source_links, key=_source_time_key))
        )
        for entry in entries
    }
    with_debug = []
    for part in parts:
        with_debug.append(part)
        for version in part.updates:
            with_debug.extend(
                _render_debug_parts(by_version[version], part.destination, max_units)
            )
    return with_debug


def _source_time_key(link) -> tuple[bool, datetime]:
    published = link.published_at
    if published is None or published.utcoffset() is None:
        return True, datetime.max.replace(tzinfo=UTC)
    return False, published.astimezone(UTC)


def _render_parts(
    entries: list[DigestEntry],
    destination: Destination,
    max_units: int,
    listed: bool,
    album_versions: frozenset[StoryVersion],
    caption_media: bool,
    code_blocks: Mapping[StoryVersion, str],
) -> Iterable[DigestPart]:
    html: list[str] = []
    updates: list[StoryVersion] = []
    topics: dict[str, None] = {}
    units = html_bytes = 0

    def part() -> DigestPart:
        return DigestPart(
            ",".join(topics), destination, "\n\n".join(html), units, tuple(updates)
        )

    for entry in entries:
        version = (entry.story_id, entry.number)
        entry_limit = (
            min(max_units, TELEGRAM_CAPTION_LIMIT)
            if caption_media and version in album_versions
            else max_units
        )
        body, size = _render_entry(entry, entry_limit)
        if (
            listed
            and size + 2 <= entry_limit
            and len(body.encode()) + 4 <= _TELEGRAM_HTML_LIMIT
        ):
            body = "• " + body
            size += 2
        if (code := code_blocks.get(version)) and len(code) <= 1000:
            code_size = _units(code) + 2
            body_with_code = body + f"\n\n<pre>{escape(code, quote=False)}</pre>"
            if (
                size + code_size <= entry_limit
                and len(body_with_code.encode()) <= _TELEGRAM_HTML_LIMIT
            ):
                body = body_with_code
                size += code_size
        body_bytes = len(body.encode())
        if html and (
            updates[-1] in album_versions
            or version in album_versions
            or units + 2 + size > max_units
            or html_bytes + 2 + body_bytes > _TELEGRAM_HTML_LIMIT
        ):
            yield part()
            html.clear()
            updates.clear()
            topics.clear()
            units = html_bytes = 0
        separator = 2 if html else 0
        units += size + separator
        html_bytes += body_bytes + separator
        html.append(body)
        topics[entry.topic] = None
        updates.append(version)
    if html:
        yield part()


def _render_debug_parts(
    entry: DigestEntry, destination: Destination, max_units: int
) -> list[DigestPart]:
    links = entry.source_links
    if any(not is_source_url(link.url) for link in links):
        raise ConfigError("Debug export contains an invalid source link.")
    footer = f"ID: {entry.story_id} / v{entry.number}"
    times = [
        link.published_at.astimezone().strftime("%d.%m.%y %H:%M")
        if link.published_at is not None and link.published_at.utcoffset() is not None
        else "?"
        for link in links
    ]
    if (
        _units(footer) > max_units
        or len(escape(footer, quote=False).encode()) > _TELEGRAM_HTML_LIMIT
    ):
        return _small_debug_parts(entry, destination, max_units, times)
    chunks: list[tuple[list[str], list[str]]] = []
    plain: list[str] = []
    rendered: list[str] = []
    for index, (link, stamp) in enumerate(zip(links, times, strict=True), 1):
        label = f"{index}. {link.label}"
        line = f"{label} · {stamp}"
        html_line = f"{_anchor(label, link.url)} · {stamp}"
        if (
            _units(line + "\n\n" + footer) > max_units
            or len((html_line + footer).encode()) > _TELEGRAM_HTML_LIMIT
        ):
            label = str(index)
            line = f"{label} · {stamp}"
            html_line = f"{_anchor(label, link.url)} · {stamp}"
        if (
            _units(line + "\n\n" + footer) > max_units
            or len((html_line + footer).encode()) > _TELEGRAM_HTML_LIMIT
        ):
            return _small_debug_parts(entry, destination, max_units, times)
        candidate = "\n".join([*plain, line]) + "\n\n" + footer
        candidate_html = (
            "\n".join([*rendered, html_line]) + "\n\n" + escape(footer, quote=False)
        )
        if plain and (
            _units(candidate) > max_units
            or len(candidate_html.encode()) > _TELEGRAM_HTML_LIMIT
        ):
            chunks.append((plain, rendered))
            plain, rendered = [], []
        plain.append(line)
        rendered.append(html_line)
    if plain or not chunks:
        chunks.append((plain, rendered))
    result = []
    for plain, rendered in chunks:
        raw = "\n\n".join(filter(None, ("\n".join(plain), footer)))
        body = "\n\n".join(
            filter(None, ("\n".join(rendered), escape(footer, quote=False)))
        )
        result.append(DigestPart(entry.topic, destination, body, _units(raw), ()))
    return result


def _small_debug_parts(
    entry: DigestEntry, destination: Destination, max_units: int, times: list[str]
) -> list[DigestPart]:
    # In a tiny artificial limit, preserve the normal links and split plain metadata.
    raw = "\n".join(f"{index} · {stamp}" for index, stamp in enumerate(times, 1))
    raw += f"\n\nID: {entry.story_id} / v{entry.number}"
    chunks: list[str] = []
    chunk = ""
    for char in raw:
        if chunk and _units(chunk + char) > max_units:
            chunks.append(chunk)
            chunk = ""
        chunk += char
    if chunk:
        chunks.append(chunk)
    return [
        DigestPart(
            entry.topic, destination, escape(value, quote=False), _units(value), ()
        )
        for value in chunks
    ]


def _render_entry(entry: DigestEntry, max_units: int) -> tuple[str, int]:
    description = entry.description.strip()
    links = [
        (link.label or entry.source_id, link.url)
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
