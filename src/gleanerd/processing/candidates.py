import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from sqlite3 import Connection

from gleanerd.config import ComparisonSettings
from gleanerd.publications import Publication
from gleanerd.storage import (
    PendingPublication,
    Story,
    recent_story_publications,
    telegram_channel_ids,
)

_LINK = re.compile(r"""https?://[^\s<>"']+""", re.IGNORECASE)
_NAME = re.compile(r"\b[A-ZА-ЯЁ][^\W\d_]+\b")
_DATE = re.compile(r"\b(?:\d{4}-\d{2}-\d{2}|\d{2}\.\d{2}\.\d{4})\b")
_IDENTIFIER = re.compile(
    r"\b(?:[a-z][a-z0-9]*-\d+(?:\.\d+)*|v\d+\.\d+(?:\.\d+)*|\d+\.\d+\.\d+)\b",
    re.IGNORECASE | re.ASCII,
)
_WORD = re.compile(r"\b[^\W\d_]{4,}\b")
_STOP_WORDS = frozenset(
    [
        "about",
        "after",
        "another",
        "before",
        "being",
        "from",
        "have",
        "into",
        "more",
        "news",
        "once",
        "only",
        "other",
        "over",
        "reported",
        "says",
        "said",
        "that",
        "their",
        "there",
        "these",
        "they",
        "this",
        "those",
        "were",
        "where",
        "which",
        "with",
        "будет",
        "были",
        "после",
        "перед",
        "просто",
        "сказал",
        "также",
        "тоже",
        "того",
        "этот",
        "эта",
    ]
)


@dataclass(frozen=True)
class MatchEvidence:
    links: tuple[str, ...] = ()
    names: tuple[str, ...] = ()
    dates: tuple[str, ...] = ()
    identifiers: tuple[str, ...] = ()
    words: tuple[str, ...] = ()

    @property
    def has_event_anchor(self) -> bool:
        return bool(self.links or self.identifiers or (self.names and self.dates))

    def qualifies(self, *, incoming_has_identifier: bool) -> bool:
        if self.has_event_anchor:
            return True
        words = (
            set(self.words).difference(self.names)
            if incoming_has_identifier
            else self.words
        )
        return len(words) >= 3

    @property
    def score(self) -> int:
        return (
            12 * len(self.links)
            + 10 * len(self.identifiers)
            + 3 * len(self.dates)
            + 2 * len(self.names)
            + min(len(self.words), 8)
        )


@dataclass(frozen=True)
class StoryCandidate:
    story: Story
    supporting_publication: PendingPublication
    evidence: MatchEvidence


@dataclass(frozen=True)
class _Signals:
    links: set[str]
    names: set[str]
    dates: set[str]
    identifiers: set[str]
    words: set[str]


def _signals(publication: Publication, channel_ids: dict[str, str]) -> _Signals:
    text = publication.text
    links = {link.rstrip(".,;:!?)]}") for link in _LINK.findall(text)}
    if publication.original_url:
        links.add(publication.original_url)
    if publication.forward_reference:
        links.add(publication.forward_reference)
    if channel := channel_ids.get(publication.source_id):
        links.add(f"https://t.me/c/{channel}/{publication.native_id}")
    body = _LINK.sub("", text)
    dates = set()
    for token in _DATE.findall(body):
        if "." in token:
            day, month, year = token.split(".")
            token = f"{year}-{month}-{day}"
        try:
            dates.add(datetime.fromisoformat(token).date().isoformat())
        except ValueError:
            continue
    return _Signals(
        links=links,
        names={name.casefold() for name in _NAME.findall(body)},
        dates=dates,
        identifiers={
            identifier.casefold()
            for identifier in _IDENTIFIER.findall(_DATE.sub("", body))
        },
        words={word.casefold() for word in _WORD.findall(body)} - _STOP_WORDS,
    )


def find_candidates(
    db: Connection,
    publication: Publication,
    *,
    now: datetime,
    settings: ComparisonSettings,
) -> list[StoryCandidate]:
    """Return one ranked result per recent story without changing publication state."""
    channel_ids = telegram_channel_ids(db)
    incoming = _signals(publication, channel_ids)
    since = now - timedelta(hours=settings.lookback_hours)
    best: dict[str, StoryCandidate] = {}
    for story, item in recent_story_publications(db, since=since):
        recent = _signals(item.publication, channel_ids)
        evidence = MatchEvidence(
            links=tuple(sorted(incoming.links & recent.links)),
            names=tuple(sorted(incoming.names & recent.names)),
            dates=tuple(sorted(incoming.dates & recent.dates)),
            identifiers=tuple(sorted(incoming.identifiers & recent.identifiers)),
            words=tuple(sorted(incoming.words & recent.words)),
        )
        if not evidence.qualifies(incoming_has_identifier=bool(incoming.identifiers)):
            continue
        if story.id not in best or evidence.score > best[story.id].evidence.score:
            best[story.id] = StoryCandidate(story, item, evidence)
    return sorted(
        best.values(),
        key=lambda candidate: (-candidate.evidence.score, candidate.story.id),
    )[: settings.candidate_limit]
