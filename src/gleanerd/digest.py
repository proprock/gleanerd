import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from sqlite3 import Connection
from urllib.parse import urlsplit

from gleanerd.config import Config, source_processing
from gleanerd.model import ModelClient, ModelError, ModelSource, observe_model
from gleanerd.processing.repeats import comparison_key
from gleanerd.storage import (
    PendingPublication,
    StoryUpdate,
    get_publication,
    selected_story_updates,
    source_tags,
    story_publications,
    telegram_channel_ids,
    telegram_channel_titles,
    uncaptioned_forwards,
)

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
    headline: str | None = None
    # The source's hashtag; a Telegram original outside the sources has none.
    tag: str | None = None

    @property
    def label(self) -> str:
        """Channel and the start of the linked post, so a wrong link is visible."""
        if self.headline:
            return f"{self.channel_label}: {self.headline}"
        return self.channel_label

    @property
    def channel_url(self) -> str | None:
        """The source channel or site; None for a private Telegram channel."""
        parts = urlsplit(self.url)
        if parts.hostname in {"t.me", "telegram.me"}:
            public = _TELEGRAM_PUBLIC_POST.fullmatch(parts.path)
            return f"https://t.me/{public[1]}" if public and public[1] != "c" else None
        return f"{parts.scheme}://{parts.netloc}/"

    @property
    def channel_name(self) -> str:
        """The source's name, without the forward marker."""
        return self.channel_label.removesuffix(" (forward)")

    @property
    def channel_label(self) -> str:
        name = self.title or self.source_id
        if self.title is None and self.url.lower().startswith(
            ("https://t.me/", "http://t.me/")
        ):
            public = _TELEGRAM_PUBLIC_POST.fullmatch(urlsplit(self.url).path)
            if public:
                name = f"@{public[1]}"
            elif self.source_id != "Telegram original":
                name = "Telegram"
        # No copy marker: the model's repeat label is often wrong, while links
        # are ordered by publication time, so the original source comes first.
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
    tags = source_tags(db)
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
                _links(db, config, update, representative, titles, tags),
            )
        )
    return entries


# A lowercase continuation after a period often completes an abbreviation.
# Also keep Russian city names with their preceding location marker.
_SENTENCE_END = re.compile(r"(?<=[!?…]) |(?<=\.)(?<!\b[Вв] г\.) (?![a-zа-яё])")


def _excerpt_sentences(text: str) -> list[str]:
    parts = _SENTENCE_END.split(text)
    if not parts[-1].endswith((".", "!", "?", "…")):
        parts.pop()
    return parts


def prepare_announcement(
    config: Config, client: ModelClient | None, update: StoryUpdate
) -> str:
    """Prepare an announcement once, before the story update is stored."""
    limit = config.announcement_max_chars
    paragraphs = _PARAGRAPH_BREAK.split(update.excerpt.strip())
    lead = paragraphs[0]
    # A title line is already the link's label; the next paragraph says more.
    if len(paragraphs) > 1 and " ".join(lead.split()) == headline(
        update.excerpt, config.link_title_length
    ):
        lead = paragraphs[1]
    lead = _limit_announcement(comparison_key(_RAW_URL.sub("", lead)), limit)
    if config.announcement_mode == "lead" or client is None:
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
                with observe_model("model_excerpt"):
                    return client.select_excerpt(
                        ModelSource(
                            update.publication_id, " ".join(sentences), permission
                        ),
                        sentences,
                        max_chars=limit,
                    )
            return lead
    except ModelError:
        pass
    return lead


def _limit_announcement(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _links(
    db: Connection,
    config: Config,
    update: StoryUpdate,
    representative: PendingPublication,
    titles: dict[str, str],
    tags: dict[str, str],
) -> tuple[SourceLink, ...]:
    sources = [(representative, update.contribution)]
    sources.extend(
        story_publications(db, update.story_id, through_update=update.number)
    )
    original = (
        _telegram_original(db, config, sources, titles, tags)
        if update.number == 1
        else None
    )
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
                headline(publication.text, config.link_title_length),
                tags.get(publication.source_id),
            )
        )
    return tuple(links)


def _telegram_original(
    db: Connection,
    config: Config,
    sources: list[tuple[PendingPublication, str]],
    titles: dict[str, str],
    tags: dict[str, str],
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
                headline(publication.text, config.link_title_length),
                tags.get(publication.source_id),
            )
    # The original predates every forward of it, so it is listed first by time.
    forwarded_at = [
        item.publication.published_at
        for item, _ in sources
        if item.publication.forward_reference == reference
        and item.publication.published_at is not None
    ]
    # A forward knows its origin channel's title, even when that channel is
    # not a source.
    origin_title = next(
        (
            item.publication.forward_title
            for item, _ in sources
            if item.publication.forward_reference == reference
            and item.publication.forward_title
        ),
        None,
    )
    return SourceLink(
        forwarded.id,
        "Telegram original",
        reference,
        "original",
        origin_title,
        published_at=min(forwarded_at, default=None),
        headline=headline(forwarded.publication.text, config.link_title_length),
    )


def headline(text: str, limit: int) -> str | None:
    """Return the first sentence of a post in its original wording, shortened.

    A line break ends the sentence, so a title line stands on its own.
    """
    line = next(
        (" ".join(line.split()) for line in text.splitlines() if line.strip()), ""
    )
    sentence = _SENTENCE_END.split(line, maxsplit=1)[0]
    if len(sentence) <= limit:
        return sentence or None
    cut = sentence[: limit - 1]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,.;:-–—") + "…"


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
