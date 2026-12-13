import re
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, time
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

type Destination = int | str
type TelegramTransport = Literal["bot", "mtproto"]
type ProcessingPermission = Literal["local", "external", "disabled"]
type AnnouncementMode = Literal["lead", "summary", "excerpt"]
STORY_EXCERPT_LIMIT = 1200
DEFAULT_ANNOUNCEMENT_MAX_CHARS = 256

type CriterionAction = Literal["highlight", "ignore"]
type CriterionBinding = CriterionAction | Literal["disable"]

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
    bounded_comparison: bool = False
    skip_disjoint_comparisons: bool = False

    def __post_init__(self) -> None:
        if type(self.lookback_hours) is not int or not 1 <= self.lookback_hours <= 8760:
            raise ConfigError(
                "processing.lookback_hours must be an integer from 1 to 8760."
            )
        if type(self.candidate_limit) is not int or not 1 <= self.candidate_limit <= 20:
            raise ConfigError(
                "processing.candidate_limit must be an integer from 1 to 20."
            )


@dataclass(frozen=True)
class ExportSchedule:
    time: time
    zone: ZoneInfo

    def edition_key(self, now: datetime) -> str | None:
        if now.utcoffset() is None:
            raise ValueError("An export clock must provide a time zone.")
        local = now.astimezone(self.zone)
        if local.time() < self.time:
            return None
        return f"daily/{local.date().isoformat()}"


def _export_schedule(export: dict[str, object]) -> ExportSchedule | None:
    raw = _table(export, "schedule")
    if not raw:
        return None
    wall_time, zone = raw.get("time"), raw.get("timezone")
    if not isinstance(wall_time, str) or not re.fullmatch(
        r"[0-9]{2}:[0-9]{2}", wall_time
    ):
        raise ConfigError("export.schedule.time must be a quoted HH:MM value.")
    if not isinstance(zone, str):
        raise ConfigError("export.schedule.timezone must be an IANA zone name.")
    try:
        return ExportSchedule(time.fromisoformat(wall_time), ZoneInfo(zone))
    except ValueError, ZoneInfoNotFoundError:
        raise ConfigError(
            "export.schedule requires a valid time and IANA zone name."
        ) from None


@dataclass(frozen=True)
class TelegramFolder:
    title: str
    processing: ProcessingPermission
    criteria: dict[str, CriterionBinding] = field(default_factory=dict)
    keep_uncertain: bool = False


@dataclass(frozen=True)
class Config:
    sources: dict[str, object] = field(default_factory=dict)
    topics: dict[str, object] = field(default_factory=dict)
    interests: dict[str, object] = field(default_factory=dict)
    model: dict[str, object] = field(default_factory=dict)
    destinations: dict[str, Destination] = field(default_factory=dict)
    export_channels: frozenset[Destination] = frozenset()
    comparison: ComparisonSettings = field(default_factory=ComparisonSettings)
    export_schedule: ExportSchedule | None = None
    telegram_folders: dict[str, TelegramFolder] = field(default_factory=dict)
    keep_uncertain_sources: frozenset[str] = frozenset()
    criteria: dict[str, str] = field(default_factory=dict)
    criteria_mode: Literal["off", "observe", "apply"] = "off"
    erid_criterion: str | None = None
    criterion_overrides: dict[str, dict[str, CriterionBinding]] = field(
        default_factory=dict
    )
    source_criteria: dict[str, dict[str, CriterionAction]] = field(default_factory=dict)
    direct_excerpts: bool = False
    direct_excerpt_max_chars: int | None = None
    indexed_excerpts: bool = False
    group_articles: bool = False
    telegram_mode: Literal["daily", "stream"] = "daily"
    telegram_transport: TelegramTransport = "bot"
    single_media: bool = False
    include_code: bool = False
    telegram_debug: bool = False
    announcement_mode: AnnouncementMode | None = None
    announcement_max_chars: int = DEFAULT_ANNOUNCEMENT_MAX_CHARS

    @property
    def uses_legacy_announcements(self) -> bool:
        return self.announcement_mode is None and (
            self.direct_excerpts
            or self.direct_excerpt_max_chars is not None
            or self.indexed_excerpts
        )


def load_config(path: Path) -> Config:
    try:
        with path.open("rb") as file:
            data = tomllib.load(file)
    except OSError as error:
        raise ConfigError(f"Cannot read configuration: {error.strerror}") from None
    except UnicodeError, tomllib.TOMLDecodeError:
        raise ConfigError("Configuration must be a valid UTF-8 TOML file.") from None

    topics = _table(data, "topics")
    export = _table(data, "export")
    telegram = _table(export, "telegram")
    group_articles = telegram.get("group_articles", False)
    if not isinstance(group_articles, bool):
        raise ConfigError("export.telegram.group_articles must be a boolean.")
    delivery_mode = telegram.get("mode", "daily")
    if delivery_mode != "daily" and delivery_mode != "stream":
        raise ConfigError("export.telegram.mode must be daily or stream.")
    transport = telegram.get("transport", "bot")
    if transport != "bot" and transport != "mtproto":
        raise ConfigError("export.telegram.transport must be bot or mtproto.")
    single_media = telegram.get("single_media", False)
    if not isinstance(single_media, bool):
        raise ConfigError("export.telegram.single_media must be a boolean.")
    include_code = telegram.get("include_code", False)
    if not isinstance(include_code, bool):
        raise ConfigError("export.telegram.include_code must be a boolean.")
    if include_code and transport != "mtproto":
        raise ConfigError("export.telegram.include_code requires MTProto transport.")
    telegram_debug = telegram.get("debug", False)
    if not isinstance(telegram_debug, bool):
        raise ConfigError("export.telegram.debug must be a boolean.")
    schedule = _export_schedule(export)
    if delivery_mode == "stream" and schedule is not None:
        raise ConfigError("Remove export.schedule to enable stream delivery.")
    channels = _table(telegram, "channels")
    destinations = {}
    export_channels = set()

    for topic in topics:
        if not _CONFIG_KEY.fullmatch(topic):
            raise ConfigError(
                "Topic keys must use letters, digits, underscores or hyphens."
            )
        settings = _table(topics, topic)
        enabled = settings.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ConfigError(f"Topic '{topic}' requires a boolean enabled setting.")
        if enabled and topic not in channels:
            raise ConfigError(f"Topic '{topic}' is missing a Telegram destination.")
        if topic in channels:
            destination = _normalize_destination(topic, channels[topic])
            export_channels.add(destination)
            if enabled:
                destinations[topic] = destination

    if channels.keys() - topics.keys():
        raise ConfigError("Telegram destinations must refer to configured topic keys.")

    processing = _table(data, "processing")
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
    direct = processing.get("direct_excerpts", False)
    if not isinstance(direct, bool):
        raise ConfigError("processing.direct_excerpts must be a boolean.")
    direct_limit = processing.get("direct_excerpt_max_chars")
    if direct_limit is not None and (
        type(direct_limit) is not int or not 0 <= direct_limit <= STORY_EXCERPT_LIMIT
    ):
        raise ConfigError(
            f"processing.direct_excerpt_max_chars must be an integer from 0 to {STORY_EXCERPT_LIMIT}."
        )
    indexed = processing.get("indexed_excerpts", False)
    if not isinstance(indexed, bool):
        raise ConfigError("processing.indexed_excerpts must be a boolean.")
    announcement_mode: AnnouncementMode | None = None
    if "announcement_mode" in processing or "announcement_max_chars" in processing:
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
    bounded = processing.get("bounded_comparison", defaults.bounded_comparison)
    skip_disjoint = processing.get("skip_disjoint_comparisons", False)
    if not isinstance(skip_disjoint, bool):
        raise ConfigError("processing.skip_disjoint_comparisons must be a boolean.")
    if not isinstance(bounded, bool):
        raise ConfigError("processing.bounded_comparison must be a boolean.")
    if not isinstance(adaptive, bool):
        raise ConfigError("processing.adaptive_candidates must be a boolean.")
    if type(lookback) is not int or type(limit) is not int:
        raise ConfigError("Processing lookback and candidate limit must be integers.")

    criteria = _criteria(data)
    erid = processing.get("erid_criterion")
    if erid is not None and (not isinstance(erid, str) or erid not in criteria):
        raise ConfigError("processing.erid_criterion must name a configured criterion.")
    sources = _table(data, "sources")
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

    return Config(
        sources=sources,
        topics=topics,
        interests=_table(data, "interests"),
        model=_table(data, "model"),
        destinations=destinations,
        export_channels=frozenset(export_channels),
        comparison=ComparisonSettings(
            lookback, limit, adaptive, bounded, skip_disjoint
        ),
        export_schedule=schedule,
        group_articles=group_articles,
        telegram_mode="stream" if delivery_mode == "stream" else "daily",
        telegram_transport="mtproto" if transport == "mtproto" else "bot",
        single_media=single_media,
        include_code=include_code,
        telegram_debug=telegram_debug,
        telegram_folders=_telegram_folders(data, criteria),
        criteria=criteria,
        criteria_mode=mode,
        erid_criterion=erid,
        direct_excerpts=direct,
        direct_excerpt_max_chars=direct_limit,
        indexed_excerpts=indexed,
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
        if enabled:
            enabled_folders[key] = TelegramFolder(title, permission, bindings, keep)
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
