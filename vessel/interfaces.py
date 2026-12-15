"""All plugin contracts live here; the core never imports vendor SDKs."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Callable, Protocol

if TYPE_CHECKING:
    from vessel.adapters.x.chat_crypto import DecryptResult

from vessel.browser.types import BrowserStep, PageSnapshot
from vessel.types import (
    BackoffSignal, ChatResult, FetchedImage, GuardDecision, ImageData, ImageResult, InboundEvent, Json, MemoryHit, PollResult,
    ReconcileResult, Scope, ToolCall, ToolResult, ToolSpec,
)

from vessel.http import Transport  # Re-export the transport plugin contract.


class BrowserDriver(Protocol):
    """Optional scripted browser backend (CDP or offline fake)."""

    def open_page(self, url: str, *, wait_patterns: tuple[str, ...] = (),
                  timeout_seconds: float = 30.0,
                  capture_patterns: tuple[str, ...] = (), evaluate: str | None = None) -> PageSnapshot: ...

    def run_steps(self, url: str, steps: tuple[BrowserStep, ...], *,
                  wait_patterns: tuple[str, ...] = (), timeout_seconds: float = 30.0,
                  capture_patterns: tuple[str, ...] = (),
                  preflight: Callable[[PageSnapshot], None] | None = None,
                  evaluate: str | None = None) -> PageSnapshot: ...

    def close(self) -> None: ...


class Provider(Protocol):
    """Optional keeps_images: bool preserves images until session end; absent means False."""

    def chat(self, messages: list[Json], tools: list[ToolSpec], max_tokens: int, *,
             thinking: str | None = None) -> ChatResult: ...

    def estimate_max_cost(self, messages: list[Json], tools: list[ToolSpec], max_tokens: int) -> float: ...


class ImageProvider(Protocol):
    def generate(self, prompt: str, references: list[ImageData], option: Json) -> ImageResult: ...

    def estimate(self, references: int, option: Json) -> float: ...


class Memory(Protocol):
    def read(self, path: str) -> str | None: ...

    def write(self, path: str, text: str) -> bool: ...

    def search(self, query: str, prefixes: list[str]) -> list[MemoryHit]: ...

    def list(self, prefix: str) -> list[str]: ...


class DreamMemory(Protocol):
    """Internal absolute-URI operations, never exposed as memory tools."""
    root_uri: str

    def read_text(self, uri: str) -> str | None: ...

    def write_text(self, uri: str, text: str, *, index: bool = True) -> bool: ...

    def delete_uri(self, uri: str) -> bool: ...

    def list_uri(self, uri: str) -> list[Json]: ...

    def search_uri(self, query: str, target_uri: str, limit: int) -> list[Json]: ...

    def commit_session(self, session_id: str) -> str: ...

    def task_status(self, task_id: str, *, timeout: float | None = None) -> Json | None: ...


class Adapter(Protocol):
    name: str
    streams: tuple[str, ...]
    data: Json

    def poll(self, state: Json) -> PollResult: ...

    def public_tools(self) -> list[ToolSpec]: ...

    def conversation_tools(self) -> list[ToolSpec]: ...

    def execute(self, call: ToolCall, scope: Scope, *, max_cost: float = ...) -> ToolResult: ...

    def classify_error(self, err: Exception) -> BackoffSignal: ...

    def price(self, call: ToolCall) -> float: ...

    def reconcile(self, attempt: Json, now: datetime) -> ReconcileResult: ...


class SharedTools(Protocol):
    """Optional read-only tools available inside other platforms' DM and group sessions."""

    def shared_tools(self) -> list[ToolSpec]: ...


class WakeReset(Protocol):
    """Optional hook called before each wake and each scheduled watch poll."""

    def start_wake(self) -> None: ...


class ConversationDone(Protocol):
    """Optional adapter hook for a normally completed private or group session."""

    def conversation_done(self, scope: Scope) -> None: ...


class GroupChats(Protocol):
    """Optional group discovery and session context; empty tools disable groups."""

    def group_tools(self) -> list[ToolSpec]: ...

    def group_listing(self) -> list[Json]: ...

    def group_messages(self, scope: Scope) -> tuple[InboundEvent, ...]: ...


class AdapterLabels(Protocol):
    """Optional human-facing labels; fall back to name and an empty hint."""
    label: str
    private_hint: str


class AdapterContext(Protocol):
    """Optional attributes set by Heartbeat before any adapter operation."""
    dry_run: bool
    owner_id: str | None


class ReconciliationCapability(Protocol):
    """Optional; absent means True. False finalizes uncertain sends immediately."""
    can_reconcile: bool


class ActionValidation(Protocol):
    """Optional preflight before reservations and outbound attempts."""

    def validate(self, call: ToolCall) -> str | None: ...


class AttemptDetails(Protocol):
    """Optional recovery fields, recursively merged into the current attempt.

    Called at media checkpoints and after execute, including on failure.
    """

    def attempt_details(self, call: ToolCall, scope: Scope) -> Json: ...


class AdapterMedia(Protocol):
    """Optional drawing access and durable upload checkpoints."""
    media_source: Callable[[str], tuple[bytes, str]] | None
    media_checkpoint: Callable[[], None] | None


class SleepingCollector(Protocol):
    """Optional inbox collection independent of wakes, allowance and pauses."""
    collect_minutes: float

    def collect(self, now: datetime) -> None: ...


class MessageWatcher(Protocol):
    """Optional polling interval while watching for new messages."""
    watch_minutes: float


class PrivateFingerprints(Protocol):
    """Optional opaque preview digests, separate from the visible listing."""

    def private_fingerprints(self) -> dict[str, str]: ...


class PrivateListing(Protocol):
    """Optional metadata-only private conversation discovery."""

    def private_listing(self) -> list[Json]: ...


class PrivateInbox(Protocol):
    """Durable handoff between paid reads and archive-before-queue ingestion."""

    def unclaimed_events(self) -> tuple[InboundEvent, ...]: ...

    def acknowledge_events(self, events: tuple[InboundEvent, ...]) -> None: ...


class EventIngestor(Protocol):
    def __call__(self, events: tuple[InboundEvent, ...], now: datetime, *, enqueue: bool) -> None: ...


class ImageFetcher(Protocol):
    """Optional adapter hook for explicitly requested incoming images."""

    def fetch_image(self, source: Json, *, original: bool) -> FetchedImage: ...


class ChatCrypto(Protocol):
    def load(self, keys_b64: str, version: str, user_id: str) -> None: ...

    def add_public_keys(self, records: dict[str, list[Json]]) -> None: ...

    def decrypt(self, events: list[str]) -> "DecryptResult": ...

    def missing_users(self, result: "DecryptResult") -> list[str]: ...

    def encrypt_text(self, conversation_id: str, text: str, attachments: list[Json]) -> Json: ...

    def encrypt_file(self, data: bytes, event_b64: str, media_hash_key: str) -> bytes: ...

    def decrypt_file(self, data: bytes, event_b64: str, keys: dict[str, bytes] | None,
                     media_hash_key: str) -> bytes: ...

    def encrypted_size(self, n: int) -> int: ...

    def key_change(self, conversation_id: str) -> Json: ...


class Guard(Protocol):
    def check(self, text: str, action: str, platform: str, target: str | None) -> GuardDecision: ...


class InstanceSource(Protocol):
    def config_text(self) -> str: ...

    def documents(self) -> dict[str, str]: ...

    def read_runtime(self) -> Json | None: ...

    def write_runtime(self, value: Json) -> bool: ...

