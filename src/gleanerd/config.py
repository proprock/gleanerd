import re
import tomllib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

type Destination = int | str
type ProcessingPermission = Literal["local", "external", "disabled"]
type AnnouncementMode = Literal["lead", "summary", "excerpt"]
STORY_EXCERPT_LIMIT = 1200
DEFAULT_ANNOUNCEMENT_MAX_CHARS = 256

type CriterionAction = Literal["highlight", "ignore"]
type CriterionBinding = CriterionAction | Literal["disable"]

# A lower rank is more restrictive.
PERMISSION_RANK = {"disabled": 0, "local": 1, "external": 2}

_CONFIG_KEY = re.compile(r"[A-Za-z0-9_-]+")
_CHANNEL_ID_OFFSET = 1_000_000_000_000
_MAX_CHANNEL_ID = 997_852_516_352
_PRIVATE_POST = re.compile(
    r"https://t\.me/c/([1-9][0-9]{0,11})(?:/[1-9][0-9]*){1,2}/?(?:\?[^\s#]*)?"
)
_USERNAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,31}")
_PUBLIC_CHANNEL = re.compile(rf"https://t\.me/({_USERNAME.pattern})/?")


class ConfigError(ValueError):
    """A configuration error safe to display to the operator."""


@dataclass(frozen=True)
class ComparisonSettings:
    lookback_hours: int = 168
    candidate_limit: int = 5
    adaptive_candidates: bool = False

    def __post_init__(self) -> None:
        if type(self.lookback_hours) is not int or not 0 <= self.lookback_hours <= 8760:
            raise ConfigError(
                "processing.lookback_hours must be an integer from 0 to 8760."
            )
        if type(self.candidate_limit) is not int or not 1 <= self.candidate_limit <= 20:
            raise ConfigError(
                "processing.candidate_limit must be an integer from 1 to 20."
            )


@dataclass(frozen=True)
class TopicChoice:
    """How embedding scores choose a topic before the model is asked."""

    # Added to a topic's similarity when one of its keywords occurs.
    keyword_weight: float = 0.03
    # The lead over the next topic that decides without the model.
    margin: float = 0.03

    def __post_init__(self) -> None:
        for name, value in (
            ("keyword_weight", self.keyword_weight),
            ("topic_margin", self.margin),
        ):
            if type(value) not in (int, float) or not 0 <= value <= 1:
                raise ConfigError(f"processing.{name} must be a number from 0 to 1.")


def _topic_choice(processing: dict[str, object]) -> TopicChoice:
    values = []
    for name, default in (
        ("keyword_weight", TopicChoice.keyword_weight),
        ("topic_margin", TopicChoice.margin),
    ):
        value = processing.get(name, default)
        if (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not 0 <= value <= 1
        ):
            raise ConfigError(f"processing.{name} must be a number from 0 to 1.")
        values.append(float(value))
    return TopicChoice(*values)


@dataclass(frozen=True)
class ExportSchedule:
    interval_hours: int = 1

    def edition_key(self, now: datetime) -> str:
        if now.utcoffset() is None:
            raise ValueError("An export clock must provide a time zone.")
        period = int(now.timestamp() // (self.interval_hours * 3600))
        return f"interval/{self.interval_hours}/{period}"


def _export_schedule(export: dict[str, object]) -> ExportSchedule | None:
    if "schedule" not in export:
        return None
    raw = _table(export, "schedule")
    if raw.keys() - {"interval_hours"}:
        raise ConfigError("export.schedule accepts only interval_hours.")
    interval = raw.get("interval_hours", 1)
    if type(interval) is not int or not 1 <= interval <= 8760:
        raise ConfigError(
            "export.schedule.interval_hours must be an integer from 1 to 8760."
        )
    return ExportSchedule(interval)


@dataclass(frozen=True)
class TelegramHistory:
    """How the listener reads a channel's history.

    ``page_size`` posts are requested at a time. A channel without a saved
    position imports the posts of its last ``initial_hours`` hours, at most
    ``initial`` of them when ``initial`` is positive. With ``initial_hours``
    zero it imports its ``initial`` most recent posts; with both zero it only
    saves the position, so the channel starts with posts published after it.
    With ``unread``, the first import also skips posts the reader has already
    read in Telegram; the other limits still apply. Without ``catch_up`` (the
    ``--skip-catch-up`` option, not a configuration key) a channel with a
    saved position reads no history at start: posts published while the
    listener was stopped are read by the next start with catch-up.
    """

    page_size: int = 50
    initial: int = 0
    initial_hours: int = 24
    unread: bool = False
    catch_up: bool = True


def telegram_history_page_size(value: object, label: str) -> int:
    if type(value) is not int or not 1 <= value <= 100:
        raise ConfigError(f"{label} must be an integer from 1 to 100.")
    return value


def telegram_initial_history(value: object, label: str) -> int:
    if type(value) is not int or value < 0:
        raise ConfigError(f"{label} must be an integer of zero or more.")
    return value


def telegram_initial_history_hours(value: object, label: str) -> int:
    if type(value) is not int or not 0 <= value <= 8760:
        raise ConfigError(f"{label} must be an integer from 0 to 8760.")
    return value


@dataclass(frozen=True)
class TelegramFolder:
    title: str
    processing: ProcessingPermission
    criteria: dict[str, CriterionBinding] = field(default_factory=dict)
    keep_uncertain: bool = False
    # Every post goes to the folder's one topic without topic choice.
    fixed: bool = False
    # For a fixed folder: markers a post must contain, compared without case.
    require: tuple[str, ...] = ()


@dataclass(frozen=True)
class Config:
    sources: dict[str, object] = field(default_factory=dict)
    topics: dict[str, object] = field(default_factory=dict)
    # The input folder of each topic; a topic without one serves sources without one.
    topic_folders: dict[str, str] = field(default_factory=dict)
    # Titles of enabled topics without a configured channel; the listener creates it.
    managed_topics: dict[str, str] = field(default_factory=dict)
    output_folder: str = "GleanerD"
    # Send rejected publications to the destination of TRASH_TOPIC.
    trash: bool = False
    topic_choice: TopicChoice = field(default_factory=TopicChoice)
    model: dict[str, object] = field(default_factory=dict)
    destinations: dict[str, Destination] = field(default_factory=dict)
    export_channels: frozenset[Destination] = frozenset()
    comparison: ComparisonSettings = field(default_factory=ComparisonSettings)
    export_schedule: ExportSchedule | None = None
    telegram_folders: dict[str, TelegramFolder] = field(default_factory=dict)
    telegram_history: TelegramHistory = field(default_factory=TelegramHistory)
    keep_uncertain_sources: frozenset[str] = frozenset()
    criteria: dict[str, str] = field(default_factory=dict)
    criteria_mode: Literal["off", "observe", "apply"] = "off"
    criterion_overrides: dict[str, dict[str, CriterionBinding]] = field(
        default_factory=dict
    )
    source_criteria: dict[str, dict[str, CriterionAction]] = field(default_factory=dict)
    telegram_mode: Literal["scheduled", "stream"] = "scheduled"
    single_media: bool = False
    include_code: bool = False
    telegram_debug: bool = False
    export_summary: bool = True
    delete_on_read: bool = False
    report_problems: bool = False
    # Stories composed and Telegram parts sent per export run.
    export_batch: int = 100
    link_title_length: int = 120
    announcement_mode: AnnouncementMode = "lead"
    announcement_max_chars: int = DEFAULT_ANNOUNCEMENT_MAX_CHARS


_REMOVED_PROCESSING = (
    "bounded_comparison",
    "skip_disjoint_comparisons",
    "direct_excerpts",
    "direct_excerpt_max_chars",
    "indexed_excerpts",
    "erid_criterion",
)
_REMOVED_TELEGRAM = ("group_articles", "transport")


def _reject_removed(table: dict[str, object], name: str, keys: tuple[str, ...]) -> None:
    if removed := [key for key in keys if key in table]:
        raise ConfigError(
            f"Remove unsupported {name} setting(s): {', '.join(removed)}."
        )


def load_config(path: Path) -> Config:
    try:
        with path.open("rb") as file:
            data = tomllib.load(file)
    except OSError as error:
        raise ConfigError(f"Cannot read configuration: {error.strerror}") from None
    except UnicodeError, tomllib.TOMLDecodeError:
        raise ConfigError("Configuration must be a valid UTF-8 TOML file.") from None

    if "topics" in data:
        raise ConfigError(
            "The topics table was removed: define each topic under its input "
            "folder as telegram.folders.<folder>.topics.<key>."
        )
    if "interests" in data:
        raise ConfigError(
            "The interests table was removed: bind an ignore criterion to the "
            "sources instead (see [criteria])."
        )
    export = _table(data, "export")
    telegram = _table(export, "telegram")
    _reject_removed(telegram, "export.telegram", _REMOVED_TELEGRAM)
    delivery_mode = telegram.get("mode", "scheduled")
    if delivery_mode != "scheduled" and delivery_mode != "stream":
        raise ConfigError("export.telegram.mode must be scheduled or stream.")
    single_media = telegram.get("single_media", False)
    if not isinstance(single_media, bool):
        raise ConfigError("export.telegram.single_media must be a boolean.")
    include_code = telegram.get("include_code", False)
    if not isinstance(include_code, bool):
        raise ConfigError("export.telegram.include_code must be a boolean.")
    telegram_debug = telegram.get("debug", False)
    if not isinstance(telegram_debug, bool):
        raise ConfigError("export.telegram.debug must be a boolean.")
    export_summary = telegram.get("summary", True)
    if not isinstance(export_summary, bool):
        raise ConfigError("export.telegram.summary must be a boolean.")
    export_batch = telegram.get("batch_size", 100)
    if (
        not isinstance(export_batch, int)
        or isinstance(export_batch, bool)
        or not (1 <= export_batch <= 1000)
    ):
        raise ConfigError(
            "export.telegram.batch_size must be an integer from 1 to 1000."
        )
    report_problems = telegram.get("report_problems", False)
    if not isinstance(report_problems, bool):
        raise ConfigError("export.telegram.report_problems must be a boolean.")
    delete_on_read = telegram.get("delete_on_read", False)
    if not isinstance(delete_on_read, bool):
        raise ConfigError("export.telegram.delete_on_read must be a boolean.")
    link_title_length = telegram.get("link_title_length", 120)
    if (
        not isinstance(link_title_length, int)
        or isinstance(link_title_length, bool)
        or link_title_length < 20
    ):
        raise ConfigError(
            "export.telegram.link_title_length must be an integer of at least 20."
        )
    schedule = _export_schedule(export)
    if delivery_mode == "stream" and schedule is not None:
        raise ConfigError("Remove export.schedule to enable stream delivery.")
    if "channels" in telegram:
        raise ConfigError(
            "export.telegram.channels was removed: set each topic's channel in "
            "telegram.folders.<folder>.topics.<key>.telegram.channel."
        )
    processing = _table(data, "processing")
    _reject_removed(processing, "processing", _REMOVED_PROCESSING)
    criteria_mode = processing.get("criteria_mode", "off")
    match criteria_mode:
        case "observe":
            mode = "observe"
        case "apply":
            mode = "apply"
        case "off":
            mode = "off"
        case _:
            raise ConfigError(
                "Processing criteria_mode must be off, observe, or apply."
            )
    announcement_mode: AnnouncementMode
    match processing.get("announcement_mode", "lead"):
        case "lead":
            announcement_mode = "lead"
        case "summary":
            announcement_mode = "summary"
        case "excerpt":
            announcement_mode = "excerpt"
        case _:
            raise ConfigError(
                "processing.announcement_mode must be lead, summary, or excerpt."
            )
    announcement_max_chars = processing.get(
        "announcement_max_chars", DEFAULT_ANNOUNCEMENT_MAX_CHARS
    )
    if (
        type(announcement_max_chars) is not int
        or not 1 <= announcement_max_chars <= STORY_EXCERPT_LIMIT
    ):
        raise ConfigError(
            f"processing.announcement_max_chars must be an integer from 1 to {STORY_EXCERPT_LIMIT}."
        )
    defaults = ComparisonSettings()
    lookback = processing.get("lookback_hours", defaults.lookback_hours)
    limit = processing.get("candidate_limit", defaults.candidate_limit)
    adaptive = processing.get("adaptive_candidates", defaults.adaptive_candidates)
    if not isinstance(adaptive, bool):
        raise ConfigError("processing.adaptive_candidates must be a boolean.")
    if type(lookback) is not int or type(limit) is not int:
        raise ConfigError("Processing lookback and candidate limit must be integers.")

    criteria = _criteria(data)
    sources = _table(data, "sources")
    folders = _telegram_folders(data, criteria)
    topics, topic_folders, destinations, export_channels, managed = _folder_topics(data)
    list_sources, list_keep, list_bindings = _rss_lists(
        data, criteria, path.parent, set(sources), folders, bool(topics)
    )
    overrides = {
        source: bindings
        for source in sources
        if (
            bindings := _criterion_bindings(
                _table(sources, source),
                criteria,
                f"Source '{source}'",
                allow_disable=True,
            )
        )
    }

    overrides |= list_bindings
    for source in sources:
        settings = _table(sources, source)
        if settings.get("enabled", True) is not False:
            folder = _source_folder(
                settings, f"Source '{source}'", folders, required=bool(topics)
            )
            _source_route(settings, f"Source '{source}'", folder, topics)
    trash = _export_trash(export, destinations, export_channels, managed)
    return Config(
        sources={**list_sources, **sources},
        keep_uncertain_sources=frozenset(list_keep),
        topics=topics,
        topic_folders=topic_folders,
        managed_topics=managed,
        output_folder=_output_folder(data),
        trash=trash,
        model=_table(data, "model"),
        destinations=destinations,
        export_channels=frozenset(export_channels),
        comparison=ComparisonSettings(lookback, limit, adaptive),
        topic_choice=_topic_choice(processing),
        export_schedule=schedule,
        telegram_mode="stream" if delivery_mode == "stream" else "scheduled",
        single_media=single_media,
        include_code=include_code,
        telegram_debug=telegram_debug,
        export_summary=export_summary,
        delete_on_read=delete_on_read,
        report_problems=report_problems,
        export_batch=export_batch,
        link_title_length=link_title_length,
        telegram_folders=folders,
        telegram_history=_telegram_history(data),
        criteria=criteria,
        criteria_mode=mode,
        announcement_mode=announcement_mode,
        announcement_max_chars=announcement_max_chars,
        criterion_overrides=overrides,
        source_criteria=resolve_source_criteria({}, overrides),
    )


def _criteria(data: dict[str, object]) -> dict[str, str]:
    criteria = {}
    for name, prompt in _table(data, "criteria").items():
        if not _CONFIG_KEY.fullmatch(name):
            raise ConfigError(
                "Criterion names must use letters, digits, underscores or hyphens."
            )
        if not isinstance(prompt, str) or not prompt.strip():
            raise ConfigError(f"Criterion '{name}' requires a nonempty prompt.")
        criteria[name] = prompt
    return criteria


def _criterion_bindings(
    settings: dict[str, object],
    criteria: dict[str, str],
    label: str,
    *,
    allow_disable: bool = False,
) -> dict[str, CriterionBinding]:
    actions: tuple[CriterionBinding, ...] = ("highlight", "ignore")
    if allow_disable:
        actions += ("disable",)
    elif "disable" in settings:
        raise ConfigError(f"{label} can only highlight or ignore criteria.")
    bindings: dict[str, CriterionBinding] = {}
    for action in actions:
        names = settings.get(action, [])
        if not isinstance(names, list) or not all(
            isinstance(name, str) and _CONFIG_KEY.fullmatch(name) for name in names
        ):
            raise ConfigError(
                f"{label} requires an array of criterion names for '{action}'."
            )
        for name in names:
            if name not in criteria:
                raise ConfigError(f"{label} refers to unknown criterion '{name}'.")
            if name in bindings and bindings[name] != action:
                raise ConfigError(
                    f"{label} assigns conflicting actions to criterion '{name}'."
                )
            bindings[name] = action
    return bindings


def resolve_source_criteria(
    inherited: dict[str, dict[str, CriterionBinding]],
    overrides: dict[str, dict[str, CriterionBinding]],
) -> dict[str, dict[str, CriterionAction]]:
    resolved: dict[str, dict[str, CriterionAction]] = {}
    for source in sorted(inherited.keys() | overrides.keys()):
        bindings = inherited.get(source, {}) | overrides.get(source, {})
        active = {
            name: action for name, action in bindings.items() if action != "disable"
        }
        if active:
            resolved[source] = active
    return resolved


def _telegram_history(data: dict[str, object]) -> TelegramHistory:
    telegram = _table(data, "telegram")
    return TelegramHistory(
        page_size=telegram_history_page_size(
            telegram.get("history_page_size", TelegramHistory.page_size),
            "telegram.history_page_size",
        ),
        initial=telegram_initial_history(
            telegram.get("initial_history", TelegramHistory.initial),
            "telegram.initial_history",
        ),
        initial_hours=telegram_initial_history_hours(
            telegram.get("initial_history_hours", TelegramHistory.initial_hours),
            "telegram.initial_history_hours",
        ),
        unread=_initial_history_unread(telegram.get("initial_history_unread", False)),
    )


def _initial_history_unread(value: object) -> bool:
    if type(value) is not bool:
        raise ConfigError("telegram.initial_history_unread must be true or false.")
    return value


def _rss_lists(
    data: dict[str, object],
    criteria: dict[str, str],
    base: Path,
    reserved: set[str],
    folders: Mapping[str, TelegramFolder],
    folder_required: bool,
) -> tuple[dict[str, object], set[str], dict[str, dict[str, CriterionBinding]]]:
    """Expand named RSS list files into ordinary RSS sources."""
    lists = _table(_table(data, "rss"), "lists")
    permissions: dict[str, ProcessingPermission] = {}
    url_folders: dict[str, str | None] = {}
    keep_urls: set[str] = set()
    url_bindings: dict[str, dict[str, CriterionBinding]] = {}
    for key in lists:
        if not _CONFIG_KEY.fullmatch(key):
            raise ConfigError(
                "RSS list keys must use letters, digits, underscores or hyphens."
            )
        settings = _table(lists, key)
        label = f"RSS list '{key}'"
        enabled = settings.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ConfigError(f"{label} requires a boolean enabled setting.")
        name = settings.get("file")
        if not isinstance(name, str) or not name.strip():
            raise ConfigError(f"{label} requires a nonempty file path.")
        permission = _processing_permission(settings.get("processing", "local"), label)
        list_bindings = _criterion_bindings(settings, criteria, label)
        keep = settings.get("keep_uncertain", False)
        if type(keep) is not bool:
            raise ConfigError(f"{label} requires a boolean keep_uncertain setting.")
        if not enabled:
            continue
        folder = _source_folder(settings, label, folders, required=folder_required)
        for url in _feed_urls(base / name, label, name):
            url_folders.setdefault(url, folder)
            previous = permissions.get(url)
            if (
                previous is None
                or PERMISSION_RANK[permission] < PERMISSION_RANK[previous]
            ):
                permissions[url] = permission
            if keep:
                keep_urls.add(url)
            if list_bindings:
                merged = url_bindings.setdefault(url, {})
                for criterion, action in list_bindings.items():
                    if criterion not in merged or action == "highlight":
                        merged[criterion] = action

    sources: dict[str, object] = {}
    keep_uncertain: set[str] = set()
    bindings: dict[str, dict[str, CriterionBinding]] = {}
    taken = set(reserved)
    for url, permission in permissions.items():
        base_id = rss_source_id(url)
        source_id, number = base_id, 1
        while source_id in taken:
            number += 1
            source_id = f"{base_id}-{number}"
        taken.add(source_id)
        source: dict[str, object] = {
            "kind": "rss",
            "url": url,
            "processing": permission,
        }
        if folder := url_folders[url]:
            source["folder"] = folder
        sources[source_id] = source
        if url in keep_urls:
            keep_uncertain.add(source_id)
        if url in url_bindings:
            bindings[source_id] = url_bindings[url]
    return sources, keep_uncertain, bindings


_UNINFORMATIVE = {"data", "index", "rss", "atom"}


def rss_source_id(url: str) -> str:
    """Name a feed from its address: ``https://xkcd.com/rss.xml`` is ``rss-xkcd-com``.

    The scheme, a port, the generic words data, index, rss and atom, and the
    file extension carry no information and are dropped.
    """
    parts = urlsplit(url)
    segments = [segment for segment in parts.path.split("/") if segment]
    if segments:
        segments[-1] = segments[-1].rsplit(".", 1)[0]
    words = [parts.hostname or "", *segments, parts.query]
    kept = [
        token
        for word in words
        for token in re.split(r"[^a-z0-9]+", word.lower())
        if token and token not in _UNINFORMATIVE
    ]
    return "-".join(["rss", *kept])


def _feed_urls(path: Path, label: str, name: str) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError, UnicodeError:
        raise ConfigError(
            f"{label} cannot read its file '{name}'. Check the path and encoding."
        ) from None
    urls = []
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if not _is_http_url(line) or any(ch.isspace() for ch in line):
            raise ConfigError(
                f"{label} file '{name}' line {number} must be an HTTP or HTTPS "
                "feed URL, a blank line or a # comment."
            )
        urls.append(line)
    return urls


def _source_folder(
    settings: dict[str, object],
    label: str,
    folders: Mapping[str, TelegramFolder],
    *,
    required: bool,
) -> str | None:
    """The input folder whose topics a source uses; required once topics exist."""
    folder = settings.get("folder")
    if folder is None and not required:
        return None
    if not isinstance(folder, str) or folder not in folders:
        raise ConfigError(
            f"{label} requires folder: the key of an enabled telegram.folders "
            "table whose topics it uses."
        )
    return folder


def _source_route(
    settings: dict[str, object],
    label: str,
    folder: str | None,
    topics: Mapping[str, object],
) -> None:
    """Check a source's own route: a fixed topic of its folder and markers."""
    require = settings.get("require", [])
    if not isinstance(require, list) or not all(
        isinstance(marker, str) and marker.strip() for marker in require
    ):
        raise ConfigError(f"{label} requires require as nonempty strings.")
    if settings.get("rejected", "trash") not in ("trash", "delete"):
        raise ConfigError(f'{label} requires rejected as "trash" or "delete".')
    topic = settings.get("topic")
    if topic is None:
        return
    key = f"{folder}.{topic}"
    if (
        not isinstance(topic, str)
        or key not in topics
        or not isinstance(values := topics[key], dict)
        or values.get("uncertain") is True
        or values.get("fixed") is True
    ):
        raise ConfigError(
            f"{label}: topic must name an enabled topic of its folder '{folder}'."
        )


TRASH_TOPIC = "trash"
"""The destination key of rejected publications; topic keys always contain a dot."""


def _export_trash(
    export: dict[str, object],
    destinations: dict[str, Destination],
    export_channels: set[Destination],
    managed: dict[str, str],
) -> bool:
    trash = _table(export, "trash")
    enabled = trash.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigError("export.trash.enabled must be a boolean.")
    title = trash.get("title", "SPAM")
    if not isinstance(title, str) or not title.strip():
        raise ConfigError("export.trash.title must be a nonempty channel title.")
    channel = trash.get("channel")
    if channel is not None:
        destination = _normalize_destination("export.trash", channel)
        export_channels.add(destination)
        if enabled:
            destinations[TRASH_TOPIC] = destination
    elif enabled:
        if title in managed.values():
            raise ConfigError(
                f"export.trash.title '{title}' is also a topic title; choose another."
            )
        managed[TRASH_TOPIC] = title
    return enabled


def _output_folder(data: dict[str, object]) -> str:
    name = _table(data, "telegram").get("output_folder", "GleanerD")
    if not isinstance(name, str) or not name.strip():
        raise ConfigError("telegram.output_folder must be a nonempty folder title.")
    return name


def _folder_topics(
    data: dict[str, object],
) -> tuple[
    dict[str, object],
    dict[str, str],
    dict[str, Destination],
    set[Destination],
    dict[str, str],
]:
    """Collect the topics of enabled input folders with their channels.

    An enabled topic without a channel is managed: the listener creates a
    channel named by its title.
    """
    topics: dict[str, object] = {}
    topic_folders: dict[str, str] = {}
    destinations: dict[str, Destination] = {}
    export_channels: set[Destination] = set()
    managed: dict[str, str] = {}
    without_output: list[str] = []

    def has_output(folder: str, folder_topics: dict) -> bool:
        return any(
            topic_folders.get(f"{folder}.{name}") == folder
            and not _table(folder_topics, name).get("uncertain", False)
            for name in folder_topics
        )

    folders = _table(_table(data, "telegram"), "folders")
    for folder in folders:
        settings = _table(folders, folder)
        if settings.get("enabled", True) is False:
            continue
        uncertain = None
        folder_titles: set[str] = set()
        folder_topics = _table(settings, "topics")
        if settings.get("fixed", False) is True:
            if folder_topics:
                raise ConfigError(
                    f"Telegram folder '{folder}' is fixed: remove its topics. "
                    "Its posts go to one channel named by channel_title or title."
                )
            title = settings.get("channel_title", settings.get("title"))
            if not isinstance(title, str) or not title.strip():
                raise ConfigError(
                    f"Telegram folder '{folder}' requires a nonempty channel_title."
                )
            key = f"{folder}.all"
            topics[key] = {"title": title, "fixed": True}
            topic_folders[key] = folder
            managed[key] = title
            continue
        for topic in folder_topics:
            label = f"telegram.folders.{folder}.topics.{topic}"
            if not _CONFIG_KEY.fullmatch(topic):
                raise ConfigError(
                    "Topic keys must use letters, digits, underscores or hyphens."
                )
            # A topic is known as <folder>.<topic>, so folders may reuse keys.
            key = f"{folder}.{topic}"
            values = _table(folder_topics, topic)
            enabled = values.get("enabled", True)
            if not isinstance(enabled, bool):
                raise ConfigError(f"{label} requires a boolean enabled setting.")
            title = values.get("title")
            if title is not None and (not isinstance(title, str) or not title.strip()):
                raise ConfigError(f"{label} requires a nonempty title.")
            if removed := [name for name in ("terms", "priority") if name in values]:
                raise ConfigError(
                    f"{label}: {', '.join(removed)} was removed. Describe the topic "
                    "with description and optional keywords."
                )
            description = values.get("description", title)
            if description is not None and (
                not isinstance(description, str) or not description.strip()
            ):
                raise ConfigError(f"{label} requires a nonempty description.")
            keywords = values.get("keywords", [])
            if not isinstance(keywords, list) or not all(
                isinstance(word, str) and word.strip() for word in keywords
            ):
                raise ConfigError(f"{label} requires keywords as nonempty strings.")
            marks_uncertain = values.get("uncertain", False)
            if type(marks_uncertain) is not bool:
                raise ConfigError(f"{label} requires a boolean uncertain setting.")
            if marks_uncertain:
                if rules := [
                    key for key in ("description", "keywords") if key in values
                ]:
                    raise ConfigError(
                        f"Remove {', '.join(rules)} from {label}: it only receives "
                        "folder posts whose topic the model cannot decide."
                    )
                if enabled and uncertain:
                    raise ConfigError(
                        f"Telegram folder '{folder}' marks both '{uncertain}' and "
                        f"'{topic}' as uncertain; keep one."
                    )
                if enabled:
                    uncertain = topic
            channel = _table(values, "telegram").get("channel")
            if channel is not None:
                destination = _normalize_destination(key, channel)
                export_channels.add(destination)
                if enabled:
                    destinations[key] = destination
            elif enabled:
                if not isinstance(title, str):
                    raise ConfigError(
                        f"{label} needs telegram.channel, or a title naming the "
                        "channel the listener creates."
                    )
                if title in folder_titles:
                    raise ConfigError(
                        f"{label}: folder '{folder}' already has a topic titled "
                        f"'{title}'; give them different titles."
                    )
                folder_titles.add(title)
                managed[key] = title
            if enabled:
                topics[key] = values
                topic_folders[key] = folder
        if not has_output(folder, folder_topics):
            without_output.append(folder)
    if topics and without_output:
        raise ConfigError(
            f"Telegram folder '{without_output[0]}' has no output topic, so its "
            "posts would be rejected. Add an enabled topic with a description, "
            "or set fixed = true to send the folder to one channel."
        )
    return topics, topic_folders, destinations, export_channels, managed


def topic_is_uncertain(config: Config, topic: str) -> bool:
    values = config.topics.get(topic)
    return isinstance(values, dict) and values.get("uncertain") is True


def source_folder(config: Config, source_id: str) -> str | None:
    settings = config.sources.get(source_id)
    folder = settings.get("folder") if isinstance(settings, dict) else None
    return folder if isinstance(folder, str) else None


def _telegram_folders(
    data: dict[str, object], criteria: dict[str, str]
) -> dict[str, TelegramFolder]:
    folders = _table(_table(data, "telegram"), "folders")
    enabled_folders = {}
    for key in folders:
        if not _CONFIG_KEY.fullmatch(key):
            raise ConfigError(
                "Telegram folder keys must use letters, digits, underscores or hyphens."
            )
        settings = _table(folders, key)
        label = f"Telegram folder '{key}'"
        enabled = settings.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ConfigError(f"{label} requires a boolean enabled setting.")
        title = settings.get("title")
        if not isinstance(title, str) or not title.strip():
            raise ConfigError(f"{label} requires a nonempty title.")
        permission = _processing_permission(settings.get("processing", "local"), label)
        bindings = _criterion_bindings(settings, criteria, label)
        keep = settings.get("keep_uncertain", False)
        if type(keep) is not bool:
            raise ConfigError(f"{label} requires a boolean keep_uncertain setting.")
        fixed = settings.get("fixed", False)
        if type(fixed) is not bool:
            raise ConfigError(f"{label} requires a boolean fixed setting.")
        require = settings.get("require", [])
        if not isinstance(require, list) or not all(
            isinstance(marker, str) and marker.strip() for marker in require
        ):
            raise ConfigError(f"{label} requires require as nonempty strings.")
        if require and not fixed:
            raise ConfigError(f"{label}: require applies only to a fixed folder.")
        if enabled:
            enabled_folders[key] = TelegramFolder(
                title, permission, bindings, keep, fixed, tuple(require)
            )
    return enabled_folders


def source_processing(config: Config, source_id: str) -> ProcessingPermission:
    if source_id not in config.sources:
        return "disabled"
    policy = _table(config.sources, source_id).get("processing", "local")
    return _processing_permission(policy, f"Source '{source_id}'")


def _processing_permission(policy: object, label: str) -> ProcessingPermission:
    match policy:
        case "local":
            return "local"
        case "external":
            return "external"
        case "disabled":
            return "disabled"
        case _:
            raise ConfigError(
                f"{label} requires processing = local, external, or disabled."
            )


def rss_sources(config: Config) -> dict[str, str]:
    feeds = {}
    for source_id, settings in _enabled_sources(config, "rss"):
        url = settings.get("url")
        if not isinstance(url, str) or not _is_http_url(url):
            raise ConfigError(
                f"Source '{source_id}' requires an HTTP or HTTPS feed URL."
            )
        feeds[source_id] = url
    return feeds


def telegram_sources(config: Config) -> dict[str, Destination]:
    channels = {}
    for source_id, settings in _enabled_sources(config, "telegram"):
        reference = settings.get("channel")
        if isinstance(reference, str) and _USERNAME.fullmatch(
            reference.removeprefix("@")
        ):
            reference = f"https://t.me/{reference.removeprefix('@')}"
        try:
            channels[source_id] = _channel_destination(reference)
        except ValueError:
            raise ConfigError(
                f"Source '{source_id}' requires a Telegram channel username, "
                "numeric channel ID, or channel post link."
            ) from None
    return channels


def _enabled_sources(
    config: Config, kind: str
) -> Iterator[tuple[str, dict[str, object]]]:
    for source_id in config.sources:
        if not _CONFIG_KEY.fullmatch(source_id):
            raise ConfigError(
                "Source keys must use letters, digits, underscores or hyphens."
            )
        settings = _table(config.sources, source_id)
        if settings.get("kind") != kind:
            continue
        enabled = settings.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ConfigError(
                f"Source '{source_id}' requires a boolean enabled setting."
            )
        if enabled:
            yield source_id, settings


def _is_http_url(value: str) -> bool:
    try:
        url = urlsplit(value)
        return url.scheme in {"http", "https"} and bool(url.hostname)
    except ValueError:
        return False


def _table(data: dict[str, object], key: str) -> dict[str, object]:
    value = data.get(key, {})
    if not isinstance(value, dict):
        raise ConfigError(f"Configuration entry '{key}' must be a table.")
    return value


def _normalize_destination(topic: str, value: object) -> Destination:
    try:
        return _channel_destination(value)
    except ValueError:
        raise ConfigError(
            f"Topic '{topic}' has an invalid Telegram destination. "
            "Use a numeric channel ID, a private post link, or a public channel link."
        ) from None


def _channel_destination(value: object) -> Destination:
    if type(value) is int and 1 <= -value - _CHANNEL_ID_OFFSET <= _MAX_CHANNEL_ID:
        return value
    if isinstance(value, str):
        if private_post := _PRIVATE_POST.fullmatch(value):
            channel_id = int(private_post[1])
            if channel_id <= _MAX_CHANNEL_ID:
                return -(_CHANNEL_ID_OFFSET + channel_id)
        if public_channel := _PUBLIC_CHANNEL.fullmatch(value):
            return f"@{public_channel[1].lower()}"
    raise ValueError("Invalid Telegram channel reference.")
