import logging
from collections.abc import Iterator
from html.parser import HTMLParser
from pathlib import Path

from reader import Entry, Reader, UpdateError, make_reader

from gleanerd.diagnostics import describe, without_query
from gleanerd.publications import Publication

_BLOCK_TAGS = {"br", "blockquote", "div", "h1", "h2", "h3", "li", "p", "pre", "tr"}


class _FeedText(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _BLOCK_TAGS:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in _BLOCK_TAGS:
            self.parts.append(" ")


def open_feed_cache(path: Path) -> Reader:
    # reader logs every request. Report failures through the application.
    logging.getLogger("reader").propagate = False
    return make_reader(str(path), feed_root=None, search_enabled=False)


def refresh_feed(cache: Reader, url: str) -> str | None:
    """Refresh one configured feed; the reason it failed, or None.

    Cached entries are kept when the publisher fails. The reason names the
    feed without its query, where access keys may travel.
    """
    cache.add_feed(url, exist_ok=True)
    try:
        cache.update_feed(url)
    except UpdateError as error:
        return describe(error).replace(url, without_query(url))
    return None


def cached_publications(
    cache: Reader, *, source_id: str, url: str
) -> Iterator[Publication]:
    for entry in cache.get_entries(feed=url):
        yield _to_publication(entry, source_id)


def _to_publication(entry: Entry, source_id: str) -> Publication:
    content = entry.get_content()
    body = content.value.strip() if content else ""
    if content and content.is_html:
        parser = _FeedText()
        parser.feed(body)
        parser.close()
        body = " ".join("".join(parser.parts).split())

    retrieved_at = entry.last_updated or entry.added
    if retrieved_at is None:
        raise ValueError("A cached entry is missing its retrieval time.")

    return Publication(
        source_id=source_id,
        native_id=entry.id,
        text="\n\n".join(part for part in (entry.title, body) if part),
        original_url=entry.link,
        retrieved_at=retrieved_at,
        published_at=entry.published,
        language=content.language if content else None,
    )
