"""Publish a labeling questionnaire to the labeling channel (L117).

The assistant prepares a questionnaire file from the candidate report
(scripts/label-candidates.py). A question is the news post with a reply
showing the current decision and an alternative; an assistant item is one
message with the assistant's decision for the owner to confirm or correct.
Both end with the folder's numbered answers: a reply with a number names the
answer and overrides a reaction. Each sent item is journaled in
label_questions; reading the answers is the job of the «Submit» button.
"""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from html import escape
from pathlib import Path
from sqlite3 import Connection
from typing import Literal, Protocol

from gleanerd.config import Config, ConfigError, source_folder
from gleanerd.decisions import IGNORE_REASON
from gleanerd.digest import describe_digest_entries
from gleanerd.export.telegram import Sender, render_topic_parts
from gleanerd.export.test_selection import resolve_story_versions
from gleanerd.storage import StoryUpdate, write_transaction

IGNORE = "ignore"
MAX_QUESTIONS = 10
MAX_ASSISTANT = 20
# Reasons of decisions no model made: routes, keywords, markers, highlights.
_NOT_MODEL = (
    "Fixed route.",
    "Matched a keyword",
    "No keyword matched",
    "No enabled topic",
    "No required marker",
    "Matched a source highlight",
)
_PREVIEW = 160
# The pseudo topic the news post of a question is rendered under.
_LABEL_TOPIC = "label"


def decision_path(reason: str) -> str | None:
    """How a selection was made: ignore, embedding, chat, or None for no model."""
    if reason == IGNORE_REASON:
        return "ignore"
    if reason.startswith("Closest topic"):
        return "embedding"
    if reason.startswith(_NOT_MODEL):
        return None
    return "chat"


def answer_options(config: Config, folder: str | None) -> list[str]:
    """The numbered answers of a folder: its enabled topics, then ignore."""
    topics = sorted(
        key
        for key, raw in config.topics.items()
        if config.topic_folders.get(key) == folder
        and not (isinstance(raw, dict) and raw.get("enabled") is False)
    )
    return [*topics, IGNORE]


class LabelSender(Sender, Protocol):
    def reply(self, destination: int, reply_to: int, html: str, /) -> int: ...


@dataclass(frozen=True)
class QuestionnaireItem:
    kind: Literal["question", "assistant"]
    story_id: str
    number: int
    answer: str
    reason: str


def read_questionnaire(path: Path) -> list[QuestionnaireItem]:
    """Read the assistant's questionnaire file; reject anything malformed.

    A question's answer and reason are the alternative to the current
    decision; an assistant item's are the assistant's own decision.
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        raise ConfigError(f"Cannot read the questionnaire {path.name}: {error}")
    if not isinstance(raw, list) or not raw:
        raise ConfigError("A questionnaire is a nonempty JSON list of items.")
    items = []
    for index, entry in enumerate(raw, 1):
        if (
            not isinstance(entry, dict)
            or entry.get("kind") not in ("question", "assistant")
            or not isinstance(entry.get("story_id"), str)
            or type(entry.get("number")) is not int
            or not isinstance(entry.get("answer"), str)
            or not isinstance(entry.get("reason"), str)
            or not entry["reason"].strip()
        ):
            raise ConfigError(
                f"Questionnaire item {index} needs kind, story_id, number, "
                "answer and a reason."
            )
        items.append(
            QuestionnaireItem(
                entry["kind"],
                entry["story_id"],
                entry["number"],
                entry["answer"],
                entry["reason"],
            )
        )
    versions = [(item.story_id, item.number) for item in items]
    if len(set(versions)) != len(versions):
        raise ConfigError("A story version appears twice in the questionnaire.")
    questions = sum(item.kind == "question" for item in items)
    if questions > MAX_QUESTIONS or len(items) - questions > MAX_ASSISTANT:
        raise ConfigError(
            f"A questionnaire holds at most {MAX_QUESTIONS} questions and "
            f"{MAX_ASSISTANT} assistant decisions."
        )
    return items


@dataclass(frozen=True)
class _Version:
    update: StoryUpdate
    folder: str | None
    source: str
    url: str | None
    current: str
    current_reason: str
    path: str | None
    options: list[str]


def _version(db: Connection, config: Config, item: QuestionnaireItem) -> _Version:
    ((_, update),) = resolve_story_versions(
        db, _LABEL_TOPIC, [(item.story_id, item.number)]
    )
    row = db.execute(
        """
        SELECT s.reason, stories.topic, p.original_url, coalesce(src.title, src.id)
        FROM story_selections s
        JOIN stories ON stories.id = s.story_id
        JOIN publications p ON p.id = ?
        JOIN sources src ON src.id = p.source_id
        WHERE s.story_id = ? AND s.update_number = ?
        """,
        (update.publication_id, item.story_id, item.number),
    ).fetchone()
    if row is None:
        raise ConfigError(
            f"Story {item.story_id} version {item.number} has no current selection."
        )
    reason, topic, url, source = row
    path = decision_path(reason)
    folder = source_folder(config, update.source_id)
    options = answer_options(config, folder)
    if item.answer not in options:
        raise ConfigError(
            f"'{item.answer}' is not an answer for story {item.story_id}: "
            f"choose one of {', '.join(options)}."
        )
    current = IGNORE if path == "ignore" or not topic else topic
    if item.kind == "question" and item.answer == current:
        raise ConfigError(
            f"The alternative for story {item.story_id} equals its decision."
        )
    return _Version(update, folder, source, url, current, reason, path, options)


def _title(config: Config, answer: str) -> str:
    raw = config.topics.get(answer)
    if isinstance(raw, dict) and isinstance(raw.get("title"), str):
        return raw["title"]
    return answer


def _numbered(config: Config, options: Sequence[str]) -> str:
    return " · ".join(
        f"{number} {escape(_title(config, answer))}"
        for number, answer in enumerate(options, 1)
    )


def question_html(
    config: Config, version: _Version, item: QuestionnaireItem, ordinal: str
) -> str:
    return "\n".join(
        [
            f"<b>{ordinal}</b> · {escape(version.source)} · {escape(version.folder or '')}",
            (
                f"Now: <b>{escape(_title(config, version.current))}</b> "
                f"({escape(version.path or 'rule')}) — "
                f"{escape(version.current_reason)}"
            ),
            (
                f"Alternative: <b>{escape(_title(config, item.answer))}</b>"
                f" — {escape(item.reason)}"
            ),
            "👍 now is right · 👎 the alternative · 🤔 skip · or reply with a number:",
            _numbered(config, version.options),
        ]
    )


def assistant_html(
    config: Config, version: _Version, item: QuestionnaireItem, ordinal: str
) -> str:
    text = " ".join(version.update.excerpt.split())
    preview = text if len(text) <= _PREVIEW else text[: _PREVIEW - 1] + "…"
    source = escape(version.source)
    if version.url:
        source = f'<a href="{escape(version.url)}">{source}</a>'
    return "\n".join(
        [
            f"<b>{ordinal}</b> · {source}: {escape(preview)}",
            f"→ <b>{escape(_title(config, item.answer))}</b> — {escape(item.reason)}",
            "👎 wrong · or reply with a number:",
            _numbered(config, version.options),
        ]
    )


def publish_questionnaire(
    db: Connection,
    config: Config,
    sender: LabelSender,
    destination: int,
    items: Sequence[QuestionnaireItem],
    *,
    now: datetime,
) -> str:
    """Send questions first, then assistant decisions; return the batch.

    Every item is checked before the first message is sent. Each sent item is
    journaled at once, so an interrupted run leaves its messages deletable.
    """
    versions = [_version(db, config, item) for item in items]
    batch = now.isoformat(timespec="seconds")
    db.execute(
        "INSERT INTO label_batches (batch, destination) VALUES (?, ?)",
        (batch, destination),
    )
    ordered = sorted(
        zip(items, versions, strict=True), key=lambda pair: pair[0].kind != "question"
    )
    counters = {"question": 0, "assistant": 0}
    for item, version in ordered:
        counters[item.kind] += 1
        letter = "Q" if item.kind == "question" else "A"
        ordinal = f"{letter}{counters[item.kind]}"
        news_ids: list[int] = []
        with write_transaction(db):
            row = db.execute(
                """
                INSERT INTO label_questions (
                    batch, kind, story_id, number, shown_answer, shown_reason,
                    alternative, alternative_reason, options, destination
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    batch,
                    item.kind,
                    item.story_id,
                    item.number,
                    version.current if item.kind == "question" else item.answer,
                    version.current_reason if item.kind == "question" else item.reason,
                    item.answer if item.kind == "question" else None,
                    item.reason if item.kind == "question" else None,
                    json.dumps(version.options),
                    destination,
                ),
            ).lastrowid
        if item.kind == "question":
            entries = describe_digest_entries(
                db, config, [(_LABEL_TOPIC, version.update)], client=None
            )
            for part in render_topic_parts(entries, {_LABEL_TOPIC: destination}):
                news_ids.append(sender.send(destination, part.html))
                db.execute(
                    "UPDATE label_questions SET news_message_ids = ? WHERE id = ?",
                    (json.dumps(news_ids), row),
                )
            message = sender.reply(
                destination, news_ids[0], question_html(config, version, item, ordinal)
            )
        else:
            message = sender.send(
                destination, assistant_html(config, version, item, ordinal)
            )
        db.execute(
            "UPDATE label_questions SET message_id = ? WHERE id = ?", (message, row)
        )
    return batch


class SummarySender(Protocol):
    def send(
        self,
        destination: int,
        html: str,
        /,
        *,
        reply_markup: dict[str, object] | None = None,
    ) -> int: ...


def send_summary(
    db: Connection,
    bot: SummarySender,
    destination: int,
    batch: str,
    *,
    keyboard: dict[str, object],
) -> int:
    """Send the closing summary with «Submit» and journal it."""
    questions, decisions = db.execute(
        """SELECT sum(kind = 'question'), sum(kind = 'assistant')
        FROM label_questions WHERE batch = ?""",
        (batch,),
    ).fetchone()
    html = (
        f"<b>Questionnaire</b>: {questions or 0} questions, "
        f"{decisions or 0} assistant decisions. Answer, then press «Submit»."
    )
    message = bot.send(destination, html, reply_markup=keyboard)
    db.execute(
        "UPDATE label_batches SET summary_message_id = ? WHERE batch = ?",
        (message, batch),
    )
    return message


@dataclass(frozen=True)
class Outcome:
    outcome: str
    answer: str | None
    origin: Literal["owner", "assistant_confirmed"] | None


def resolve_answer(
    kind: str,
    shown: str,
    alternative: str | None,
    options: Sequence[str],
    reaction: str | None,
    reply: int | None,
    *,
    seen: bool = True,
) -> Outcome:
    """Turn the owner's reaction or numbered reply into an outcome and a label.

    A reply names the answer and overrides a reaction. On a question 👍 keeps
    the shown decision, 👎 takes the alternative, 🤔 skips and no answer
    returns it for a later questionnaire. On an assistant decision no answer
    confirms it and 👎 returns it as a question. An item whose message could
    not be read (``seen`` false) is returned, never confirmed.
    """
    if reply is not None:
        return Outcome("replied", options[reply - 1], "owner")
    if not seen:
        return Outcome("returned", None, None)
    if kind == "question":
        if reaction == "👍":
            return Outcome("shown", shown, "owner")
        if reaction == "👎":
            return Outcome("alternative", alternative, "owner")
        if reaction == "🤔":
            return Outcome("skipped", None, None)
        return Outcome("returned", None, None)
    if reaction == "👎":
        return Outcome("returned", None, None)
    return Outcome("shown", shown, "assistant_confirmed")


def parse_reply(text: str, options: Sequence[str]) -> int:
    """The answer number of a reply; ConfigError names what to fix."""
    value = text.strip()
    if not value.isdecimal() or not 1 <= int(value) <= len(options):
        raise ConfigError(
            f"Reply '{value[:20]}' is not a number from 1 to {len(options)}."
        )
    return int(value)


@dataclass(frozen=True)
class OpenItem:
    id: int
    kind: str
    story_id: str
    number: int
    shown: str
    alternative: str | None
    options: list[str]
    message_id: int | None
    news_ids: list[int]


def batch_items(db: Connection, batch: str) -> list[OpenItem]:
    return [
        OpenItem(
            row["id"],
            row["kind"],
            row["story_id"],
            row["number"],
            row["shown_answer"],
            row["alternative"],
            json.loads(row["options"]),
            row["message_id"],
            json.loads(row["news_message_ids"] or "[]"),
        )
        for row in db.execute(
            "SELECT * FROM label_questions WHERE batch = ? ORDER BY id", (batch,)
        )
    ]


def summary_batch(db: Connection, destination: int, message_id: int) -> str | None:
    """The questionnaire whose summary this is, until it is deleted."""
    row = db.execute(
        """SELECT batch FROM label_batches WHERE destination = ?
        AND summary_message_id = ? AND deleted_at IS NULL""",
        (destination, message_id),
    ).fetchone()
    return None if row is None else row[0]


def record_answers(
    db: Connection,
    batch: str,
    reactions: dict[int, str | None],
    replies: dict[int, int],
    now: datetime,
) -> dict[str, int]:
    """Store outcomes and labels once; return counts by outcome.

    ``reactions`` and ``replies`` are keyed by questionnaire item id; an item
    missing from ``reactions`` was not read and is returned unless replied.
    """
    counts: dict[str, int] = {}
    stamp = now.isoformat()
    with write_transaction(db):
        for item in batch_items(db, batch):
            result = resolve_answer(
                item.kind,
                item.shown,
                item.alternative,
                item.options,
                reactions.get(item.id),
                replies.get(item.id),
                seen=item.id in reactions,
            )
            counts[result.outcome] = counts.get(result.outcome, 0) + 1
            db.execute(
                "UPDATE label_questions SET outcome = ? WHERE id = ?",
                (result.outcome, item.id),
            )
            if result.answer is not None:
                db.execute(
                    """INSERT OR REPLACE INTO labels
                    (story_id, number, answer, origin, question_id, labeled_at)
                    VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        item.story_id,
                        item.number,
                        result.answer,
                        result.origin,
                        item.id,
                        stamp,
                    ),
                )
        db.execute(
            "UPDATE label_batches SET submitted_at = ? WHERE batch = ?", (stamp, batch)
        )
    return counts
