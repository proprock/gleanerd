from collections.abc import Iterable

from gleanerd.storage import PendingPublication


def comparison_key(text: str) -> str:
    """Collapse whitespace while preserving all non-whitespace characters."""
    return " ".join(text.split())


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
