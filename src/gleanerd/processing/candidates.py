import re
from collections import Counter
from dataclasses import dataclass, replace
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
    unique_notice: bool = False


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


def _rank_by_evidence(
    matches: list[StoryCandidate],
    publication: Publication,
) -> list[StoryCandidate]:
    """Discount signals shared across competing stories before truncating the list."""
    links = Counter(url for c in matches for url in c.evidence.links)
    words = Counter(word for c in matches for word in c.evidence.words)
    ranked = []
    for candidate in matches:
        e = candidate.evidence
        specific = [
            url
            for url in e.links
            if links[url] < 3
            or url
            in (
                publication.forward_reference,
                publication.original_url,
                candidate.supporting_publication.publication.forward_reference,
                candidate.supporting_publication.publication.original_url,
            )
        ]
        anchor = bool(specific or e.identifiers or (e.names and e.dates))
        if not anchor and not (e.words or e.names or e.dates):
            # Only a frequently reused URL links these stories.
            continue
        score = (
            12 * len(specific)
            + 10 * len(e.identifiers)
            + 3 * len(e.dates)
            + 2 * len(e.names)
            + min(8, sum(1 / words[word] for word in e.words))
        )
        ranked.append((score, anchor, candidate))
    if not any(anchor for _, anchor, _ in ranked):
        ranked = [(c.evidence.score, False, c) for _, _, c in ranked]
    ranked.sort(key=lambda row: (-row[0], row[2].story.id))
    return [
        candidate
        for score, anchor, candidate in ranked
        if anchor or score >= ranked[0][0] - 4
    ]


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
    incoming_notices = {
        identifier for identifier in incoming.identifiers if "-" in identifier
    }
    story_notices: dict[str, set[str]] = {}
    best: dict[str, StoryCandidate] = {}
    best_with_details: dict[str, StoryCandidate] = {}

    def priority(candidate: StoryCandidate) -> tuple[bool, bool, int]:
        evidence = candidate.evidence
        other = candidate.supporting_publication.publication
        direct = any(
            link in evidence.links
            for link in (
                publication.forward_reference,
                publication.original_url,
                other.forward_reference,
                other.original_url,
            )
            if link
        )
        return direct, any("-" in key for key in evidence.identifiers), evidence.score

    for story, item in recent_story_publications(db, since=since):
        recent = _signals(item.publication, channel_ids)
        if incoming_notices:
            story_notices.setdefault(story.id, set()).update(
                identifier for identifier in recent.identifiers if "-" in identifier
            )
        evidence = MatchEvidence(
            links=tuple(sorted(incoming.links & recent.links)),
            names=tuple(sorted(incoming.names & recent.names)),
            dates=tuple(sorted(incoming.dates & recent.dates)),
            identifiers=tuple(sorted(incoming.identifiers & recent.identifiers)),
            words=tuple(sorted(incoming.words & recent.words)),
        )
        if not evidence.qualifies(incoming_has_identifier=bool(incoming.identifiers)):
            continue
        candidate = StoryCandidate(story, item, evidence)
        if story.id not in best or (
            evidence.score > best[story.id].evidence.score
            if settings.adaptive_candidates
            else priority(candidate) > priority(best[story.id])
        ):
            best[story.id] = candidate
        if incoming_notices and (
            evidence.links
            or (
                any(
                    len(name) >= 4 and name not in _STOP_WORDS
                    for name in evidence.names
                )
                and len(set(evidence.words) - set(evidence.names)) >= 5
            )
        ):
            previous = best_with_details.get(story.id)
            if previous is None or evidence.score > previous.evidence.score:
                best_with_details[story.id] = candidate
    for story_id, notices in story_notices.items():
        if story_id in best and notices and notices.isdisjoint(incoming_notices):
            # A retelling can omit the notice number even when the story has one.
            if story_id in best_with_details:
                best[story_id] = best_with_details[story_id]
            else:
                del best[story_id]
    # Resolve ambiguity across the full window before limiting the shortlist.
    if len(incoming_notices) == 1:
        owners = [
            key for key, notices in story_notices.items() if notices & incoming_notices
        ]
        if (
            len(owners) == 1
            and (owner := best.get(owners[0]))
            and incoming_notices.intersection(owner.evidence.identifiers)
        ):
            best[owners[0]] = replace(owner, unique_notice=True)
    if settings.adaptive_candidates:
        return _rank_by_evidence(list(best.values()), publication)[
            : settings.candidate_limit
        ]
    # Preserve stable story ID order for ties. Never infer a repeat from rank.
    ordered = sorted(best.values(), key=lambda candidate: candidate.story.id)
    return sorted(ordered, key=priority, reverse=True)[: settings.candidate_limit]
