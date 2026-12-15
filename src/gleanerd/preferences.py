import json
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from hashlib import sha256
from math import sqrt
from sqlite3 import Connection

from gleanerd.config import (
    Config,
    ConfigError,
    TopicChoice,
    source_folder,
    source_processing,
    topic_is_uncertain,
)
from gleanerd.metrics import count, observing_cycle, queue
from gleanerd.model import ModelClient, ModelError, ModelSource, observe_model
from gleanerd.processing.criteria import active_criteria_keys, story_has_highlight
from gleanerd.storage import (
    StorySelection,
    StoryUpdate,
    defer_story_selection,
    first_story_update,
    get_publication,
    latest_story_update,
    queue_snapshot,
    read_criterion_evaluation,
    refresh_reaction_examples,
    save_story_selection,
    stories_for_selection,
    topic_example_vectors,
)

_WORD = re.compile(r"[^\W_]+", re.UNICODE)


@dataclass(frozen=True)
class TopicRule:
    key: str
    # "<title>: <description>", what embeddings and the model compare.
    description: str
    keywords: tuple[str, ...]


@dataclass(frozen=True)
class InterestProfile:
    include: tuple[str, ...]
    exclude: tuple[str, ...]
    exceptions: tuple[str, ...]
    topics: tuple[TopicRule, ...]


def load_profile(config: Config, folder: str | None = None) -> InterestProfile:
    """The reader's interests with the chosen topics of one input folder.

    Uncertain and fixed-folder topics are not chosen, so they are left out.
    """
    topics = []
    for key, raw in config.topics.items():
        if not isinstance(raw, dict):
            raise ConfigError(f"Topic '{key}' requires a configuration table.")
        if (
            not raw.get("enabled", True)
            or config.topic_folders.get(key) != folder
            or topic_is_uncertain(config, key)
            or raw.get("fixed") is True
        ):
            continue
        title = raw.get("title") or key.rsplit(".", 1)[-1]
        description = raw.get("description") or title
        text = title if description == title else f"{title}: {description}"
        keywords = _rules(raw.get("keywords", []), f"{key}.keywords")
        topics.append(TopicRule(key, text, keywords))
    return InterestProfile(
        _rules(config.interests.get("include", []), "interests.include"),
        _rules(config.interests.get("exclude", []), "interests.exclude"),
        _rules(config.interests.get("exceptions", []), "interests.exceptions"),
        tuple(sorted(topics, key=lambda rule: rule.key)),
    )


def _rules(value: object, key: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(
        isinstance(rule, str) and rule.strip() for rule in value
    ):
        raise ConfigError(f"'{key}' requires a list of nonempty text rules.")
    return tuple(value)


def normalize_phrase(text: str) -> str:
    return " ".join(_WORD.findall(text.casefold()))


def match_profile_rule(text: str, rules: tuple[str, ...]) -> str | None:
    for rule in rules:
        phrase = normalize_phrase(rule)
        if phrase and f" {phrase} " in text:
            return rule
    return None


def _interest_gate(
    db: Connection,
    config: Config,
    client: ModelClient | None,
    story_id: str,
    text: str,
    profile: InterestProfile,
    *,
    highlighted: bool,
) -> StorySelection | None:
    """A rejection by the reader's interests, or None when the story may pass.

    A literal exclusion stands unless a configured exception applies, literally
    or, as judged by the local model, in other words.
    """
    if highlighted:
        return None
    body = f" {normalize_phrase(text)} "
    if match_profile_rule(body, profile.exceptions):
        return None
    if exclusion := match_profile_rule(body, profile.exclude):
        rejected = StorySelection(
            story_id, None, (), 0.0, f"Excluded by '{exclusion}'."
        )
        update = latest_story_update(db, story_id)
        if not (profile.exceptions and client and client.settings.local and update):
            return rejected
        permission = source_processing(config, update.source_id)
        if not client.allows(permission):
            return rejected
        try:
            with observe_model("model_selection"):
                exception = client.select_exception(
                    ModelSource(update.publication_id, text, permission),
                    profile.exceptions,
                )
        except ModelError:
            return rejected
        return None if exception else rejected
    if profile.include and not match_profile_rule(body, profile.include):
        return StorySelection(story_id, None, (), 0.0, "No inclusion rule matched.")
    return None


def _keyword_topic(text: str, topics: tuple[TopicRule, ...]) -> TopicRule | None:
    body = f" {normalize_phrase(text)} "
    return next(
        (rule for rule in topics if match_profile_rule(body, rule.keywords)), None
    )


def _cosine(first: list[float], second: list[float]) -> float:
    dot = sum(a * b for a, b in zip(first, second, strict=True))
    norm = sqrt(sum(a * a for a in first)) * sqrt(sum(b * b for b in second))
    return dot / norm if norm else 0.0


# The classification prompt of EmbeddingGemma; the L90 check measured with it.
_EMBEDDING_PREFIX = "task: classification | query: "


# A line a source repeats in this many of its recent posts is its signature.
_SIGNATURE_REPEATS = 3
_SIGNATURE_WINDOW = 200
_LINK = re.compile(r"https?://\S+|t\.me/\S+|www\.\S+|(?<!\w)[@#][\w.]+")


def _signature_key(line: str) -> str:
    return " ".join(_LINK.sub(" ", line).casefold().split())


class _Signatures:
    """Lines each source repeats across its recent posts, such as footers."""

    def __init__(self, db: Connection) -> None:
        self.db = db
        self.lines: dict[str, Counter[str]] = {}

    def strip(self, source_id: str, text: str) -> str:
        common = self.lines.get(source_id)
        if common is None:
            common = Counter()
            for (body,) in self.db.execute(
                """SELECT text FROM publications WHERE source_id = ?
                ORDER BY id DESC LIMIT ?""",
                (source_id, _SIGNATURE_WINDOW),
            ):
                common.update(
                    {key for line in body.splitlines() if (key := _signature_key(line))}
                )
            self.lines[source_id] = common
        kept = [
            line
            for line in text.splitlines()
            if common[_signature_key(line)] < _SIGNATURE_REPEATS
            or not _signature_key(line)
        ]
        stripped = "\n".join(kept).strip()
        return stripped or text


class _TopicRanker:
    """Ranks a story's topics by embedding similarity plus keyword weight.

    A topic with examples (posts the owner marked 👍 in its channel, or
    imported labels) also counts the closest example: half description,
    half example, as the L90 check measured.
    """

    def __init__(
        self,
        client: ModelClient,
        choice: TopicChoice,
        examples: Mapping[str, list[list[float]]] | None = None,
    ) -> None:
        self.client = client
        self.choice = choice
        self.vectors: dict[str, list[float]] = {}
        self.examples = examples or {}

    def rank(
        self, text: str, topics: tuple[TopicRule, ...]
    ) -> list[tuple[float, TopicRule]]:
        missing = [
            rule.description for rule in topics if rule.description not in self.vectors
        ]
        if missing:
            vectors = self.client.embed([_EMBEDDING_PREFIX + text for text in missing])
            for description, vector in zip(missing, vectors, strict=True):
                self.vectors[description] = vector
        (story,) = self.client.embed([_EMBEDDING_PREFIX + text])
        body = f" {normalize_phrase(text)} "
        scored = []
        for rule in topics:
            described = _cosine(story, self.vectors[rule.description])
            boost = (
                self.choice.keyword_weight
                if match_profile_rule(body, rule.keywords)
                else 0.0
            )
            examples = self.examples.get(rule.key)
            closest = (
                max(_cosine(story, example) for example in examples)
                if examples
                else described
            )
            scored.append((0.5 * (described + boost) + 0.5 * closest, rule))
        return sorted(scored, key=lambda item: (-item[0], item[1].key))


def _selection_key(
    config: Config, profile_data: object, client: ModelClient | None
) -> str:
    privacy = {key: source_processing(config, key) for key in config.sources}
    semantic_model = client.settings.name if client and client.settings.local else None
    embedding = client.settings.embedding if client and client.settings.local else None
    state = {
        "profile": profile_data,
        "selection_revision": 6,
        "inference": semantic_model,
        "embedding": embedding,
        "topic_choice": asdict(config.topic_choice),
        "fixed": {
            key: list(folder.require)
            for key, folder in config.telegram_folders.items()
            if folder.fixed
        },
        "source_routes": {
            key: [settings.get("topic"), settings.get("require")]
            for key, settings in config.sources.items()
            if isinstance(settings, dict)
            and ("topic" in settings or "require" in settings)
        },
        "permissions": privacy,
    }
    if client and (criteria_keys := active_criteria_keys(config, client)):
        state["source_criteria"] = criteria_keys
    if config.keep_uncertain_sources and any(
        topic_is_uncertain(config, topic) for topic in config.topics
    ):
        state["keep_uncertain_sources"] = sorted(config.keep_uncertain_sources)
    return sha256(
        json.dumps(state, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()


def _folder_profiles(config: Config) -> dict[str | None, InterestProfile]:
    folders: set[str | None] = {None, *config.topic_folders.values()}
    return {folder: load_profile(config, folder) for folder in folders}


def _profiles_data(profiles: dict[str | None, InterestProfile]) -> object:
    return {str(folder): asdict(profile) for folder, profile in profiles.items()}


def selection_profile_key(config: Config, client: ModelClient | None) -> str:
    return _selection_key(config, _profiles_data(_folder_profiles(config)), client)


def _uncertain_topic(config: Config, folder: str | None) -> str | None:
    return next(
        (
            topic
            for topic in config.topics
            if config.topic_folders.get(topic) == folder
            and topic_is_uncertain(config, topic)
        ),
        None,
    )


def _keeps_uncertain(
    db: Connection, config: Config, client: ModelClient, update: StoryUpdate
) -> bool:
    """Whether a story whose topic is undecided goes to the uncertain topic."""
    if update.source_id not in config.keep_uncertain_sources:
        return False
    item = get_publication(db, update.publication_id)
    if not item:
        return False
    if rule := active_criteria_keys(config, client).get(update.source_id):
        evaluation = read_criterion_evaluation(db, item, rule)
        if not evaluation or evaluation.decision == "ignore":
            return False
    return True


def _fixed_route(
    config: Config, source_id: str, folder: str | None
) -> tuple[str | None, tuple[str, ...]]:
    """A topic set without choice and the markers a post must contain.

    A source's own topic and require override its folder's.
    """
    settings = config.sources.get(source_id)
    own = settings if isinstance(settings, dict) else {}
    folder_settings = config.telegram_folders.get(folder) if folder else None
    topic = None
    if isinstance(own.get("topic"), str):
        topic = f"{folder}.{own['topic']}"
    elif folder_settings and folder_settings.fixed:
        topic = f"{folder}.all"
    require = own.get("require")
    if isinstance(require, list):
        markers = tuple(str(marker) for marker in require)
    else:
        markers = folder_settings.require if folder_settings else ()
    return topic, markers


def _missing_marker(
    db: Connection, story_id: str, publication_id: int, markers: tuple[str, ...]
) -> StorySelection | None:
    if not markers:
        return None
    item = get_publication(db, publication_id)
    text = item.publication.text.casefold() if item else ""
    if any(marker.casefold() in text for marker in markers):
        return None
    listed = ", ".join(f"'{marker}'" for marker in markers)
    return StorySelection(story_id, None, (), 0.0, f"No required marker {listed}.")


def select_stories(
    db: Connection,
    config: Config,
    *,
    client: ModelClient | None,
    limit: int,
    now: datetime | None = None,
) -> int:
    if limit < 1:
        raise ValueError("The story selection limit must be positive.")
    if not config.topics:
        return 0
    profiles = _folder_profiles(config)
    profile_key = _selection_key(config, _profiles_data(profiles), client)
    ranker = None
    if client and client.settings.local and client.settings.embedding:
        refresh_reaction_examples(db, config.destinations)
        try:
            examples = topic_example_vectors(
                db,
                config.topics,
                client.settings.embedding,
                lambda texts: client.embed(
                    [_EMBEDDING_PREFIX + text for text in texts]
                ),
            )
        except ModelError:
            return 0
        ranker = _TopicRanker(client, config.topic_choice, examples)
    saved = 0
    signatures = _Signatures(db)
    batch = stories_for_selection(db, profile_key, limit=limit)
    now = now or datetime.now(UTC)
    for story_id, number, excerpt, _ in batch:
        first = first_story_update(db, story_id)
        folder = source_folder(config, first.source_id) if first else None
        profile = profiles.get(folder) or load_profile(config, folder)
        highlighted = (
            config.criteria_mode == "apply"
            and bool(config.source_criteria)
            and client is not None
            and client.settings.local
            and story_has_highlight(db, config, client, story_id)
        )
        selection = _interest_gate(
            db, config, client, story_id, excerpt, profile, highlighted=highlighted
        )
        fixed, markers = (
            _fixed_route(config, first.source_id, folder) if first else (None, ())
        )
        if selection is None and first:
            selection = _missing_marker(db, story_id, first.publication_id, markers)
        if selection is None and fixed:
            selection = StorySelection(story_id, fixed, (), 1.0, "Fixed route.")
        elif selection is None:
            choice = _choose_topic(
                db,
                config,
                client,
                ranker,
                story_id,
                excerpt,
                profile,
                folder,
                signatures,
            )
            if choice is None:
                defer_story_selection(db, story_id, number)
                count("profile_selection", deferred=1)
                continue
            selection = choice
        if highlighted and selection.primary_topic:
            selection = StorySelection(
                story_id,
                selection.primary_topic,
                selection.secondary_tags,
                2.0,
                "Matched a source highlight criterion.",
            )
        saved += save_story_selection(
            db, selection, number=number, profile_key=profile_key
        )
    if observing_cycle():
        queue("profile_selection", queue_snapshot(db, now, selection=True))
    return saved


def _choose_topic(
    db: Connection,
    config: Config,
    client: ModelClient | None,
    ranker: _TopicRanker | None,
    story_id: str,
    text: str,
    profile: InterestProfile,
    folder: str | None,
    signatures: _Signatures | None = None,
) -> StorySelection | None:
    """Choose among the folder's topics; None defers after a model failure.

    The source's repeated lines, such as subscription footers, are left out of
    the text the topic is chosen by.
    """
    if not profile.topics:
        return StorySelection(story_id, None, (), 0.0, "No enabled topic.")
    update = latest_story_update(db, story_id)
    permission = source_processing(config, update.source_id) if update else "disabled"
    if signatures is not None and update is not None:
        text = signatures.strip(update.source_id, text)
    if not (client and client.settings.local and update and client.allows(permission)):
        if rule := _keyword_topic(text, profile.topics):
            return StorySelection(
                story_id, rule.key, (), 1.0, f"Matched a keyword of '{rule.key}'."
            )
        return StorySelection(
            story_id, None, (), 0.0, "No keyword matched and no local model may decide."
        )
    candidates = profile.topics
    try:
        with observe_model("model_selection"):
            if ranker and len(candidates) > 1:
                ranked = ranker.rank(text, candidates)
                lead = ranked[0][0] - ranked[1][0]
                if lead >= config.topic_choice.margin:
                    key = ranked[0][1].key
                    return StorySelection(
                        story_id, key, (), 1.0, f"Closest topic '{key}' by {lead:.2f}."
                    )
                candidates = tuple(rule for _, rule in ranked[:3])
            source = ModelSource(update.publication_id, text, permission)
            key, reason = client.choose_topic(
                source, {rule.key: rule.description for rule in candidates}
            )
    except ModelError:
        return None
    if key is not None:
        return StorySelection(story_id, key, (), 1.0, reason)
    uncertain = _uncertain_topic(config, folder)
    if uncertain and _keeps_uncertain(db, config, client, update):
        return StorySelection(
            story_id, uncertain, (), 1.0, "Kept uncertain folder item. " + reason
        )
    return StorySelection(story_id, None, (), 0.0, "No topic fits. " + reason)
