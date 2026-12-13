import re
from collections.abc import Iterable

from gleanerd.storage import PendingPublication


def comparison_key(text: str) -> str:
    """Collapse whitespace while preserving all non-whitespace characters."""
    return " ".join(text.split())


_DENIAL = re.compile(
    r"\b(?:deny|denies|denied|refut(?:e|es|ed)|retract(?:s|ed)?|debunk(?:s|ed)?|"
    r"опроверг\w*|опроверга\w*|опровержени\w*|отрица\w*|не подтвердил\w*)\b",
    re.IGNORECASE,
)


_NUMBERED_PLACE = re.compile(
    r"\b(district|район(?:е|а|у)?|industrial park|промпарк(?:е|а)?)\s*[№#]?\s*(\d+)\b",
    re.IGNORECASE,
)
_NUMBERED_PRODUCT = re.compile(
    r"\b([A-ZА-ЯЁ][^\W_]+\s+[A-ZА-ЯЁ][^\W_]+)\s+v?(\d+(?:\.\d+)*)\b"
)
_ADDITIONAL = re.compile(
    r"\b(?:another|additional|ещ[её]|дополнительно)\s+"
    r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|один|одна|два|две|три|четыре|пять|шесть|семь|восемь|девять|десять)\b",
    re.IGNORECASE,
)


def _products(text: str) -> dict[str, set[str]]:
    versions: dict[str, set[str]] = {}
    for product, number in _NUMBERED_PRODUCT.findall(text):
        versions.setdefault(product.casefold(), set()).add(number)
    return versions


_OPENING = re.compile(
    r"\b(?:open(?:s|ed|ing)?|inaugurat\w*|откр(?:ыл|ыт)\w*)\b", re.IGNORECASE
)
_NAMED_PLACE = re.compile(r"\b(?:[Ii]n|[Вв])\s+([A-ZА-ЯЁ][a-zа-яё-]{2,})\b")
_ALL_EPISODES = re.compile(
    r"\b(?:all\s+(?:the\s+)?(?:episodes|installments)|"
    r"вс(?:е|ё|ех|еми)\s+(?:(?:коротк\w*|нов\w*)\s+)?"
    r"(?:серии|серий|эпизоды|эпизодов|выпуски|выпусков))\b",
    re.IGNORECASE,
)
_ONE_EPISODE = re.compile(
    r"\b(?:(?:first|second|third|fourth|fifth|final|last)\s+"
    r"(?:episode|installment)|(?:episode|installment)\s+(?:\d+|one|two|three)|"
    r"(?:перв\w*|втор\w*|трет\w*|четв[её]рт\w*|пят\w*|"
    r"финальн\w*|заключительн\w*|последн\w*)\s+"
    r"(?:сери(?:я|и|ю|ей|ю)|эпизод\w*|выпуск\w*))\b",
    re.IGNORECASE,
)


def _places(text: str) -> set[tuple[str, str]]:
    return {
        (
            "district"
            if label.casefold().startswith(("district", "район"))
            else "park",
            number,
        )
        for label, number in _NUMBERED_PLACE.findall(text)
    }


_REVISION_CUE = re.compile(
    r"\b(?:correct\w*|clarif\w*|instead|actually|wrong|mistak\w*|disput\w*|"
    r"not|previously|earlier|moved|renamed|cancel\w*|postpon\w*|"
    r"исправ\w*|уточн\w*|поправ\w*|ошиб\w*|вместо|не|ранее|оспор\w*|"
    r"перен[её]\w*|отмен\w*|переимен\w*)\b",
    re.IGNORECASE,
)


def same_numbered_place(incoming: str, retained: str) -> bool:
    places = _places(incoming)
    return (
        len(places) == 1
        and places == _places(retained)
        and not _REVISION_CUE.search(incoming)
        and not _DENIAL.search(incoming)
    )


def distinct_numbered_subjects(incoming: str, retained: str) -> str | None:
    """Only unambiguous single-place or single-product announcements can bypass inference."""
    for text in (incoming, retained):
        if (
            len(text) > 600
            or _DENIAL.search(text)
            or _REVISION_CUE.search(text)
            or _ADDITIONAL.search(text)
        ):
            return None
    left, right = _places(incoming), _places(retained)
    new, old = _products(incoming), _products(retained)
    if left or right:
        if len(left) == len(right) == 1 and not (new or old):
            ((kind, number),) = left
            ((other_kind, other_number),) = right
            if kind == other_kind and number != other_number:
                return "location_conflict"
    elif len(new) == 1 and new.keys() == old.keys():
        key = next(iter(new))
        if len(new[key]) == len(old[key]) == 1 and new[key] != old[key]:
            return "product_conflict"
    return None


def repeat_conflict(incoming: str, retained: str) -> str | None:
    """Keep a disputed claim reviewable even if comparison labels it a repeat."""
    if bool(_DENIAL.search(incoming)) != bool(_DENIAL.search(retained)):
        return "denial_conflict"
    left = (bool(_ALL_EPISODES.search(incoming)), bool(_ONE_EPISODE.search(incoming)))
    right = (bool(_ALL_EPISODES.search(retained)), bool(_ONE_EPISODE.search(retained)))
    if {left, right} == {(True, False), (False, True)}:
        return "series_conflict"
    new_products, old_products = _products(incoming), _products(retained)
    if any(
        new_products[key].isdisjoint(old_products[key])
        for key in new_products.keys() & old_products.keys()
    ):
        return "product_conflict"
    if _ADDITIONAL.search(incoming) and not _ADDITIONAL.search(retained):
        return "additional_quantity"
    new_places, old_places = _places(incoming), _places(retained)
    if new_places and old_places and new_places != old_places:
        return "location_conflict"
    if _OPENING.search(incoming) and _OPENING.search(retained):
        new_names = set(_NAMED_PLACE.findall(incoming))
        old_names = set(_NAMED_PLACE.findall(retained))
        if new_names and old_names and new_names.isdisjoint(old_names):
            return "location_conflict"
    return None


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
