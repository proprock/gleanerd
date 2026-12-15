import json
import re
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from hashlib import sha256
from sqlite3 import Connection

from gleanerd.config import (
    Config,
    ConfigError,
    source_folder,
    source_processing,
    topic_is_uncertain,
)
from gleanerd.metrics import count, observing_cycle, queue
from gleanerd.model import (
    FolderSelectionSource,
    ModelClient,
    ModelError,
    ModelSelection,
    ModelSource,
    observe_model,
)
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
    save_story_selection,
    stories_for_selection,
)

_WORD = re.compile(r"[^\W_]+", re.UNICODE)


@dataclass(frozen=True)
class TopicRule:
    key: str
    priority: int
    terms: tuple[str, ...]


@dataclass(frozen=True)
class InterestProfile:
    include: tuple[str, ...]
    exclude: tuple[str, ...]
    exceptions: tuple[str, ...]
    topics: tuple[TopicRule, ...]


def load_profile(config: Config, folder: str | None = None) -> InterestProfile:
    """The reader's interests with the topics of one input folder."""
    topics = []
    for key, raw in config.topics.items():
        if not isinstance(raw, dict):
            raise ConfigError(f"Topic '{key}' requires a configuration table.")
        if (
            not raw.get("enabled", True)
            or config.topic_folders.get(key) != folder
            or topic_is_uncertain(config, key)
        ):
            continue
        priority = raw.get("priority", 0)
        if type(priority) is not int:
            raise ConfigError(f"Topic '{key}' requires an integer priority.")
        default_terms = [key.replace("_", " ").replace("-", " ")]
        topics.append(
            TopicRule(
                key, priority, _rules(raw.get("terms", default_terms), f"{key}.terms")
            )
        )
    return InterestProfile(
        _rules(config.interests.get("include", []), "interests.include"),
        _rules(config.interests.get("exclude", []), "interests.exclude"),
        _rules(config.interests.get("exceptions", []), "interests.exceptions"),
        tuple(sorted(topics, key=lambda rule: (-rule.priority, rule.key))),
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


def _local_selection(
    story_id: str,
    text: str,
    profile: InterestProfile,
    *,
    highlighted: bool = False,
) -> tuple[StorySelection, bool]:
    body = f" {normalize_phrase(text)} "
    exception = match_profile_rule(body, profile.exceptions)
    exclusion = match_profile_rule(body, profile.exclude)
    inclusion = match_profile_rule(body, profile.include)
    if exclusion and not exception and not highlighted:
        return StorySelection(
            story_id, None, (), 0.0, f"Excluded by '{exclusion}'."
        ), False

    topics = tuple(
        rule.key for rule in profile.topics if match_profile_rule(body, rule.terms)
    )
    if not topics:
        return StorySelection(
            story_id, None, (), 0.0, "No enabled topic matched."
        ), True
    if profile.include and not inclusion and not exception and not highlighted:
        return StorySelection(
            story_id, None, (), 0.0, "No inclusion rule matched."
        ), True
    if exception:
        reason = f"Included by exception '{exception}'."
    elif inclusion:
        reason = f"Included by '{inclusion}'."
    else:
        reason = f"Matched topic '{topics[0]}'."
    return StorySelection(story_id, topics[0], topics[1:], 1.0, reason), False


def _selection_key(
    config: Config, profile_data: object, client: ModelClient | None
) -> str:
    privacy = {key: source_processing(config, key) for key in config.sources}
    semantic_model = client.settings.name if client and client.settings.local else None
    state = {
        "profile": profile_data,
        "selection_revision": 4,
        "inference": semantic_model,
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


def _folder_source(
    db: Connection,
    config: Config,
    client: ModelClient,
    update: StoryUpdate,
    source: ModelSource,
) -> FolderSelectionSource | None:
    """Return a source whose undecided topic goes to the uncertain topic."""
    if update.source_id not in config.keep_uncertain_sources:
        return None
    item = get_publication(db, update.publication_id)
    if not item:
        return None
    if rule := active_criteria_keys(config, client).get(update.source_id):
        evaluation = read_criterion_evaluation(db, item, rule)
        if not evaluation or evaluation.decision == "ignore":
            return None
    return FolderSelectionSource(
        source.id, source.text, source.permission, item.publication.has_media
    )


def _folder_selection(
    client: ModelClient,
    folder: FolderSelectionSource,
    profile: object,
    topic: str | None,
    uncertain: str,
) -> ModelSelection:
    """Route a folder post by the curated-folder check.

    ``topic`` is the single model topic, or None when the topic selection
    already found no topic among several; ``uncertain`` takes the rest.
    """
    verdict, reason = client.check_folder(folder, profile)
    if verdict is False:
        return ModelSelection(None, (), 0.0, reason)
    if verdict and topic:
        return ModelSelection(topic, (), 1.0, reason)
    return ModelSelection(uncertain, (), 1.0, "Kept uncertain folder item. " + reason)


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
    saved = 0
    batch = stories_for_selection(db, profile_key, limit=limit)
    now = now or datetime.now(UTC)
    for story_id, number, excerpt, _ in batch:
        first = first_story_update(db, story_id)
        folder = source_folder(config, first.source_id) if first else None
        profile = profiles.get(folder) or load_profile(config, folder)
        profile_data = asdict(profile)
        uncertain = _uncertain_topic(config, folder)
        highlighted = (
            config.criteria_mode == "apply"
            and bool(config.source_criteria)
            and client is not None
            and client.settings.local
            and story_has_highlight(db, config, client, story_id)
        )
        selection, needs_model = _local_selection(
            story_id, excerpt, profile, highlighted=highlighted
        )
        if (
            client
            and client.settings.local
            and profile.topics
            and not selection.primary_topic
            and (needs_model or profile.exceptions)
            and (update := latest_story_update(db, story_id))
            and client.allows(permission := source_processing(config, update.source_id))
        ):
            try:
                with observe_model("model_selection"):
                    source = ModelSource(update.publication_id, excerpt, permission)
                    local_route = None
                    if not needs_model:
                        local_route, _ = _local_selection(
                            story_id, excerpt, profile, highlighted=True
                        )
                    if local_route and local_route.primary_topic:
                        result = client.select_exception(
                            source,
                            profile.exceptions,
                            (local_route.primary_topic, *local_route.secondary_tags),
                        )
                    else:
                        curated = (
                            _folder_source(db, config, client, update, source)
                            if needs_model and not profile.include and uncertain
                            else None
                        )
                        model_profile = (
                            asdict(InterestProfile((), (), (), profile.topics))
                            if highlighted
                            else profile_data
                        )
                        keys = tuple(rule.key for rule in profile.topics)
                        if curated and uncertain and len(keys) == 1:
                            result = _folder_selection(
                                client, curated, model_profile, keys[0], uncertain
                            )
                        else:
                            result = client.select(
                                source, model_profile, keys, binary=len(keys) == 1
                            )
                            if curated and uncertain and not result.primary_topic:
                                result = _folder_selection(
                                    client, curated, model_profile, None, uncertain
                                )
            except ModelError:
                if needs_model:
                    defer_story_selection(db, story_id, number)
                    count("profile_selection", deferred=1)
                    continue
            else:
                if needs_model or result.primary_topic:
                    selection = StorySelection(
                        story_id,
                        result.primary_topic,
                        result.secondary_tags,
                        result.relevance,
                        result.reason,
                    )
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
