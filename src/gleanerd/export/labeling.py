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
_CRITERION_PREFIX = "ignore:"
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


def criterion_options(
    db: Connection, config: Config, publication_id: int, story_version: tuple[str, int]
) -> tuple[list[str], list[str]]:
    """Applicable ignore criteria and recorded matches for the displayed post."""
    row = db.execute(
        """SELECT p.source_id, d.criterion_decision, d.matched FROM publications p
        LEFT JOIN decision_log d ON d.id = (
            SELECT id FROM decision_log
            WHERE publication_id = p.id AND story_id = ? AND story_version = ?
              AND profile_key IS NOT NULL AND reason = ?
            ORDER BY id DESC LIMIT 1
        ) WHERE p.id = ?""",
        (*story_version, IGNORE_REASON, publication_id),
    ).fetchone()
    if row is None:
        return [], []
    source_id, decision, matches = row
    folder_name = source_folder(config, source_id)
    folder = config.telegram_folders.get(folder_name) if folder_name else None
    bindings = (
        (folder.criteria if folder else {})
        | config.criterion_overrides.get(source_id, {})
        | config.source_criteria.get(source_id, {})
    )
    matched = sorted(json.loads(matches)) if decision == IGNORE else []
    applicable = {name for name, action in bindings.items() if action == IGNORE}
    return sorted(applicable | set(matched)), matched


def answer_options(
    config: Config, folder: str | None, criteria: Sequence[str] = ()
) -> list[str]:
    """The numbered answers of a folder: its enabled topics, then ignore."""
    topics = sorted(
        key
        for key, raw in config.topics.items()
        if config.topic_folders.get(key) == folder
        and not (isinstance(raw, dict) and raw.get("enabled") is False)
    )
    return [*topics, IGNORE, *(_CRITERION_PREFIX + name for name in criteria)]


class LabelSender(Sender, Protocol):
    def reply(self, destination: int, reply_to: int, html: str, /) -> int: ...


@dataclass(frozen=True)
class QuestionnaireItem:
    kind: Literal["question", "assistant"]
    story_id: str
    number: int
    answer: str
    reason: str
    criteria: tuple[str, ...] | None = None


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
        criteria = entry.get("criteria")
        if criteria is not None and (
            entry["answer"] != IGNORE
            or not isinstance(criteria, list)
            or any(not isinstance(name, str) or not name for name in criteria)
            or len(set(criteria)) != len(criteria)
        ):
            raise ConfigError(
                f"Questionnaire item {index} needs distinct ignore criteria."
            )
        items.append(
            QuestionnaireItem(
                entry["kind"],
                entry["story_id"],
                entry["number"],
                entry["answer"],
                entry["reason"],
                tuple(criteria) if criteria is not None else None,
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
    current_criteria: list[str]
    item_criteria: list[str]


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
    current = IGNORE if path == "ignore" or not topic else topic
    available, matched = criterion_options(
        db, config, update.publication_id, (item.story_id, item.number)
    )
    current_criteria = matched if path == "ignore" else []
    item_criteria = (
        list(item.criteria)
        if item.criteria is not None
        else current_criteria
        if item.answer == IGNORE
        else []
    )
    if (item_criteria and item.answer != IGNORE) or not set(item_criteria) <= set(
        available
    ):
        raise ConfigError(f"Invalid ignore criteria for story {item.story_id}.")
    include_criteria = item.answer == IGNORE or current == IGNORE
    options = answer_options(config, folder, available if include_criteria else [])
    if item.answer not in options:
        raise ConfigError(
            f"'{item.answer}' is not an answer for story {item.story_id}: "
            f"choose one of {', '.join(options)}."
        )
    if (
        item.kind == "question"
        and item.answer == current
        and set(item_criteria) == set(current_criteria)
    ):
        raise ConfigError(
            f"The alternative for story {item.story_id} equals its decision."
        )
    return _Version(
        update,
        folder,
        source,
        url,
        current,
        reason,
        path,
        options,
        current_criteria,
        item_criteria,
    )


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


def _criteria_html(criteria: Sequence[str]) -> str:
    return f" ({escape(', '.join(criteria))})" if criteria else ""


def _reply_instruction(options: Sequence[str]) -> str:
    return (
        "a number (separate multiple criterion numbers with spaces), then optional comment"
        if any(option.startswith(_CRITERION_PREFIX) for option in options)
        else "a number, then optional comment"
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
                f"{escape(version.current_reason)}{_criteria_html(version.current_criteria)}"
            ),
            (
                f"Alternative: <b>{escape(_title(config, item.answer))}</b>"
                f" — {escape(item.reason)}{_criteria_html(version.item_criteria)}"
            ),
            f"👍 now is right · 👎 the alternative · 🤔 skip · or reply with {_reply_instruction(version.options)}:",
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
            f"→ <b>{escape(_title(config, item.answer))}</b> — {escape(item.reason)}{_criteria_html(version.item_criteria)}",
            f"👎 wrong · or reply with {_reply_instruction(version.options)}:",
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
                    alternative, alternative_reason, options, destination,
                    shown_criteria, alternative_criteria
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    json.dumps(
                        version.current_criteria
                        if item.kind == "question"
                        else version.item_criteria
                    ),
                    json.dumps(
                        version.item_criteria if item.kind == "question" else []
                    ),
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
    criteria: tuple[str, ...] = ()


def resolve_answer(
    kind: str,
    shown: str,
    alternative: str | None,
    options: Sequence[str],
    reaction: str | None,
    reply: int | tuple[int, ...] | None,
    *,
    seen: bool = True,
    shown_criteria: Sequence[str] = (),
    alternative_criteria: Sequence[str] = (),
) -> Outcome:
    """Turn the owner's reaction or numbered reply into an outcome and a label.

    A reply names the answer and overrides a reaction. On a question 👍 keeps
    the shown decision, 👎 takes the alternative, 🤔 skips and no answer
    returns it for a later questionnaire. On an assistant decision no answer
    confirms it and 👎 returns it as a question. An item whose message could
    not be read (``seen`` false) is returned, never confirmed.
    """
    if reply is not None:
        answers = [
            options[index - 1]
            for index in ((reply,) if isinstance(reply, int) else reply)
        ]
        if answers[0].startswith(_CRITERION_PREFIX):
            return Outcome(
                "replied",
                IGNORE,
                "owner",
                tuple(answer.removeprefix(_CRITERION_PREFIX) for answer in answers),
            )
        return Outcome("replied", answers[0], "owner")
    if not seen:
        return Outcome("returned", None, None)
    if kind == "question":
        if reaction == "👍":
            return Outcome("shown", shown, "owner", tuple(shown_criteria))
        if reaction == "👎":
            return Outcome(
                "alternative", alternative, "owner", tuple(alternative_criteria)
            )
        if reaction == "🤔":
            return Outcome("skipped", None, None)
        return Outcome("returned", None, None)
    if reaction == "👎":
        return Outcome("returned", None, None)
    return Outcome("shown", shown, "assistant_confirmed", tuple(shown_criteria))


@dataclass(frozen=True)
class NumberedReply:
    numbers: int | tuple[int, ...]
    comment: str | None = None


def parse_reply(text: str, options: Sequence[str]) -> NumberedReply:
    """Read space-separated numbers, followed by a comment starting with a letter."""
    value = text.strip()
    comment_start = next(
        (index for index, char in enumerate(value) if char.isalpha()), len(value)
    )
    parts = value[:comment_start].split()
    comment = value[comment_start:] or None
    if not parts or any(
        not part.isdecimal() or not 1 <= int(part) <= len(options) for part in parts
    ):
        raise ConfigError(
            f"Reply '{value[:20]}' is not a number from 1 to {len(options)}."
        )
    numbers = tuple(int(part) for part in parts)
    if len(numbers) == 1:
        return NumberedReply(numbers[0], comment)
    if len(set(numbers)) != len(numbers) or any(
        not options[number - 1].startswith(_CRITERION_PREFIX) for number in numbers
    ):
        raise ConfigError("Multiple answers must be distinct ignore criterion numbers.")
    return NumberedReply(numbers, comment)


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
    shown_criteria: list[str]
    alternative_criteria: list[str]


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
            json.loads(row["shown_criteria"]),
            json.loads(row["alternative_criteria"]),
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
    replies: dict[int, NumberedReply],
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
            reply = replies.get(item.id)
            result = resolve_answer(
                item.kind,
                item.shown,
                item.alternative,
                item.options,
                reactions.get(item.id),
                reply.numbers if reply is not None else None,
                seen=item.id in reactions,
                shown_criteria=item.shown_criteria,
                alternative_criteria=item.alternative_criteria,
            )
            counts[result.outcome] = counts.get(result.outcome, 0) + 1
            db.execute(
                "UPDATE label_questions SET outcome = ?, owner_comment = ? WHERE id = ?",
                (result.outcome, reply.comment if reply is not None else None, item.id),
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
                    "DELETE FROM criterion_labels WHERE story_id = ? AND number = ?",
                    (item.story_id, item.number),
                )
                assessed = set(result.criteria)
                if result.origin == "owner" and (
                    result.answer != IGNORE or result.criteria
                ):
                    assessed.update(item.shown_criteria)
                    assessed.update(item.alternative_criteria)
                db.executemany(
                    """INSERT INTO criterion_labels
                    (story_id, number, criterion, matched, origin, question_id, labeled_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    [
                        (
                            item.story_id,
                            item.number,
                            name,
                            int(name in result.criteria),
                            result.origin,
                            item.id,
                            stamp,
                        )
                        for name in sorted(assessed)
                    ],
                )
        db.execute(
            "UPDATE label_batches SET submitted_at = ? WHERE batch = ?", (stamp, batch)
        )
    return counts
