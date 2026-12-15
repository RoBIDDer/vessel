"""Shared wake counters and the provider/tool loop with fixed private recipients."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from copy import deepcopy
import base64
from datetime import datetime, timedelta
import hashlib
import json
import logging
import math
from uuid import uuid4
from typing import Callable

from vessel.config import InstanceConfig
from vessel.core.backoff import Backoff
from vessel.core.budget import Budget, format_money
from vessel.core.dry_run import preview
from vessel.core.drawings import DrawingStore, ReferenceImages, card_description, card_field, drawing_name
from vessel.core.incoming import IncomingImages
from vessel.core.messages import retire_images
from vessel.core.guards import check_chain
from vessel.core.isolation import authorize, authorize_prefix, fixed_recipient
from vessel.core.prompt import group_message_body, message_body, platform_quoted
from vessel.core.reminders import settle_done
from vessel.core.schedule import next_wake_tool, set_plan
from vessel.core.state import StateStore
from vessel.interfaces import Adapter, EventIngestor, Guard, ImageProvider, Provider
from vessel.ledger import Ledger
from vessel.memory.cache import CachedMemory
from vessel.types import BackoffSignal, ImageData, ImageError, InboundEvent, Json, MemoryUnavailable, OpenedConversation, ProviderError, Scope, SessionRecord, ToolCall, ToolResult, ToolSpec

log = logging.getLogger(__name__)


def validate_group_events(events: tuple[InboundEvent, ...], scope: Scope) -> None:
    if any(event.platform != scope.platform or event.kind != "group" or not event.is_group or
           event.conversation_id != scope.conversation_id for event in events):
        raise ValueError("Read events do not match this group conversation")


def _spec(name: str, description: str, properties: Json, required: list[str]) -> ToolSpec:
    return ToolSpec(name, description, {"type": "object", "properties": properties,
                                      "required": required, "additionalProperties": False})


def _merge_details(attempt: Json, details: Json) -> None:
    for key, value in details.items():
        if isinstance(value, dict) and isinstance(attempt.get(key), dict):
            _merge_details(attempt[key], value)
        else:
            attempt[key] = deepcopy(value)


def _log_tool_result(call: ToolCall, scope: Scope, result: ToolResult) -> None:
    if not result.error:
        log.info("action=tool name=%s scope=%s ok=true", call.name, scope.kind)
        return
    # Vendor replies may echo message bodies or credentials; log only the error label.
    error = result.data.get("error", "Tool failed") if isinstance(result.data, dict) else result.data
    error = error if isinstance(error, str) else "Tool failed"
    error = " ".join(error.split())
    # A guard or adapter may include an input value in its error text.
    values: list[object] = [call.arguments]
    inputs: set[str] = set()
    while values:
        value = values.pop()
        if isinstance(value, dict):
            values.extend(value.values())
        elif isinstance(value, list):
            values.extend(value)
        elif isinstance(value, str) and value.strip():
            inputs.add(" ".join(value.split()))
    for value in sorted(inputs, key=len, reverse=True):
        error = error.replace(value, "[redacted]")
    error = error[:200]
    log.info("action=tool name=%s scope=%s ok=false error=%s", call.name, scope.kind, error)


CORE_TOOLS = [
    _spec("memory_read", "Read a memory file in public/, private/ or users/", {"path": {"type": "string"}}, ["path"]),
    _spec("memory_write", "Write a memory file; raw/ and public/soul.md are read-only", {"path": {"type": "string"}, "text": {"type": "string"}}, ["path", "text"]),
    _spec("memory_search", "Search memory; defaults to public/, private/ and users/", {"query": {"type": "string"}, "prefixes": {"type": "array", "items": {"type": "string"}}}, ["query"]),
    _spec("memory_list", "List memory files, including users/", {"prefix": {"type": "string"}}, ["prefix"]),
    _spec("settle_done", "Acknowledge a due memory settlement", {"kind": {"type": "string"}, "period": {"type": "string"}}, ["kind", "period"]),
    _spec("do_nothing", "End this session", {}, []),
]


def _thinking_tool(levels: list[str]) -> ToolSpec:
    return _spec(
        "set_thinking",
        "Choose how deeply to think, from your next step until you change it again or the session ends. "
        f"Levels from quickest to deepest: {', '.join(levels)}. Every session starts at {levels[0]}. "
        "Deeper levels cost more of your allowance; your ledger shows how many calls each level made and their average cost. "
        "When going deeper, call this on its own, before you answer.",
        {"level": {"type": "string", "enum": list(levels)},
         "reason": {"type": "string", "minLength": 1, "maxLength": 200}}, ["level", "reason"],
    )


def _thinking_arguments(arguments: Json | str, levels: list[str]) -> tuple[str, str]:
    if not isinstance(arguments, dict) or set(arguments) != {"level", "reason"}:
        raise ValueError("Invalid thinking arguments")
    level = arguments["level"]
    if not isinstance(level, str) or level not in levels:
        raise ValueError("Invalid thinking level")
    reason = arguments["reason"]
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 200:
        raise ValueError("Invalid thinking reason")
    return level, reason.strip()


@dataclass
class Limits:
    tool_calls: int = 0
    actions: int = 0
    sent: int = 0
    blocked: bool = False
    new_events: int = 0
    sessions: int = 0
    budget_blocked: bool = False
    main_completed: bool = False
    captures: list[SessionRecord] = field(default_factory=list)

    @property
    def reached(self) -> bool:
        return self.blocked


@dataclass(frozen=True)
class SessionResult:
    completed: bool
    sent: int
    messages: list[Json] = field(default_factory=list)


class SessionRunner:
    def __init__(self, config: InstanceConfig, store: StateStore, provider: Provider,
                 adapters: dict[str, Adapter], memory: CachedMemory, ledger: Ledger,
                 budget: Budget, backoff: Backoff, guards: list[Guard] | None = None, *,
                 drawings: DrawingStore | None = None, references: ReferenceImages | None = None,
                 image_providers: dict[str, ImageProvider] | None = None) -> None:
        self.config = config
        self.store = store
        self.provider = provider
        self.adapters = adapters
        self.memory = memory
        self.ledger = ledger
        self.budget = budget
        self.backoff = backoff
        self.guards = guards or []
        self.recorded: list[Json] = []
        self.clock: Callable[[], datetime] | None = None
        self.should_stop: Callable[[], bool] = lambda: False
        self.drawings = drawings
        self.references = references
        self.image_providers = image_providers or {}
        self.shown_drawings: list[Json] = []
        self.incoming = IncomingImages()
        self._incoming_prepared = False
        self.ingest: EventIngestor | None = None
        self.additional_events: list[Json] = []
        self.opened: dict[tuple[str, str, str], OpenedConversation] = {}

    def group_adapters(self) -> dict[str, Adapter]:
        return {name: adapter for name, adapter in self.adapters.items()
                if getattr(adapter, "group_tools", lambda: [])()}

    def prepare_events(self, events: list[Json], *, append: bool = False) -> list[Json]:
        if not append:
            self.incoming = IncomingImages()
            self._incoming_prepared = True
        return self.incoming.events(events)

    def _receive(self, adapter: Adapter, events: tuple[InboundEvent, ...], scope: Scope, now: datetime) -> None:
        if scope.kind == "group":
            validate_group_events(events, scope)
            if adapter.name != scope.platform:
                raise ValueError("Group adapter does not match this session")
            if events and self.ingest is not None:
                self.ingest(events, now, enqueue=False)
            for event in events:
                data = asdict(event)
                data["created_at"] = event.created_at.isoformat()
                self.additional_events.append(data)
            return
        if events and self.ingest is not None:
            if any(event.platform != adapter.name or event.kind != "dm" or event.is_group or
                   scope.kind == "dm" and (event.conversation_id != scope.conversation_id or event.author_id != scope.user_id)
                   for event in events):
                raise ValueError("Read events do not match this private conversation")
            self.ingest(events, now, enqueue=scope.kind == "main")
            acknowledge = getattr(adapter, "acknowledge_events", None)
            if acknowledge is not None:
                acknowledge(events)
        if scope.kind == "dm":
            for event in events:
                data = asdict(event)
                data["created_at"] = event.created_at.isoformat()
                self.additional_events.append(data)

    def tools(self, scope: Scope) -> tuple[list[ToolSpec], dict[str, tuple[Adapter, ToolSpec]]]:
        tools = list(CORE_TOOLS)
        if "thinking" in self.config.provider:
            tools.append(_thinking_tool(self.config.provider["thinking"]["levels"]))
        if self.config.images.get("models"):
            tools.extend(self._drawing_tools())
        else:
            tools.extend(tool for tool in self._drawing_tools() if tool.name != "draw")
        tools.extend([
            _spec("image_view", "Look at an incoming [image xN]. Image input tokens cost money on the next model call. "
                  "Videos and animated GIFs show a preview frame only.", {"ref": {"type": "string"}}, ["ref"]),
            _spec("sticker_save", "Save a static photo you successfully viewed in this session. Free. "
                  "Saved images can be sent like drawings; Vessel does not block sending them. "
                  "Judge copyright and other people's privacy yourself.",
                  {"ref": {"type": "string"}, "name": {"type": "string"},
                   "shows": {"type": "string", "minLength": 1, "maxLength": 300},
                   "use_when": {"type": "string", "minLength": 1, "maxLength": 300}},
                  ["ref", "name", "shows", "use_when"]),
        ])
        if scope.kind == "main":
            tools.append(next_wake_tool(self.config.heartbeat.max_sleep_minutes))
        bindings: dict[str, tuple[Adapter, ToolSpec]] = {}
        for name, adapter in self.adapters.items():
            shared = scope.kind != "main" and name != scope.platform
            if shared:
                additions = getattr(adapter, "shared_tools", lambda: [])()
            elif scope.kind == "group":
                additions = getattr(adapter, "group_tools", lambda: [])()
            else:
                additions = adapter.public_tools() if scope.kind == "main" else adapter.conversation_tools()
            for spec in additions:
                if shared and spec.writes is not False:
                    raise ValueError("Shared tools must be read-only")
                if spec.name in {tool.name for tool in tools}:
                    raise ValueError("Duplicate tool name")
                if scope.kind in {"dm", "group"} and not shared:
                    parameters = dict(spec.parameters)
                    forbidden = {"recipient", "recipient_id", "conversation_id", "user_id", "target", "target_id", "to"}
                    parameters["properties"] = {key: value for key, value in parameters.get("properties", {}).items() if key not in forbidden}
                    parameters["required"] = [key for key in parameters.get("required", []) if key not in forbidden]
                    spec = replace(spec, parameters=parameters)
                if spec.price_usd is not None:
                    spec = replace(spec, description=spec.description + f" About {format_money(spec.price_usd)} per call.")
                bindings[spec.name] = (adapter, spec)
                tools.append(spec)
        return tools, bindings

    def _drawing_tools(self) -> list[ToolSpec]:
        models = self.config.images.get("models", {})
        prices = "; ".join(f"{name}: " + ", ".join(f"option {index} {format_money(option['price_per_image'])}/image"
                            for index, option in enumerate(settings["options"])) +
                            f", references {format_money(settings.get('reference_price', 0))}/image"
                            for name, settings in models.items())
        description = ("Draw one image; you will see it before deciding to use it. " + prices +
                       ". Reference names: " + (", ".join(self.config.images.get("references", {})) or "none") +
                       ". References can also be drawing IDs or names. Vessel imposes no reference image count limit. "
                       "Option is a zero-based index, default 0. Costs come from your allowance.")
        return [
            _spec("draw", description, {"prompt": {"type": "string"}, "model": {"type": "string", "enum": list(models)},
                  "references": {"type": "array", "items": {"type": "string"}}, "option": {"type": "integer", "minimum": 0}}, ["prompt", "model"]),
            _spec("drawing_view", "Look at a drawing by ID or name. No drawing charge; image input tokens cost money.",
                  {"id": {"type": "string"}}, ["id"]),
            _spec("drawing_list", "List the latest 10 drawings and saved images, sticker count and names missing cards. Free.", {}, []),
            _spec("drawing_name", "Name or rename a drawing as a sticker. A used name moves to this drawing. "
                  "First naming requires shows and use_when, each 1-300 characters. When renaming an existing card, descriptions may be omitted. "
                  "Use 1-40 lowercase letters, digits or hyphens, starting with a letter or digit; names cannot look like d/c IDs. Free.",
                  {"id": {"type": "string"}, "name": {"type": "string"},
                   "shows": {"type": "string", "minLength": 1, "maxLength": 300},
                   "use_when": {"type": "string", "minLength": 1, "maxLength": 300}}, ["id", "name"]),
            _spec("sticker_search", "Find up to 5 stickers by meaning in their cards. Free.",
                  {"query": {"type": "string"}}, ["query"]),
        ]

    def _sticker_search(self, query: str) -> ToolResult:
        if not isinstance(query, str) or not query.strip():
            raise ValueError("A sticker query is required")
        if self.drawings is None:
            return ToolResult("Drawing store is unavailable", error=True)
        client = self.memory.backend
        if self.config.memory["kind"] == "openviking":
            try:
                root = client.root_uri + "media/cards/"
                items = self.drawings.match_cards(client.search_uri(query, root, 5), root, 5)
            except Exception:
                return ToolResult("Sticker search is temporarily unavailable; try again later", error=True)
        else:
            items = []
            for item in sorted(self.drawings.stickers(), key=lambda item: item["name"]):
                try:
                    text = self.drawings.card_path(item["id"]).read_text(encoding="utf-8")
                except OSError:
                    continue
                if query.casefold() in text.casefold():
                    items.append(item)
            items = items[:5]
        return ToolResult([{"id": item["id"], "name": item["name"], "shows": item["card"]["shows"],
                            "use_when": item["card"]["use_when"]} for item in items])

    def _incoming_image(self, call: ToolCall, now: datetime, *, origin_scope: str = "main") -> ToolResult:
        args = call.arguments
        ref = args.get("ref")
        if not isinstance(ref, str) or ref not in self.incoming.items:
            return ToolResult("Unknown image reference in this session", error=True)
        incoming = self.incoming.items[ref]
        source = incoming.source
        adapter = self.adapters.get(source["kind"].split("_", 1)[0])
        fetch = getattr(adapter, "fetch_image", None)
        if fetch is None:
            return ToolResult("Image viewing is unavailable", error=True)
        if (call.name != "sticker_save" or source["kind"] == "x_post") and self.backoff.platform_paused(adapter.name, now):
            label = getattr(adapter, "label", adapter.name)
            until = self.backoff.platform_until(adapter.name, self.config.zone)
            return ToolResult(f"{label} is paused until {until}", error=True)
        if call.name == "sticker_save":
            if incoming.viewed is None:
                return ToolResult("View this image successfully with image_view before saving it", error=True)
            if incoming.viewed.kind != "photo":
                return ToolResult("Videos and animated GIFs can only be previewed, not saved", error=True)
            drawing_name(args["name"])
            card = card_description({}, args["shows"], args["use_when"])
            if self.store.dry_run:
                log.info("action=dry_run_would tool=sticker_save ref=%s", ref)
                return ToolResult({"dry_run": True, "id": "c-dry-run"})
            if self.drawings is None:
                return ToolResult("Drawing store is unavailable", error=True)
            image = incoming.viewed
            if source["kind"] == "x_post":
                try:
                    image = fetch({**source, "url": image.url}, original=True)
                except Exception as error:
                    self._image_failure(adapter, error, now, origin_scope)
                    return ToolResult("Image could not be saved; try again later", error=True)
            try:
                origin = {"kind": source["kind"], "date": now.astimezone(self.config.zone).date().isoformat()}
                if source["kind"] == "x_post":
                    origin["post_id"] = source["post_id"]
                elif source["kind"] == "bilibili_cover":
                    origin["bvid"] = source["bvid"]
                else:
                    origin["author_id"] = source["author_id"]
                    if source["kind"] == "telegram_photo" and source.get("group"):
                        origin["group"] = True
                item = self.drawings.collect(image.data, image.mime, origin)
                item = self.drawings.rename(item["id"], args["name"], card["shows"], card["use_when"])
                return ToolResult({"id": item["id"], "name": item["name"]})
            except Exception:
                return ToolResult("Image could not be saved; try again later", error=True)
        pricing = {"kind": source["kind"]}
        if source.get("source"):
            pricing["source"] = source["source"]
        token = self.budget.reserve("image_view", adapter.price(ToolCall(call.id, "image_view", pricing)), now)
        if token is None:
            return ToolResult("Insufficient budget", error=True)
        try:
            image = fetch(source, original=False)
        except Exception as error:
            self.budget.settle(token, getattr(error, "cost_usd", None), now)
            signal = self._image_failure(adapter, error, now, origin_scope)
            return ToolResult({"error": "Image is temporarily unavailable", "platform_says":
                               platform_quoted(adapter.name, now.isoformat(), signal.status, signal.says)}, error=True)
        self.budget.settle(token, image.cost_usd, now)
        incoming.viewed = image
        label = f"[Image {ref}]"
        if image.kind != "photo":
            label += " (preview frame of " + ("a video" if image.kind == "video" else "an animated GIF") + ")"
        self.shown_drawings.extend([{"type": "text", "text": label},
                                   {"type": "image", "mime": image.mime, "data": base64.b64encode(image.data).decode("ascii")}])
        return ToolResult({"ref": ref, "kind": image.kind, "width": image.width, "height": image.height}, cost_usd=image.cost_usd)

    def _image_failure(self, adapter: Adapter, error: Exception, now: datetime, origin_scope: str) -> BackoffSignal:
        signal = adapter.classify_error(error)
        self.backoff.apply(signal, adapter.name, now)
        if signal.kind == "global_pause":
            action = self.backoff.action(signal, adapter.name, now, self.config.zone,
                                         label=getattr(adapter, "label", adapter.name))
            self.backoff.notice(signal, adapter.name, origin_scope, now, action)
        return signal

    def _show_drawing(self, item: Json) -> None:
        if self.drawings is None:
            raise KeyError("Drawing store is unavailable")
        data, mime = self.drawings.image(item["id"])
        label = f"[Drawing {item['id']}" + (f" (name: {item['name']})" if item.get("name") else "") + "]"
        self.shown_drawings.extend([{"type": "text", "text": label},
                                   {"type": "image", "mime": mime, "data": base64.b64encode(data).decode("ascii")}])

    def _drawing(self, call: ToolCall, now: datetime) -> ToolResult:
        if self.drawings is None or (call.name == "draw" and not self.config.images.get("models")):
            return ToolResult("Drawing tools are unavailable", error=True)
        args = call.arguments
        if call.name == "drawing_list":
            def summary(item: Json) -> Json:
                return {**{key: item.get(key) for key in ("id", "name", "created_at")}, "prompt": (item.get("prompt") or "")[:100]}
            named = self.drawings.named()
            return ToolResult({"recent": [summary(item) for item in self.drawings.recent(10)],
                               "message": f"You have {len(named)} named stickers; use sticker_search to find them by meaning.",
                               "named_count": len(named), "missing_cards": [
                                   {"id": item["id"], "name": item["name"], "message":
                                    "No card yet; use drawing_name to add shows and use_when."}
                                   for item in named if not item.get("card")]})
        if call.name in {"drawing_view", "drawing_name"}:
            item = self.drawings.resolve(args["id"])
            if call.name == "drawing_name":
                drawing_name(args["name"])
                for key in ("shows", "use_when"):
                    if key in args:
                        card_field(args[key])
                card_description(item, args.get("shows"), args.get("use_when"))
            if self.store.dry_run:
                log.info("action=dry_run_would tool=%s id=%s", call.name, item["id"])
                return ToolResult({"dry_run": True, "id": item["id"]})
            if call.name == "drawing_name":
                item = self.drawings.rename(item["id"], args["name"], args.get("shows"), args.get("use_when"))
            else:
                self._show_drawing(item)
            return ToolResult({"id": item["id"], "name": item.get("name")})
        model = args["model"]
        settings = self.config.images["models"][model]
        prompt = args["prompt"]
        selected = args.get("option", 0)
        refs = args.get("references", [])
        if (not isinstance(prompt, str) or not prompt.strip() or type(selected) is not int
                or not 0 <= selected < len(settings["options"]) or not isinstance(refs, list)
                or not all(isinstance(ref, str) for ref in refs)):
            raise ValueError("Invalid drawing arguments")
        if self.store.dry_run:
            self.store.dry_run_log.skip("draw")
            log.info("action=dry_run_would tool=draw model=%s", model)
            return ToolResult({"dry_run": True, "id": "d-dry-run"})
        provider = self.image_providers[model]
        option = settings["options"][selected]
        estimate = provider.estimate(len(refs), option)
        token = self.budget.reserve("draw", estimate, now)
        if token is None:
            return ToolResult("Insufficient budget", error=True)
        try:
            inputs: list[ImageData] = []
            for ref in refs:
                if self.references is not None and ref in self.references.references:
                    inputs.append(self.references.image(ref))
                else:
                    data, mime = self.drawings.image(ref)
                    inputs.append(ImageData(data, mime))
            result = provider.generate(prompt, inputs, option)
        except ImageError as error:
            self.budget.settle(token, error.cost_usd if error.cost_usd is not None else 0, now)
            if error.kind in {"rate_limited", "auth"}:
                until = error.until if error.kind == "rate_limited" else now + timedelta(hours=1)
                self.backoff.apply(BackoffSignal("global_pause", until=until or now + timedelta(minutes=30)), "model", now)
            return ToolResult({"error": "rejected", "status": error.status, "vendor_says": error.says}, error=True)
        except Exception:
            self.budget.settle(token, 0, now)
            return ToolResult("Drawing or reference image is temporarily unavailable", error=True)
        cost = estimate if result.cost_usd is None else result.cost_usd
        self.budget.settle(token, cost, now)
        try:
            item = self.drawings.add(result.data, result.mime, {"prompt": prompt, "model": model, "option": selected,
                                     "references": refs, "cost_usd": cost})
        except OSError:
            log.info("action=drawing_save_failed model=%s cost_usd=%s", model, cost)
            return ToolResult({"error": "drawing could not be saved", "cost_usd": cost}, error=True, cost_usd=cost)
        log.info("action=draw model=%s id=%s cost_usd=%s", model, item["id"], cost)
        self._show_drawing(item)
        return ToolResult({"id": item["id"], "name": item.get("name"), "cost_usd": cost}, cost_usd=cost)

    def _core(self, call: ToolCall, scope: Scope, reminders: list[dict[str, str]], now: datetime) -> ToolResult:
        args = call.arguments
        if call.name in {"image_view", "sticker_save"}:
            return self._incoming_image(call, now, origin_scope=scope.key)
        if call.name == "sticker_search":
            return self._sticker_search(args["query"])
        if call.name in {"draw", "drawing_view", "drawing_list", "drawing_name"}:
            return self._drawing(call, now)
        if call.name == "next_wake":
            if scope.kind != "main":
                raise PermissionError("Only the main session can schedule wakes")
            return ToolResult(set_plan(self.store, args, self.clock() if self.clock else now, self.config.heartbeat.max_sleep_minutes,
                                       self.config.zone))
        if call.name == "memory_read":
            return ToolResult(self.memory.read(authorize(args["path"], scope)))
        if call.name == "memory_write":
            path = authorize(args["path"], scope, write=True)
            if not isinstance(args["text"], str):
                raise ValueError("Memory text must be a string")
            return ToolResult({"saved": self.memory.write(path, args["text"])})
        if call.name == "memory_search":
            defaults = ["public/", "private/", "users/"]
            if self.group_adapters():
                defaults.append("groups/")
            prefixes = args.get("prefixes", defaults)
            if not isinstance(prefixes, list) or not all(isinstance(prefix, str) for prefix in prefixes):
                raise ValueError("Prefixes must be a list of strings")
            prefixes = [authorize_prefix(prefix, scope) for prefix in prefixes]
            if not isinstance(args["query"], str):
                raise ValueError("Query must be a string")
            hits = self.memory.search(args["query"], prefixes)
            allowed: list[Json] = []
            for hit in hits:
                try:
                    authorize(hit.path, scope)
                except (ValueError, TypeError, PermissionError):
                    log.info("action=memory_hit_filtered")
                    continue
                allowed.append(asdict(hit))
            return ToolResult(allowed)
        if call.name == "memory_list":
            prefix = authorize_prefix(args["prefix"], scope)
            return ToolResult([authorize(path, scope) for path in self.memory.list(prefix)])
        if call.name == "settle_done":
            settle_done(self.store, args["kind"], args["period"], reminders)
            return ToolResult({"ok": True})
        if call.name == "do_nothing":
            return ToolResult({"ok": True})
        return ToolResult("Unknown tool", error=True)

    def _fingerprint(self, call: ToolCall, scope: Scope) -> str:
        body = {"scope": scope.key, "name": call.name, "arguments": call.arguments}
        return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()

    def _platform(self, call: ToolCall, scope: Scope, adapter: Adapter, spec: ToolSpec,
                  event_keys: list[str], now: datetime, limits: Limits) -> ToolResult:
        if self.backoff.paused(now):
            limits.blocked = True
            return ToolResult("Runtime is globally paused", error=True)
        if self.backoff.platform_paused(adapter.name, now):
            label = getattr(adapter, "label", adapter.name)
            until = self.backoff.platform_until(adapter.name, self.config.zone)
            return ToolResult(f"{label} is paused until {until}", error=True)
        if self.blocked_scope(scope):
            limits.blocked = True
            return ToolResult("Session has an outbound attempt requiring reconciliation", error=True)
        if scope.kind in {"dm", "group"} and adapter.name == scope.platform:
            call = fixed_recipient(call, scope)
        adapter.data = self.store.data["adapter_data"].setdefault(adapter.name, {})
        validate = getattr(adapter, "validate", None)
        error = validate(call) if validate is not None else None
        if error is not None:
            return ToolResult(error, error=True)
        image_action = spec.writes and "images" in spec.parameters.get("properties", {})
        if image_action and "images" in call.arguments:
            images = call.arguments["images"]
            if not isinstance(images, list) or not all(isinstance(item, str) for item in images):
                return ToolResult("Images must be a list of drawing IDs or names", error=True)
            if images:
                identities = []
                for identity in images:
                    try:
                        if self.drawings is None:
                            raise KeyError("Drawing store is unavailable")
                        identities.append(self.drawings.resolve(identity)["id"])
                    except KeyError:
                        recent = self.drawings.recent(3) if self.drawings is not None else []
                        hint = "Recent drawings: " + ", ".join(item["id"] +
                            (f" ({item['name']})" if item.get("name") else "") for item in recent) if recent else "You have no drawings yet"
                        return ToolResult(f"Unknown drawing ID or name: {identity}. {hint}", error=True)
                call = replace(call, arguments={**call.arguments, "images": identities})
        target: str | None = None
        if scope.kind == "main" and spec.target_arg:
            target = call.arguments.get(spec.target_arg)
            # A known post must not authorize a follow, or an author ID a reply.
            if not isinstance(target, str) or (adapter.name, target) not in scope.targets:
                return ToolResult("Target is not present in this round's context", error=True)
            is_author = (adapter.name, target) in scope.author_targets
            if (spec.target_arg == "user_id") != is_author:
                return ToolResult("Target is not present in this round's context", error=True)
        elif scope.kind == "dm" and adapter.name == scope.platform:
            target = scope.user_id
        elif scope.kind == "group" and adapter.name == scope.platform:
            target = scope.conversation_id
        key = self._fingerprint(call, scope)
        round_id = self.store.data["session_rounds"][scope.key]
        if spec.writes and key in self.store.data["completed_actions"]:
            previous = self.store.data["completed_actions"][key]
            if set(event_keys) & set(previous["events"]) or previous["round"] == round_id:
                return ToolResult(previous["result"], error=previous["error"])
        if target is not None and self.backoff.stopped(adapter.name, target, now):
            until = self.backoff.data["targets"][f"{adapter.name}:{target}"]
            ending = "permanently" if until is None else f"until {datetime.fromisoformat(until).astimezone(self.config.zone).isoformat()}"
            return ToolResult(f"Target is stopped {ending}", error=True)
        if spec.writes:
            text = call.arguments.get("text", "")
            if not isinstance(text, str):
                return ToolResult("Action text must be a string", error=True)
            if (image_action and not text.strip()
                    and not call.arguments.get("images")):
                return ToolResult("Text is required without images", error=True)
            decision = check_chain(self.guards, text, call.name, adapter.name, target)
            if not decision.allowed:
                return ToolResult(decision.reason, error=True)
            if self.store.dry_run:
                self.store.dry_run_log.skip("platform_action")
                log.info("action=dry_run_would tool=%s scope=%s target=%s args=%s",
                         call.name, scope.key, target if target is not None else "-",
                         "[redacted]" if scope.kind == "group" else preview(call.arguments))
                limits.actions += 1
                return ToolResult({"dry_run": True})
        estimate = adapter.price(call)
        token = self.budget.reserve(call.name, estimate, now)
        if token is None:
            limits.blocked = True
            limits.budget_blocked = True
            return ToolResult("Insufficient budget", error=True)
        attempt_id = uuid4().hex
        attempt: Json | None = None
        if spec.writes:
            limits.actions += 1
            bucket = scope.bucket
            attempt = {"status": "attempting", "action_key": key, "scope": scope.key,
                       "platform": adapter.name, "bucket": bucket, "reservation": token,
                       "events": event_keys, "round": round_id,
                       "record": {"id": attempt_id, "direction": "out", "platform": adapter.name,
                                  "ts": now.isoformat(), "payload": {"call": asdict(call)}}}
            self.store.data["attempts"][attempt_id] = attempt
            self.store.save()
        try:
            adapter.data = self.store.data["adapter_data"].setdefault(adapter.name, {})
            checkpoint = getattr(adapter, "media_checkpoint", None)
            details = getattr(adapter, "attempt_details", None)

            def save_attempt() -> None:
                if attempt is not None and details is not None:
                    _merge_details(attempt, details(call, scope))
                self.store.save()

            if hasattr(adapter, "media_checkpoint"):
                adapter.media_checkpoint = save_attempt
            try:
                result = adapter.execute(call, scope, max_cost=math.inf)
            finally:
                if hasattr(adapter, "media_checkpoint"):
                    adapter.media_checkpoint = checkpoint
                save_attempt()
        except Exception as exc:
            unclaimed = getattr(adapter, "unclaimed_events", None) if scope.kind != "group" else None
            partial = unclaimed() if unclaimed is not None else ()
            if unclaimed is not None:
                self._receive(adapter, partial, scope, now)
            signal = adapter.classify_error(exc)
            self.backoff.apply(signal, adapter.name, now)
            action = self.backoff.action(signal, adapter.name, now, self.config.zone,
                                         label=getattr(adapter, "label", adapter.name))
            if signal.kind != "none":
                self.backoff.notice(signal, adapter.name, scope.key, now, action)
            outcome = signal.outcome or ("unknown" if signal.kind == "unknown" else "not_sent")
            unknown = attempt is not None and outcome == "unknown"
            can_reconcile = getattr(adapter, "can_reconcile", True)
            if attempt is not None:
                attempt["cost_usd"] = getattr(exc, "cost_usd", None)
            data = {"error": "result_unknown" if unknown else ("rejected" if spec.writes else "failed"),
                    "status": signal.status,
                    "platform_says": platform_quoted(adapter.name, now.astimezone(self.config.zone).isoformat(), signal.status, signal.says),
                    "action_taken": (f"this action will be checked against {getattr(adapter, 'label', adapter.name)} before anything else is sent in this conversation"
                                     if unknown else action)}
            if unknown and not can_reconcile:
                data["action_taken"] = self._unreconciled_message(adapter)
            if partial:
                data["read"] = len(partial)
                if scope.kind == "dm":
                    events = self.prepare_events(self.additional_events[-len(partial):], append=True)
                    data["messages"] = "\n\n".join(message_body(event, self.config) for event in events)
            if unknown and can_reconcile:
                attempt["status"] = "pending_reconciliation"
                self.store.save()
                limits.blocked = True
                log.info("action=outbound_pending_reconciliation")
            else:
                if attempt is not None:
                    attempt["status"] = "confirmed"
                    attempt["result_error"] = True
                    if call.arguments.get("images") and not unknown:
                        attempt["cache_result"] = False
                    attempt["record"]["payload"].update({"result": data, "error": True, "delivered": None if unknown else False,
                        "status": signal.status, "platform_says": signal.says[:2000], "action_taken": data["action_taken"]})
                    self.store.save()
                    self._finish_attempt(attempt_id, attempt, now)
                else:
                    self.budget.settle(token, getattr(exc, "cost_usd", None), now)
                if self.backoff.paused(now):
                    limits.blocked = True
            return ToolResult(data, error=True)
        if attempt is not None:
            attempt["status"] = "confirmed"
            attempt["cost_usd"] = result.cost_usd
            attempt["record"]["payload"]["result"] = result.data
            attempt["record"]["payload"]["error"] = result.error
            attempt["result_error"] = result.error
            self.store.save()
        if attempt is not None:
            self._finish_attempt(attempt_id, attempt, now)
        else:
            self.budget.settle(token, result.cost_usd, now)
        if result.events:
            self._receive(adapter, result.events, scope, now)
            if scope.kind in {"dm", "group"}:
                events = self.prepare_events(self.additional_events[-len(result.events):], append=True)
                body = (group_message_body(events, self.config) if scope.kind == "group" else
                        "\n\n".join(message_body(event, self.config) for event in events))
                result = replace(result, data={**(result.data if isinstance(result.data, dict) else {}),
                    "messages": body})
        if scope.kind == "main":
            # Some adapters checkpoint private bodies separately from the main tool result.
            opened_dms = {(item.conversation_id, item.user_id) for item in result.opened if item.kind == "dm"}
            unclaimed = getattr(adapter, "unclaimed_events", None)
            if opened_dms and unclaimed is not None:
                self._receive(adapter, tuple(event for event in unclaimed()
                                             if (event.conversation_id, event.author_id) in opened_dms), scope, now)
            for opened in result.opened:
                key = (opened.kind, adapter.name, opened.conversation_id)
                previous = self.opened.get(key)
                note = opened.note if opened.kind == "group" else opened.note or (previous.note if previous else None)
                self.opened[key] = replace(opened, note=note)
        if not result.error:
            scope.targets.update((adapter.name, identity) for identity in result.target_ids)
            scope.author_targets.update((adapter.name, identity) for identity in result.author_ids)
            if spec.writes:
                limits.sent += 1
            elif isinstance(result.data, list):
                result = replace(result, data=self.incoming.posts(result.data))
            elif isinstance(result.data, dict):
                result = replace(result, data=self.incoming.attach(result.data))
        return result

    @staticmethod
    def _unreconciled_message(adapter: Adapter) -> str:
        return f"{getattr(adapter, 'label', adapter.name)} cannot confirm whether this was sent; it may have arrived"

    def _finish_attempt(self, attempt_id: str, attempt: Json, now: datetime) -> None:
        self.budget.settle(attempt["reservation"], attempt.get("cost_usd"), now)
        self.ledger.append(attempt["bucket"], attempt["record"])
        if attempt.get("cache_result", True):
            self.store.data["completed_actions"][attempt["action_key"]] = {
                "events": attempt["events"], "round": attempt["round"],
                "result": attempt["record"]["payload"].get("result"), "error": attempt.get("result_error", False),
            }
        if not attempt.get("result_error", False):
            scope_key = attempt["scope"]
            self.store.data["session_sent"][scope_key] = self.store.data["session_sent"].get(scope_key, 0) + 1
        del self.store.data["attempts"][attempt_id]
        self.store.save()

    def recover(self, now: datetime) -> None:
        if self.store.dry_run:
            if self.store.data["attempts"]:
                self.store.dry_run_log.skip("recovery")
            return
        for attempt_id, attempt in tuple(self.store.data["attempts"].items()):
            if attempt["status"] == "confirmed":
                self._finish_attempt(attempt_id, attempt, now)
                log.info("action=outbound_recovered")
            elif attempt["status"] == "rejected":
                self.budget.settle(attempt["reservation"], None, now)
                del self.store.data["attempts"][attempt_id]
                self.store.save()
            else:
                adapter = self.adapters.get(attempt["platform"])
                if adapter is not None and not getattr(adapter, "can_reconcile", True):
                    action = self._unreconciled_message(adapter)
                    says = "send interrupted before its result was recorded"
                    signal = BackoffSignal("unknown", says=says, outcome="unknown")
                    self.backoff.apply(signal, adapter.name, now)
                    self.backoff.notice(signal, adapter.name, attempt["scope"], now, action)
                    data = {"error": "result_unknown", "status": None,
                            "platform_says": platform_quoted(adapter.name, now.astimezone(self.config.zone).isoformat(), None, says),
                            "action_taken": action}
                    attempt.update(status="confirmed", result_error=True, cache_result=True)
                    attempt["record"]["payload"].update(result=data, error=True, delivered=None,
                                                       status=None, platform_says=says, action_taken=action)
                    self.store.save()
                    self._finish_attempt(attempt_id, attempt, now)
                    log.info("action=outbound_recovered")
                    continue
                attempt["status"] = "pending_reconciliation"
                self.store.save()
                stamp = datetime.fromisoformat(attempt["record"]["ts"])
                if (adapter is not None and now - stamp >= timedelta(minutes=2) and not self.backoff.paused(now)
                        and not self.backoff.platform_paused(adapter.name, now)):
                    call = ToolCall("reconcile", f"{adapter.name}_reconcile")
                    adapter.data = self.store.data["adapter_data"].setdefault(adapter.name, {})
                    token = self.budget.reserve(call.name, adapter.price(call), now)
                    if token is not None:
                        try:
                            result = adapter.reconcile(attempt, now)
                        except Exception as exc:
                            self.budget.settle(token, getattr(exc, "cost_usd", None), now)
                            signal = adapter.classify_error(exc)
                            if signal.kind == "global_pause":
                                self.backoff.apply(signal, adapter.name, now)
                        else:
                            self.budget.settle(token, result.cost_usd, now)
                            if result.status in {"sent", "not_sent"}:
                                attempt["status"] = "confirmed"
                                payload = attempt["record"]["payload"]
                                if result.status == "sent":
                                    payload.update({"result": result.data, "error": False, "reconciled": True})
                                    attempt["result_error"] = False
                                else:
                                    payload.update({"error": True, "delivered": False, "status": None,
                                        "platform_says": f"not found on {getattr(adapter, 'label', adapter.name)} during reconciliation", "action_taken": "none"})
                                    attempt["result_error"] = True
                                    attempt["cache_result"] = False
                                self.store.save()
                                self._finish_attempt(attempt_id, attempt, now)
                                continue
                        finally:
                            self.store.save()
                log.info("action=outbound_pending_reconciliation")

    def blocked_scope(self, scope: Scope) -> bool:
        return any(attempt["scope"] == scope.key for attempt in self.store.data["attempts"].values())

    def _conversation_done(self, scope: Scope) -> None:
        if scope.kind not in {"dm", "group"} or self.store.dry_run:
            return
        adapter = self.adapters.get(scope.platform)
        hook = getattr(adapter, "conversation_done", None)
        if hook is not None:
            try:
                hook(scope)
            except Exception:
                log.info("action=conversation_done_failed")

    def run(self, scope: Scope, system: str, user: str, event_keys: list[str], now: datetime,
            limits: Limits, reminders: list[dict[str, str]]) -> SessionResult:
        self.recorded = []
        self.additional_events = []
        if scope.kind == "main":
            self.opened = {}
        if not self._incoming_prepared:
            self.incoming = IncomingImages()
        self._incoming_prepared = False
        if self.blocked_scope(scope):
            return SessionResult(False, 0)
        limits.sessions += 1
        if scope.key not in self.store.data["session_rounds"]:
            self.store.data["session_rounds"][scope.key] = uuid4().hex
            self.store.save()
        tools, bindings = self.tools(scope)
        messages: list[Json] = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        keeps_images = getattr(self.provider, "keeps_images", False)
        start_sent = limits.sent
        thinking = self.config.provider.get("thinking")
        levels = thinking["levels"] if thinking is not None else []
        available = list(levels)
        level = levels[0] if levels else None

        def fallback(reason: str) -> None:
            nonlocal level, available
            available = available[:available.index(level)]
            log.info("action=thinking_fallback level=%s reason=%s", level, reason)
            level = levels[0]

        try:
            while not limits.reached and not self.backoff.paused(now):
                if self.should_stop() or self.budget.exhausted(now):
                    limits.blocked = True
                    break
                max_tokens = thinking["max_tokens"][level] if thinking is not None else self.config.provider["max_tokens"]
                estimate = self.provider.estimate_max_cost(messages, tools, max_tokens)
                token = self.budget.reserve(f"model_{level}" if thinking is not None else "model", estimate, now)
                if token is None and thinking is not None and level != levels[0]:
                    fallback("budget")
                    max_tokens = thinking["max_tokens"][level]
                    estimate = self.provider.estimate_max_cost(messages, tools, max_tokens)
                    token = self.budget.reserve(f"model_{level}", estimate, now)
                if token is None:
                    limits.blocked = True
                    limits.budget_blocked = True
                    return SessionResult(False, limits.sent - start_sent, messages[1:])
                self.recorded = messages
                try:
                    if thinking is None:
                        result = self.provider.chat(messages, tools, max_tokens)
                    else:
                        result = self.provider.chat(messages, tools, max_tokens, thinking=level)
                except Exception as error:
                    kind = error.kind if isinstance(error, ProviderError) else "unknown"
                    self.budget.settle(token, None if kind == "unknown" else 0, now)
                    if kind == "rate_limited":
                        self.backoff.apply(BackoffSignal("global_pause", until=error.until or now + timedelta(minutes=30)), "model", now)
                    elif kind == "auth":
                        self.backoff.apply(BackoffSignal("global_pause", until=now + timedelta(minutes=60)), "model", now)
                        log.info("action=provider_auth_failed")
                    log.info("action=provider_failed kind=%s", kind)
                    if thinking is not None and level != levels[0] and kind in {"rejected", "unknown"}:
                        fallback("failed")
                        continue
                    limits.blocked = True
                    return SessionResult(False, limits.sent - start_sent, messages[1:])
                finally:
                    if not keeps_images:
                        retire_images(messages)
                self.budget.settle(token, result.cost_usd, now)
                if result.cost_usd is None:
                    log.info("action=provider_cost_estimated")
                elif result.cost_usd > estimate:
                    log.info("action=reservation_exceeded")
                messages.append({"role": "assistant", "content": result.text,
                                 "tool_calls": [asdict(call) for call in result.tool_calls],
                                 "provider_state": result.provider_state})
                if not result.tool_calls:
                    self._conversation_done(scope)
                    return SessionResult(True, self.store.data["session_sent"].get(scope.key, 0), messages[1:])
                if self.should_stop():
                    limits.blocked = True
                    break
                if self.budget.exhausted(now):
                    limits.blocked = True
                    break
                self.shown_drawings = []
                # Choose the switch before executing anything in this batch, including do_nothing.
                switching: ToolCall | None = None
                if thinking is not None:
                    for call in result.tool_calls:
                        if call.name == "set_thinking":
                            try:
                                target, _ = _thinking_arguments(call.arguments, levels)
                            except ValueError:
                                continue
                            if target in available and levels.index(target) > levels.index(level):
                                switching = call
                                break
                for call in result.tool_calls:
                    if limits.reached or self.backoff.paused(now) or self.budget.exhausted(now) or self.should_stop():
                        limits.blocked = True
                        return SessionResult(False, limits.sent - start_sent, messages[1:])
                    limits.tool_calls += 1
                    try:
                        if switching is not None and call is not switching:
                            tool_result = ToolResult("Not executed: you chose to think more deeply first. Call it again if you still want it.", error=True)
                        elif not isinstance(call.arguments, dict):
                            tool_result = ToolResult("Tool arguments must be a JSON object", error=True)
                        elif thinking is not None and call.name == "set_thinking":
                            target, reason = _thinking_arguments(call.arguments, levels)
                            if target not in available:
                                tool_result = ToolResult(f"Thinking level {target} is not available for the rest of this session. "
                                                         f"Available: {', '.join(available)}.", error=True)
                            elif target == level:
                                tool_result = ToolResult(f"Your thinking level is already {level}.")
                            else:
                                previous = level
                                level = target
                                history = self.store.data.setdefault("thinking_changes", [])
                                history.append({"ts": now.isoformat(), "scope": scope.key, "from": previous,
                                                "to": level, "reason": reason})
                                del history[:-200]
                                self.store.save()
                                log.info("action=thinking_changed scope=%s from=%s to=%s", scope.kind, previous, level)
                                notice = f"Your thinking level is now {level}."
                                if not keeps_images:
                                    notice += " Images you looked at earlier are no longer visible; view them again if you need them."
                                tool_result = ToolResult(notice)
                        elif call.name in bindings:
                            adapter, spec = bindings[call.name]
                            tool_result = self._platform(call, scope, adapter, spec, event_keys, now, limits)
                        else:
                            tool_result = self._core(call, scope, reminders, now)
                    except MemoryUnavailable:
                        tool_result = ToolResult("Memory is temporarily unavailable; do not overwrite this file based on this read", error=True)
                    except (KeyError, ValueError, TypeError, PermissionError):
                        tool_result = ToolResult("Invalid arguments or access denied", error=True)
                    _log_tool_result(call, scope, tool_result)
                    messages.append({"role": "tool", "tool_call_id": call.id, "name": call.name,
                                     "content": json.dumps({"data": tool_result.data, "error": tool_result.error,
                                                            "target_ids": list(tool_result.target_ids)}, ensure_ascii=False)})
                    if call.name == "do_nothing" and switching is None:
                        if self.shown_drawings:
                            continue
                        self._conversation_done(scope)
                        return SessionResult(True, self.store.data["session_sent"].get(scope.key, 0), messages[1:])
                if self.shown_drawings:
                    messages.append({"role": "user", "content": self.shown_drawings})
                if self.budget.exhausted(now):
                    limits.blocked = True
            return SessionResult(False, limits.sent - start_sent, messages[1:])
        finally:
            retire_images(messages)
