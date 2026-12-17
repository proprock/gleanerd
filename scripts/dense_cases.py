"""Generate independent bilingual pilot workloads with a labeled prior week."""

_VENDORS = {"tuning": "Rillpine", "held-out": "Frostwick"}
_CHANNELS = {
    "synthetic": 810001,
    "highlight": 810002,
    "ignore": 810003,
    "mixed": 810004,
}


def _survey(vendor: str, district: int, russian: bool) -> str:
    """Put the disputed claim after an unrelated but plausible inspection log."""
    return " ".join(
        (
            f"Участок {district}, пост {post}. Инженеры {vendor} проверили питание, "
            f"измерили задержку в {district + post} мс и сверили записи с архивом."
            if russian
            else f"District {district}, station {post}. The {vendor} team checked backup power, "
            f"measured a delay of {district + post} ms and compared the readings with the archive."
        )
        for post in range(1, 13)
    )


def dense_cases(split: str) -> tuple[list[dict], list[dict]]:
    """Return fourteen history articles and a hundred arrivals in three phases."""
    vendor = _VENDORS[split]
    offset = 0 if split == "tuning" else 100
    home = f"https://{vendor.lower()}.example.org"
    footer = f"{vendor} | {home}/news"
    directory = f"{footer} {home}/catalog"
    history: list[dict] = []
    cases: list[dict] = []

    def article(
        event: str,
        text: str,
        *,
        phase: int = 1,
        role: str = "original",
        source: str = "synthetic",
        ru: bool = False,
    ) -> dict:
        items = history if phase == 0 else cases
        number = 1000 * offset + len(items) + (1001 if phase else 1)
        row = {
            "id": f"{split}-{number}",
            "event": f"{split}-{event}",
            "language": "ru" if ru else "en",
            "role": role,
            "selected": source not in ("ignore", "mixed"),
            "phase": phase,
            "text": text,
            "link": f"https://t.me/c/{_CHANNELS[source]}/{number}",
            "source": source,
        }
        items.append(row)
        return row

    for day in range(7):
        for edition, subject in enumerate(("battery storage", "air quality")):
            # Only these two unrelated announcements share both directory links.
            signature = directory if day == 0 else footer
            article(
                f"archive-{day}-{edition}",
                f"{vendor} opened an engineering lab for {subject} in industrial "
                f"park {day + 1}. The sensor network will record trial data. {signature}",
                phase=0,
            )

    for i in range(20):
        district = offset + i + 1
        event = f"network-{district}"
        code = f"{vendor.upper()}-{district}"
        count = 24 + i
        ru = i % 2 == 1
        name = f"{vendor} {code}"
        headline = (
            f"{name}. В районе {district} заработала сеть датчиков из {count} станций."
            if ru
            else f"{name}. A sensor network of {count} active stations opened in district {district}."
        )
        # The first retelling has a strong ID match but the press release lacks the footer.
        first = article(event, headline if i == 0 else f"{headline} {footer}", ru=ru)
        retelling = (
            f"Район {district} получил сеть датчиков. В проекте {name} работают {count} станций."
            if ru
            else f"District {district} now has {count} active stations in the {name} sensor network."
        )
        if i == 1:
            upstream = article(
                event, first["text"], role="repeat", ru=ru, source="highlight"
            )
            first["forward_reference"] = upstream["link"]
        elif i % 5 == 4:
            translation = (
                f"The {name} sensor network now operates {count} stations in district {district}."
                if ru
                else f"{name}. В районе {district} запущена сеть датчиков из {count} станций."
            )
            article(event, translation, role="repeat", ru=not ru)
        else:
            article(
                event,
                f"{retelling} {directory if i == 0 else footer}",
                role="repeat",
                ru=ru,
            )

        article(
            f"lab-{district}",
            f"{vendor} opened an engineering lab to test school bus batteries in district {district}. {footer}",
        )

    for i in range(20):
        district = offset + i + 1
        model = f"{vendor} Vale {district}"
        source = ("highlight", "ignore", "mixed", "synthetic")[i % 4]
        text = {
            "highlight": f"Software update for {model}. The language model weights are now available for public download.",
            "ignore": f"Рекламное объявление. Купите обновление программы {model} по промокоду SALE{district}!",
            "mixed": f"Sponsored announcement. The {model} software update releases downloadable language model weights. Buy support with coupon SAVE{district}.",
            "synthetic": f"Обновление программы {model} добавляет редактор карт для школ.",
        }[source]
        article(f"software-{district}", text, phase=2, source=source, ru=i % 2 == 1)

    for i in range(20):
        district = offset + i + 1
        event = f"network-{district}"
        name = f"{vendor} {vendor.upper()}-{district}"
        count = 24 + i
        ru = i % 2 == 1
        if i % 4 < 2:
            claim = (
                f"Сеть датчиков {name}. Отчёт о проверке района {district}."
                if ru
                else f"{name} sensor network. Inspection report for district {district}."
            )
            conflict = (
                f"Аудитор оспорил сообщение компании. При запуске работали {count - 2} станций, а не {count}."
                if ru
                else f"The auditor disputes the announcement. Only {count - 2} stations operated at launch, not {count}."
            )
            article(
                event,
                f"{claim} {_survey(vendor, district, ru)} {conflict}",
                phase=3,
                role="correction",
                ru=ru,
            )["required_excerpt"] = conflict
        elif ru:
            article(
                event,
                f"Сеть датчиков {name} в районе {district} расширена. Сегодня подключены ещё две станции.",
                phase=3,
                role="update",
                ru=True,
            )
        else:
            article(
                event,
                f"The sensor network in district {district} launched with {count} active stations under {name}.",
                phase=3,
                role="repeat",
            )
    return history, cases
