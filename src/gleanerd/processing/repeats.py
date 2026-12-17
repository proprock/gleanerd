import re
from collections.abc import Iterable

from gleanerd.storage import PendingPublication


def comparison_key(text: str) -> str:
    """Collapse whitespace while preserving all non-whitespace characters."""
    return " ".join(text.split())


# Links, mentions and hashtags change between reposts; so do emoji,
# punctuation and letter case. Every word must stay: a changed number or an
# added negation is a correction for the model to judge.
_DECORATION = re.compile(r"https?://\S+|[@#][\w.]+", re.IGNORECASE)
_LITERAL_WORD = re.compile(r"[^\W_]+")
# Owner-accepted reposts within a channel shared at least 11 opening words;
# rejected series episodes shared at most one.
SHARED_OPENING_WORDS = 8
LITERAL_MIN_WORDS = 8


def _literal_words(text: str) -> list[str]:
    return _LITERAL_WORD.findall(_DECORATION.sub(" ", text).casefold())


def shared_opening(text: str, other: str) -> int:
    """Count the leading words two posts share."""
    count = 0
    for word, other_word in zip(_literal_words(text), _literal_words(other)):
        if word != other_word:
            break
        count += 1
    return count


def literal_repeat(text: str, other: str) -> bool:
    """Whether two posts have the same words, whatever their links and emoji."""
    if (key := comparison_key(text)) and key == comparison_key(other):
        return True
    words = _literal_words(text)
    # In a short post a link is the substance ("New video: <link>").
    return len(words) >= LITERAL_MIN_WORDS and words == _literal_words(other)


_LABELED_FACT = re.compile(r"[-•*] ([^\W\d_][\w -]{0,40}): (\S.*)")
_VERSION = re.compile(r"v?\d+(?:\.\d+){1,3}")


def _version_heading(text: str) -> tuple[str, str] | None:
    parts = text.split()
    if len(parts) != 2:
        return None
    for product, version in (parts, reversed(parts)):
        if product.isalpha() and _VERSION.fullmatch(version):
            return product, version
    return None


def labeled_announcement(text: str) -> tuple[str, tuple[tuple[str, str], ...]] | None:
    """Compare complete labeled facts without interpreting their wording."""
    rows = [line for raw in text.splitlines() if (line := comparison_key(raw))]
    if len(rows) >= 2 and (heading := _version_heading(rows[0])):
        return " ".join(heading), (("", " ".join(rows[1:])),)
    if len(rows) < 3 or _LABELED_FACT.fullmatch(rows[0]):
        return None
    facts: dict[str, str] = {}
    for line in rows[1:]:
        match = _LABELED_FACT.fullmatch(line)
        if not match:
            return None
        label, value = match.groups()
        if label in facts:
            return None
        facts[label] = value
    return rows[0], tuple(sorted(facts.items()))


def group_exact_copies(
    publications: Iterable[PendingPublication],
) -> list[list[PendingPublication]]:
    """Group verified copies while retaining every member and source link."""
    groups: list[list[PendingPublication]] = []
    by_text: dict[str, list[PendingPublication]] = {}
    for item in publications:
        key = comparison_key(item.publication.text)
        if key and key in by_text:
            by_text[key].append(item)
            continue

        group = [item]
        groups.append(group)
        if key:
            by_text[key] = group
    return groups
