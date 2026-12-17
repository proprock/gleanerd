import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from sqlite3 import Connection
from urllib.parse import urlsplit

from gleanerd.config import STORY_EXCERPT_LIMIT, Config, source_processing
from gleanerd.metrics import detail
from gleanerd.model import ModelClient, ModelError, ModelSource, observe_model
from gleanerd.processing.repeats import comparison_key
from gleanerd.storage import (
    PendingPublication,
    StoryUpdate,
    get_publication,
    selected_story_updates,
    story_publications,
    telegram_channel_ids,
    telegram_channel_titles,
    uncaptioned_forwards,
)

_MAX_DESCRIPTION = 280
_TELEGRAM_FORWARD = re.compile(r"https://t\.me/c/[0-9]+/[0-9]+")
_PARAGRAPH_BREAK = re.compile(r"\r?\n[^\S\r\n]*\r?\n")
_TELEGRAM_PUBLIC_POST = re.compile(r"/(?:s/)?([A-Za-z][A-Za-z0-9_]+)/[0-9]+/?")
_RAW_URL = re.compile(r"""(?:https?://|www\.)[^\s<>"']+""", re.IGNORECASE)


@dataclass(frozen=True)
class SourceLink:
    publication_id: int
    source_id: str
    url: str
    contribution: str
    title: str | None = None
    published_at: datetime | None = None

    @property
    def label(self) -> str:
        name = self.title or self.source_id
        if self.title is None and self.url.lower().startswith(
            ("https://t.me/", "http://t.me/")
        ):
            public = _TELEGRAM_PUBLIC_POST.fullmatch(urlsplit(self.url).path)
            if public:
                name = f"@{public[1]}"
            elif self.source_id != "Telegram original":
                name = "Telegram"
        if self.contribution == "repeat":
            return f"{name} (copy)"
        if self.contribution == "forward":
            return f"{name} (forward)"
        return name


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


_CORRECTION_CUE = re.compile(
    r"\b(?:correction|corrected|disput(?:e|es|ed)|retract(?:s|ed)?|denies|denied|"
    r"исправлени\w*|поправк\w*|уточнени\w*|опроверг\w*|оспорил\w*)\b",
    re.IGNORECASE,
)


def _late_correction(update: StoryUpdate, item: PendingPublication) -> str | None:
    """Quote a complete closing correction that the stored prefix cannot show."""
    if (
        update.contribution != "correction"
        or item.revision != 1
        or len(update.excerpt) != STORY_EXCERPT_LIMIT
    ):
        return None
    text = item.publication.text.strip()
    if not text.startswith(update.excerpt) or not text.endswith((".", "!", "?")):
        return None
    cue = _CORRECTION_CUE.search(text, STORY_EXCERPT_LIMIT)
    if not cue:
        return None
    start = max(
        (m.end() for m in re.finditer(r"(?<=[.!?…])\s+", text[: cue.start()])),
        default=0,
    )
    tail = comparison_key(text[start:])
    if len(tail) <= _MAX_DESCRIPTION and not _RAW_URL.search(tail):
        return tail
    return None


def _direct_text(
    config: Config, update: StoryUpdate, item: PendingPublication
) -> str | None:
    if update.excerpt != item.publication.text.strip():
        return None
    if config.direct_excerpt_max_chars is not None:
        text = comparison_key(_RAW_URL.sub("", update.excerpt))
        return text if 0 < len(text) <= config.direct_excerpt_max_chars else None
    if (
        config.direct_excerpts
        and len(update.excerpt) <= _MAX_DESCRIPTION
        and update.excerpt.endswith((".", "!", "?", "…"))
        and not _RAW_URL.search(update.excerpt)
    ):
        return comparison_key(update.excerpt)
    return None


def build_digest_entries(
    db: Connection,
    config: Config,
    *,
    client: ModelClient | None,
    limit: int = 100,
    routed_only: bool = False,
) -> list[DigestEntry]:
    if limit < 1:
        raise ValueError("The digest entry limit must be positive.")
    updates = selected_story_updates(
        db, limit=limit, topics=tuple(config.destinations) if routed_only else None
    )
    return describe_digest_entries(db, config, list(updates), client=client)


def describe_digest_entries(
    db: Connection,
    config: Config,
    updates: Iterable[tuple[str, StoryUpdate]],
    *,
    client: ModelClient | None,
) -> list[DigestEntry]:
    entries = []
    titles = telegram_channel_titles(db)
    for topic, update in updates:
        representative = get_publication(db, update.publication_id)
        if representative is None:
            continue
        # Older databases have no saved announcement. Use a fixed, model-free
        # display fallback so later configuration changes cannot rewrite it.
        description = update.announcement
        if description is None:
            lead = _PARAGRAPH_BREAK.split(update.excerpt.strip(), maxsplit=1)[0]
            description = _limit_announcement(
                comparison_key(_RAW_URL.sub("", lead)), 256
            )
        entries.append(
            DigestEntry(
                update.story_id,
                update.number,
                topic,
                description,
                representative.publication.language,
                update.contribution,
                update.source_id,
                _links(db, update, representative, titles),
            )
        )
    return entries


def prepare_announcement(
    config: Config,
    client: ModelClient | None,
    update: StoryUpdate,
    item: PendingPublication,
) -> str:
    """Prepare an announcement once, before the story update is stored."""
    if not config.uses_legacy_announcements:
        return _announcement(config, client, update)
    if closing_claim := _late_correction(update, item):
        detail("digest_preparation", late_corrections=1)
        return closing_claim
    if direct := _direct_text(config, update, item):
        detail("digest_preparation", direct_excerpts=1)
        return direct
    return _description(config, client, update)


def _excerpt_sentences(text: str) -> list[str]:
    # A lowercase continuation after a period often completes an abbreviation.
    # Also keep Russian city names with their preceding location marker.
    parts = re.split(r"(?<=[!?…]) |(?<=\.)(?<!\b[Вв] г\.) (?![a-zа-яё])", text)
    if not parts[-1].endswith((".", "!", "?", "…")):
        parts.pop()
    return parts


def _announcement(
    config: Config, client: ModelClient | None, update: StoryUpdate
) -> str:
    limit = config.announcement_max_chars
    lead = _PARAGRAPH_BREAK.split(update.excerpt.strip(), maxsplit=1)[0]
    lead = _limit_announcement(comparison_key(_RAW_URL.sub("", lead)), limit)
    if config.announcement_mode in {None, "lead"} or client is None:
        return lead
    text = comparison_key(_RAW_URL.sub("", update.excerpt))
    permission = source_processing(config, update.source_id)
    if not text or not client.allows(permission):
        return lead
    try:
        if config.announcement_mode == "summary":
            with observe_model("model_excerpt"):
                summary = client.summarize_announcement(
                    ModelSource(update.publication_id, text, permission),
                    max_chars=limit,
                )
            if not _RAW_URL.search(summary):
                return _limit_announcement(summary, limit)
        else:
            sentences = _excerpt_sentences(text)
            if any(len(part) <= limit for part in sentences):
                detail("digest_preparation", indexed_requests=1)
                with observe_model("model_excerpt"):
                    return client.select_excerpt(
                        ModelSource(
                            update.publication_id, " ".join(sentences), permission
                        ),
                        sentences,
                        max_chars=limit,
                    )
            detail("digest_preparation", no_complete_sentence=1)
            return lead
    except ModelError:
        pass
    detail("digest_preparation", excerpt_fallbacks=1)
    return lead


def _limit_announcement(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _description(
    config: Config, client: ModelClient | None, update: StoryUpdate
) -> str:
    text = " ".join(_RAW_URL.sub("", update.excerpt).split())
    if text and client:
        permission = source_processing(config, update.source_id)
        if client.allows(permission):
            try:
                if not config.indexed_excerpts:
                    with observe_model("model_excerpt"):
                        return client.summarize(
                            ModelSource(update.publication_id, text, permission)
                        )
                sentences = _excerpt_sentences(text)
                if any(len(part) <= _MAX_DESCRIPTION for part in sentences):
                    detail("digest_preparation", indexed_requests=1)
                    with observe_model("model_excerpt"):
                        return client.select_excerpt(
                            ModelSource(
                                update.publication_id, " ".join(sentences), permission
                            ),
                            sentences,
                        )
                detail("digest_preparation", no_complete_sentence=1)
            except ModelError:
                detail("digest_preparation", excerpt_fallbacks=1)
    if len(text) <= _MAX_DESCRIPTION:
        return text
    prefix = text[: _MAX_DESCRIPTION - 1]
    return (prefix.rsplit(" ", 1)[0] if " " in prefix else prefix) + "…"


def _links(
    db: Connection,
    update: StoryUpdate,
    representative: PendingPublication,
    titles: dict[str, str],
) -> tuple[SourceLink, ...]:
    sources = [(representative, update.contribution)]
    sources.extend(
        story_publications(db, update.story_id, through_update=update.number)
    )
    original = _telegram_original(db, sources, titles) if update.number == 1 else None
    sources.extend(
        (item, "forward") for item in uncaptioned_forwards(db, representative)
    )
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
        links.append(
            SourceLink(
                item.id,
                publication.source_id,
                url,
                contribution,
                titles.get(publication.source_id),
                publication.published_at,
            )
        )
    return tuple(links)


def _telegram_original(
    db: Connection,
    sources: list[tuple[PendingPublication, str]],
    titles: dict[str, str],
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
                titles.get(publication.source_id),
                publication.published_at,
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
