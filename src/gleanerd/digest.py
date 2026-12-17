import re
from dataclasses import dataclass
from sqlite3 import Connection
from urllib.parse import urlsplit

from gleanerd.config import Config, source_processing
from gleanerd.model import ModelClient, ModelError, ModelSource, observe_model
from gleanerd.preferences import selection_profile_key
from gleanerd.processing.repeats import comparison_key
from gleanerd.storage import (
    PendingPublication,
    StoryUpdate,
    get_publication,
    selected_story_updates,
    story_publications,
    telegram_channel_ids,
)

_MAX_DESCRIPTION = 280
_TELEGRAM_FORWARD = re.compile(r"https://t\.me/c/[0-9]+/[0-9]+")
_RAW_URL = re.compile(r"""(?:https?://|www\.)[^\s<>"']+""", re.IGNORECASE)


@dataclass(frozen=True)
class SourceLink:
    publication_id: int
    source_id: str
    url: str
    contribution: str

    @property
    def label(self) -> str:
        if self.contribution == "repeat":
            return f"{self.source_id} (copy)"
        if self.contribution == "forward":
            return f"{self.source_id} (forward)"
        return self.source_id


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
            f"{link.label} {link.url}" for link in self.source_links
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
                with observe_model("model_excerpt"):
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
    original = _telegram_original(db, sources) if update.number == 1 else None
    links = [original] if original is not None else []
    urls = {original.url} if original is not None else set()
    original_item = get_publication(db, original.publication_id) if original else None
    original_text = (
        comparison_key(original_item.publication.text)
        if original
        and original_item
        and original_item.publication.original_url == original.url
        else ""
    )
    for item, contribution in sources:
        publication = item.publication
        url = publication.original_url
        if not url or url in urls or not is_source_url(url):
            continue
        urls.add(url)
        if original and contribution not in {"repeat", "update", "correction"}:
            if original_text and original_text == comparison_key(publication.text):
                contribution = "repeat"
            elif publication.forward_reference:
                contribution = "forward"
        links.append(SourceLink(item.id, publication.source_id, url, contribution))
    return tuple(links)


def _telegram_original(
    db: Connection, sources: list[tuple[PendingPublication, str]]
) -> SourceLink | None:
    representative = sources[0][0]
    key = comparison_key(representative.publication.text)
    references = {
        ref: item
        for item, _ in sources
        if (ref := item.publication.forward_reference)
        and _TELEGRAM_FORWARD.fullmatch(ref)
        and (
            item.id == representative.id
            or (key and comparison_key(item.publication.text) == key)
        )
    }
    if len(references) != 1:
        return None

    ((reference, forwarded),) = references.items()
    channel_ids = telegram_channel_ids(db)
    for item, _ in sources:
        publication = item.publication
        channel_id = channel_ids.get(publication.source_id)
        if (
            channel_id
            and f"https://t.me/c/{channel_id}/{publication.native_id}" == reference
        ):
            url = publication.original_url
            return SourceLink(
                item.id,
                publication.source_id,
                url if url and is_source_url(url) else reference,
                "original",
            )
    return SourceLink(forwarded.id, "Telegram original", reference, "original")


def is_source_url(url: str) -> bool:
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
