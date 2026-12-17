from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from html import escape
from typing import Protocol

from gleanerd.config import Config, ConfigError, Destination
from gleanerd.digest import DigestEntry, SourceLink, is_source_url
from gleanerd.hashtags import make_tag

TELEGRAM_TEXT_LIMIT = 4096
TELEGRAM_CAPTION_LIMIT = 1024
_TELEGRAM_HTML_LIMIT = 32_768
# Wide enough between hashtags to tap the intended one.
_EM_SPACE = "\u2003"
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
    # Rejected publications (ID, revision) this trash part reports.
    rejected: tuple[tuple[int, int], ...] = ()


def render_topic_parts(
    entries: Iterable[DigestEntry],
    destinations: Mapping[str, Destination],
    *,
    max_units: int = TELEGRAM_TEXT_LIMIT,
    album_versions: frozenset[StoryVersion] = frozenset(),
    code_blocks: Mapping[StoryVersion, str] | None = None,
    debug: bool = False,
    topic_tags: Mapping[str, str] | None = None,
) -> list[DigestPart]:
    """Build Telegram messages in topic order, preserving entry boundaries.

    A topic in topic_tags carries its hashtag in each message's source line.
    """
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
    topic_tags = topic_tags or {}
    for topic, batch in by_topic.items():
        parts.extend(
            _render_parts(
                batch,
                topic,
                destinations[topic],
                max_units,
                album_versions,
                code_blocks,
                topic_tags.get(topic),
            )
        )
    if not debug:
        return parts
    return add_debug_parts(
        parts,
        [entry for batch in by_topic.values() for entry in batch],
        max_units=max_units,
    )


def shared_topic_tags(config: Config) -> dict[str, str]:
    """Hashtags for topics that share a channel, from their title or key."""
    topics_by_channel: dict[Destination, list[str]] = {}
    for topic, destination in config.destinations.items():
        topics_by_channel.setdefault(destination, []).append(topic)
    tags = {}
    for topics in topics_by_channel.values():
        if len(topics) < 2:
            continue
        for topic in topics:
            values = config.topics.get(topic)
            title = values.get("title") if isinstance(values, dict) else None
            name = title if isinstance(title, str) else topic.rpartition(".")[2]
            if tag := make_tag(name) or make_tag(topic):
                tags[topic] = tag
    return tags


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
    topic: str,
    destination: Destination,
    max_units: int,
    album_versions: frozenset[StoryVersion],
    code_blocks: Mapping[StoryVersion, str],
    topic_tag: str | None = None,
) -> Iterable[DigestPart]:
    html: list[str] = []
    updates: list[StoryVersion] = []
    units = html_bytes = 0
    current: object = None

    def part() -> DigestPart:
        return DigestPart(topic, destination, "\n\n".join(html), units, tuple(updates))

    # A message holds news of one source, under a line linking that source;
    # each source's news is kept together, in order of its first news.
    order: dict[object, int] = {}
    for entry in entries:
        order.setdefault(_source_key(entry), len(order))
    entries = sorted(entries, key=lambda entry: order[_source_key(entry)])
    for entry in entries:
        version = (entry.story_id, entry.number)
        key = _source_key(entry)
        header = _source_header(entry, topic_tag)
        header_units = _units(header[0]) + 1 if header else 0
        header_bytes = len(header[1].encode()) + 1 if header else 0
        entry_limit = (
            min(max_units, TELEGRAM_CAPTION_LIMIT)
            if version in album_versions
            else max_units
        ) - header_units
        body, size = _render_entry(entry, entry_limit, header_source=key)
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
            key != current
            or updates[-1] in album_versions
            or version in album_versions
            or units + 2 + size > max_units
            or html_bytes + 2 + body_bytes > _TELEGRAM_HTML_LIMIT
        ):
            yield part()
            html.clear()
            updates.clear()
            units = html_bytes = 0
        if not html and header:
            # The source line and the first news share the first block.
            body = header[1] + "\n" + body
            size += header_units
            body_bytes += header_bytes
        current = key
        separator = 2 if html else 0
        units += size + separator
        html_bytes += body_bytes + separator
        html.append(body)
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


def _lead_link(entry: DigestEntry) -> SourceLink | None:
    return next(
        (
            link
            for link in entry.source_links
            if is_source_url(link.url)
            and len(_anchor("1", link.url).encode()) <= _TELEGRAM_HTML_LIMIT
        ),
        None,
    )


def _source_key(entry: DigestEntry) -> str | None:
    """The source of an entry's first link, which heads its message."""
    lead = _lead_link(entry)
    return lead.source_id if lead else None


def _source_header(
    entry: DigestEntry, topic_tag: str | None = None
) -> tuple[str, str] | None:
    """The plain and HTML line naming the entry's source, linked when public.

    The source's hashtag and, in a shared channel, the topic's follow it.
    """
    lead = _lead_link(entry)
    tags = [f"#{tag}" for tag in (lead and lead.tag, topic_tag) if tag]
    if lead is None:
        return (tags[0], tags[0]) if tags else None
    name = lead.channel_name
    url = lead.channel_url
    html = _anchor(name, url) if url else escape(name, quote=False)
    return _EM_SPACE.join((name, *tags)), _EM_SPACE.join((html, *tags))


def _link_labels(link: SourceLink, header_source: str | None) -> tuple[str, ...]:
    """Labels from shortest to longest: the header's source needs no name."""
    if link.source_id == header_source:
        return (link.headline,) if link.headline else ()
    return tuple(
        dict.fromkeys(label for label in (link.label, link.channel_label) if label)
    )


def _render_entry(
    entry: DigestEntry, max_units: int, *, header_source: str | None = None
) -> tuple[str, int]:
    description = entry.description.strip()
    links = [
        (_link_labels(link, header_source), link.url)
        for link in entry.source_links
        if is_source_url(link.url)
        and len(_anchor("1", link.url).encode()) <= _TELEGRAM_HTML_LIMIT
    ]
    if not links:
        body = _shorten(description or entry.source_id or "…", max_units)
        return escape(body, quote=False), _units(body)

    # One link per line. The description keeps its room; only the first link
    # may shorten it.
    separator = 2 if description else 0
    anchors, link_units, anchor_bytes = _fit_links(
        links,
        max_units - _units(description) - separator,
        _TELEGRAM_HTML_LIMIT
        - len(escape(description, quote=False).encode())
        - separator,
    )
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


_BARE_LINK = "link"


def _fit_links(
    links: list[tuple[tuple[str, ...], str]], max_units: int, max_bytes: int
) -> tuple[list[str], int, int]:
    """Source link lines with the longest labels that fit.

    Keep as many links as possible with bare labels first (the first link
    always), then widen labels (channel, then headline) in link order while
    they fit, so a long early label never drops a later link.
    """

    def item(index: int, label: str, url: str) -> tuple[str, int, int]:
        # Every item but the first adds a line break before it.
        text = _anchor(label, url)
        gap = 1 if index else 0
        return text, gap + _units(label), gap + len(text.encode())

    chosen: list[tuple[str, int, int]] = []
    units = size = 0
    for index, (_, url) in enumerate(links):
        text, item_units, item_bytes = item(index, _BARE_LINK, url)
        if index and (units + item_units > max_units or size + item_bytes > max_bytes):
            break
        chosen.append((text, item_units, item_bytes))
        units += item_units
        size += item_bytes
    # Widen labels a level at a time, counting from the shortest label: every
    # link gets its channel before any link gets a headline.
    depth = max((len(labels) for labels, _ in links), default=0)
    for level in range(1, depth + 1):
        for index, (labels, url) in enumerate(links[: len(chosen)]):
            if level > len(labels):
                continue
            _, base_units, base_bytes = chosen[index]
            text, item_units, item_bytes = item(index, labels[-level], url)
            if (
                units - base_units + item_units <= max_units
                and size - base_bytes + item_bytes <= max_bytes
            ):
                chosen[index] = (text, item_units, item_bytes)
                units += item_units - base_units
                size += item_bytes - base_bytes
    return [text for text, _, _ in chosen], units, size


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


class TelegramAuthenticationError(RuntimeError):
    """Telegram credentials must be fixed before any queued part can be sent."""
