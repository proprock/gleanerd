"""Allocate a serialized comparison budget across the supplied sources."""

import json
import re
from collections.abc import Sequence

BUDGET = 12_000
_MARK = " […] "
_FACT = re.compile(
    r"\d|\b(?:no|not|never|neither|without|den\w+|retract\w*|correct\w*|withdraw\w*|"
    r"cancel\w*|according|said|says|reported|alleg\w*|не|нет|ни|без|никогда|отрица\w*|"
    r"опровер\w*|отзыва\w*|отозв\w*|отмен\w*|исправ\w*|уточн\w*|сообщ\w*|"
    r"заяв\w*|согласно|данным)\b|n['’]t\b",
    re.IGNORECASE,
)


def _size(text: str) -> int:
    return len(json.dumps(text, ensure_ascii=False)) - 2


def _excerpt(text: str, limit: int, *, minimal: bool = False) -> str:
    if _size(text) <= limit and (not minimal or len(text) <= 165):
        return text
    # Retain decisive sentences verbatim and use remaining space for context.
    spans = [
        m.span()
        for m in re.finditer(r"[^\n]+?(?:[.!?…](?=\s)|(?=\n|$))", text)
        if _FACT.search(m.group())
    ]

    def render(width: int) -> str:
        parts = []
        end = 0
        for start, stop in [(0, width), *spans, (len(text) - width, len(text))]:
            if start > end:
                parts.append(_MARK)
            parts.append(text[max(start, end) : stop])
            end = max(end, stop)
        return "".join(parts)

    low, high = min(80, len(text) // 2), min(limit, len(text)) // 2
    if minimal and _size(render(low)) >= _size(text) and _size(text) <= limit:
        return text
    if _size(render(low)) > limit:
        raise ValueError("Protected evidence exceeds the comparison budget.")
    if minimal:
        return render(low)
    while low < high:
        mid = (low + high + 1) // 2
        if _size(render(mid)) <= limit:
            low = mid
        else:
            high = mid - 1
    result = render(low)
    if not spans and _size(result) < limit:
        result = text[: low + 1] + _MARK + text[-low:]
        if _size(result) > limit:
            return render(low)
    return result


def allocate(texts: Sequence[str], available: int, per_source: int) -> list[str]:
    # Reserve protected claims first. Redistribute spare space to longer sources.
    sizes = [_size(text) for text in texts]
    if sum(sizes) <= available and all(size <= per_source for size in sizes):
        return list(texts)
    results = [_excerpt(t, per_source, minimal=True) for t in texts]
    free = available - sum(map(_size, results))
    if free < 0:
        raise ValueError("Protected evidence exceeds the comparison budget.")
    order = sorted(range(len(texts)), key=lambda i: sizes[i] - _size(results[i]))
    for n, i in enumerate(order):
        reserved = _size(results[i])
        allowance = min(per_source, reserved + free // (len(order) - n))
        results[i] = _excerpt(texts[i], allowance)
        free -= _size(results[i]) - reserved
    return results
