import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

type Destination = int | str

_TOPIC_KEY = re.compile(r"[A-Za-z0-9_-]+")
_CHANNEL_ID_OFFSET = 1_000_000_000_000
_MAX_CHANNEL_ID = 997_852_516_352
_PRIVATE_POST = re.compile(
    r"https://t\.me/c/([1-9][0-9]{0,11})(?:/[1-9][0-9]*){1,2}/?(?:\?[^\s#]*)?"
)
_PUBLIC_CHANNEL = re.compile(r"https://t\.me/([A-Za-z][A-Za-z0-9_]{3,31})/?")


class ConfigError(ValueError):
    """A configuration error safe to display to the operator."""


@dataclass(frozen=True)
class Config:
    sources: dict[str, object] = field(default_factory=dict)
    topics: dict[str, object] = field(default_factory=dict)
    interests: dict[str, object] = field(default_factory=dict)
    model: dict[str, object] = field(default_factory=dict)
    destinations: dict[str, Destination] = field(default_factory=dict)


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
    channels = _table(telegram, "channels")
    destinations = {}

    for topic in topics:
        if not _TOPIC_KEY.fullmatch(topic):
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
            if enabled:
                destinations[topic] = destination

    if channels.keys() - topics.keys():
        raise ConfigError("Telegram destinations must refer to configured topic keys.")

    return Config(
        sources=_table(data, "sources"),
        topics=topics,
        interests=_table(data, "interests"),
        model=_table(data, "model"),
        destinations=destinations,
    )


def _table(data: dict[str, object], key: str) -> dict[str, object]:
    value = data.get(key, {})
    if not isinstance(value, dict):
        raise ConfigError(f"Configuration entry '{key}' must be a table.")
    return value


def _normalize_destination(topic: str, value: object) -> Destination:
    if type(value) is int and 1 <= -value - _CHANNEL_ID_OFFSET <= _MAX_CHANNEL_ID:
        return value
    if isinstance(value, str):
        if private_post := _PRIVATE_POST.fullmatch(value):
            channel_id = int(private_post[1])
            if channel_id <= _MAX_CHANNEL_ID:
                return -(_CHANNEL_ID_OFFSET + channel_id)
        if public_channel := _PUBLIC_CHANNEL.fullmatch(value):
            return f"@{public_channel[1].lower()}"
    raise ConfigError(
        f"Topic '{topic}' has an invalid Telegram destination. "
        "Use a numeric channel ID, a private post link, or a public channel link."
    )
