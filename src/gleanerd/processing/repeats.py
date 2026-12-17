import re
from collections.abc import Iterable

from gleanerd.storage import PendingPublication


def comparison_key(text: str) -> str:
    """Collapse whitespace while preserving all non-whitespace characters."""
    return " ".join(text.split())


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
