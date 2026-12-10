from dataclasses import dataclass
from datetime import datetime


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
    source_updated_at: datetime | None = None
