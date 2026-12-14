"""Provider-neutral values shared by the core and plugins."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal
import re

Json = dict[str, Any]
CaptureKind = Literal["main", "public", "dm"]


@dataclass(frozen=True)
class SessionRecord:
    kind: CaptureKind
    messages: list[Json]
    platform: str = ""
    user_id: str = ""


def aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("A timezone-aware timestamp is required")
    return value


@dataclass(frozen=True)
class InboundEvent:
    platform: str
    event_id: str
    kind: str
    conversation_id: str
    author_id: str
    text: str
    created_at: datetime
    ref_id: str | None = None
    raw: Json = field(default_factory=dict)
    is_group: bool = False

    def __post_init__(self) -> None:
        aware(self.created_at)
        if not re.fullmatch(r"[a-z][a-z0-9_]*", self.platform):
            raise ValueError("Invalid platform")
        if not re.fullmatch(r"[0-9]+", self.author_id):
            raise ValueError("Author ID must contain digits")
        if not self.event_id or not self.conversation_id:
            raise ValueError("Event and conversation IDs are required")

    @property
    def identity(self) -> str:
        return f"{self.platform}:{self.author_id}"


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: Json = field(default_factory=lambda: {"type": "object", "properties": {}})
    writes: bool = False
    target_arg: str | None = None
    price_usd: float | None = None


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: Json | str = field(default_factory=dict)


@dataclass(frozen=True)
class OpenedConversation:
    conversation_id: str
    user_id: str
    note: str | None = None
    kind: Literal["dm", "group"] = "dm"


@dataclass(frozen=True)
class ToolResult:
    data: Any = None
    error: bool = False
    cost_usd: float | None = None
    target_ids: tuple[str, ...] = ()
    events: tuple[InboundEvent, ...] = ()
    opened: tuple[OpenedConversation, ...] = ()
    author_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    reasoning_tokens: int = 0
    cache_write_tokens: int = 0


@dataclass(frozen=True)
class ChatResult:
    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    usage: Usage = field(default_factory=Usage)
    cost_usd: float | None = None
    cost_source: Literal["vendor", "tokens", "unknown"] = "unknown"
    provider_state: Json | None = None


ErrorKind = Literal["rate_limited", "auth", "rejected", "unknown"]


class ProviderError(Exception):
    """A sanitized model failure shared by providers and the core."""

    def __init__(self, kind: ErrorKind, until: datetime | None = None) -> None:
        self.kind = kind
        self.until = until
        super().__init__({"rate_limited": "Provider rate limited", "auth": "Provider authorization failed",
                          "rejected": "Provider request rejected", "unknown": "Provider result unknown"}[kind])


@dataclass(frozen=True)
class ImageData:
    data: bytes
    mime: str


@dataclass(frozen=True)
class FetchedImage:
    data: bytes
    mime: str
    kind: Literal["photo", "animated_gif", "video"]
    url: str | None = None
    cost_usd: float = 0.0
    width: int = 0
    height: int = 0


@dataclass(frozen=True)
class ImageResult:
    data: bytes
    mime: str
    cost_usd: float | None = None


class ImageError(Exception):
    """A sanitized image vendor failure with optional reported charges."""

    def __init__(self, status: int | None, says: str, *, cost_usd: float | None = None,
                 kind: ErrorKind = "rejected", until: datetime | None = None) -> None:
        self.status = status
        self.says = says[:500]
        self.cost_usd = cost_usd
        self.kind = kind
        self.until = until
        super().__init__(f"Image HTTP {status if status is not None else 'unavailable'}")


class MemoryUnavailable(Exception):
    """The backend could not establish whether a file exists."""


@dataclass(frozen=True)
class PollResult:
    """Progress retains unfinished streams; cursor commits the requested sweep."""
    events: tuple[InboundEvent, ...] = ()
    cursor: str | None = None
    progress: Json = field(default_factory=dict)
    reached_cursor: bool = True
    cost_usd: float | None = None


@dataclass(frozen=True)
class MemoryHit:
    path: str
    text: str


@dataclass(frozen=True)
class BackoffSignal:
    kind: Literal["global_pause", "target_stop", "permanent", "unknown", "none"]
    target: str | None = None
    until: datetime | None = None
    status: int | None = None
    says: str = ""
    outcome: Literal["not_sent", "unknown"] | None = None
    person: str | None = None


@dataclass(frozen=True)
class ReconcileResult:
    status: Literal["sent", "not_sent", "unknown"]
    data: Any = None
    cost_usd: float | None = None


@dataclass(frozen=True)
class GuardDecision:
    allowed: bool
    reason: str = ""


@dataclass
class Scope:
    kind: Literal["main", "dm", "group"]
    platform: str = ""
    conversation_id: str = ""
    user_id: str = ""
    is_owner: bool = False
    targets: set[tuple[str, str]] = field(default_factory=set)
    author_targets: set[tuple[str, str]] = field(default_factory=set)

    def __post_init__(self) -> None:
        if self.kind == "group":
            self.user_id = ""
            self.is_owner = False

    @property
    def key(self) -> str:
        return "main" if self.kind == "main" else f"{self.kind}:{self.platform}:{self.conversation_id}"

    @property
    def bucket(self) -> str:
        if self.kind == "main":
            return "public"
        if self.kind == "group":
            return f"groups/{self.platform}-{self.conversation_id.lstrip('+-')}"
        return f"users/{self.platform}-{self.user_id}"

