from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class AlbumMember:
    group_id: int
    peer_id: int
    blocked_reason: str | None = None


@dataclass(frozen=True)
class Publication:
    source_id: str
    native_id: str
    text: str
    retrieved_at: datetime
    original_url: str | None = None
    published_at: datetime | None = None
    language: str | None = None
    forward_reference: str | None = None
    # Title of the forwarded post's channel, when Telegram sends it.
    forward_title: str | None = None
    source_updated_at: datetime | None = None
    album: AlbumMember | None = None
    has_media: bool | None = None
    # Targets of hidden text links, which the stored text does not show.
    links: tuple[str, ...] = ()
