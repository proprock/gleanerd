import re
from dataclasses import dataclass
from sqlite3 import Connection
from urllib.parse import urlsplit

from gleanerd.config import Config, source_processing
from gleanerd.model import ModelClient, ModelError, ModelSource
from gleanerd.preferences import selection_profile_key
from gleanerd.storage import (
    PendingPublication,
    StoryUpdate,
    get_publication,
    selected_story_updates,
    story_publications,
)

_MAX_DESCRIPTION = 280
_RAW_URL = re.compile(r"""(?:https?://|www\.)[^\s<>"']+""", re.IGNORECASE)


@dataclass(frozen=True)
class SourceLink:
    publication_id: int
    source_id: str
    url: str
    contribution: str


@dataclass(frozen=True)
class DigestEntry:
    story_id: str
    number: int
    topic: str
    description: str
    language: str | None
    contribution: str
    source_id: str
    source_links: tuple[SourceLink, ...]

    def render_text(self) -> str:
        attribution = "\n".join(
            f"{link.source_id} {link.url}" for link in self.source_links
        )
        return "\n\n".join(
            part for part in (self.description, attribution or self.source_id) if part
        )


def build_digest_entries(
    db: Connection, config: Config, *, client: ModelClient | None, limit: int = 100
) -> list[DigestEntry]:
    if limit < 1:
        raise ValueError("The digest entry limit must be positive.")
    profile_key = selection_profile_key(config, client)
    entries = []
    updates = list(selected_story_updates(db, profile_key, limit=limit))
    for topic, update in updates:
        representative = get_publication(db, update.publication_id)
        if representative is None:
            continue
        description = _description(config, client, update)
        entries.append(
            DigestEntry(
                update.story_id,
                update.number,
                topic,
                description,
                representative.publication.language,
                update.contribution,
                update.source_id,
                _links(db, update, representative),
            )
        )
    return entries


def _description(
    config: Config, client: ModelClient | None, update: StoryUpdate
) -> str:
    text = " ".join(_RAW_URL.sub("", update.excerpt).split())
    if text and client:
        permission = source_processing(config, update.source_id)
        if client.allows(permission):
            try:
                return client.summarize(
                    ModelSource(update.publication_id, text, permission)
                )
            except ModelError:
                pass
    if len(text) <= _MAX_DESCRIPTION:
        return text
    prefix = text[: _MAX_DESCRIPTION - 1]
    return (prefix.rsplit(" ", 1)[0] if " " in prefix else prefix) + "…"


def _links(
    db: Connection, update: StoryUpdate, representative: PendingPublication
) -> tuple[SourceLink, ...]:
    sources = [(representative, update.contribution)]
    sources.extend(story_publications(db, update.story_id))
    urls = set()
    links = []
    for item, contribution in sources:
        url = item.publication.original_url
        if url and url not in urls and _is_source_url(url):
            urls.add(url)
            links.append(
                SourceLink(item.id, item.publication.source_id, url, contribution)
            )
    return tuple(links)


def _is_source_url(url: str) -> bool:
    if any(character.isspace() or ord(character) < 32 for character in url):
        return False
    try:
        split = urlsplit(url)
        return (
            split.scheme in {"http", "https"}
            and bool(split.hostname)
            and split.username is None
        )
    except ValueError:
        return False
