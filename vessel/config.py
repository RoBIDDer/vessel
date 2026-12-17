"""Strict instance configuration without storing resolved secrets."""

from __future__ import annotations

from dataclasses import dataclass, field
import math
import os
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from vessel.types import Json


class ConfigError(ValueError):
    pass


class UniqueLoader(yaml.SafeLoader):
    pass


def _mapping(loader: UniqueLoader, node: yaml.MappingNode) -> Json:
    result: Json = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node)
        if not isinstance(key, str) or key in result:
            raise ConfigError("Configuration keys must be unique strings")
        result[key] = loader.construct_object(value_node)
    return result


UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def table(value: Any, allowed: set[str], required: set[str], label: str) -> Json:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ConfigError(f"Expected a mapping: {label}")
    if set(value) - allowed:
        raise ConfigError(f"Unknown configuration key in {label}")
    if required - set(value):
        raise ConfigError(f"Missing required configuration key in {label}")
    return value


def string(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"Expected a nonempty string: {label}")
    return value


def number(value: Any, label: str, *, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"Expected a number: {label}")
    if not math.isfinite(value) or value < 0 or (positive and value == 0):
        raise ConfigError(f"Invalid numeric range: {label}")
    return float(value)


def integer(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ConfigError(f"Expected a positive integer: {label}")
    return value


def env_name(value: Any) -> str:
    value = string(value, "environment variable name")
    if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", value):
        raise ConfigError("Invalid environment variable name")
    return value


def resolve_secret(name: str) -> str:
    name = env_name(name)
    value = os.environ.get(name)
    if not value:
        raise ConfigError(f"Required secret environment variable is missing: {name}")
    return value


@dataclass(frozen=True)
class HeartbeatConfig:
    minutes: float = 10
    jitter: float = 0.1
    settlement_time: str = "04:30"
    seen_retention_days: int = 14
    max_sleep_minutes: int = 1440


@dataclass(frozen=True)
class BackoffConfig:
    unknown_window_minutes: float = 30
    unknown_pause_minutes: float = 30


DEFAULT_SELF_DOCUMENTS = {"milestones": "Milestones", "persona": "Persona", "conduct": "Conduct"}


@dataclass(frozen=True)
class DreamConfig:
    enabled: bool = False
    deep_sleep_minutes: int = 180
    max_gap_hours: float = 24
    impression_prices: Json = field(default_factory=lambda: {
        "in_per_mtok": 0, "out_per_mtok": 0, "embedding_per_mtok": 0})
    estimate_per_commit_usd: float = 0.02
    task_wait_seconds: float = 120
    material_limit: int = 30000
    max_tokens: int = 8192


def dream_config(value: Any) -> DreamConfig:
    value = dict(table(value, set(DreamConfig.__dataclass_fields__), set(), "dream"))
    if not isinstance(value.get("enabled", False), bool):
        raise ConfigError("Dream enabled must be boolean")
    for key in {"deep_sleep_minutes", "material_limit", "max_tokens"} & value.keys():
        integer(value[key], "dream." + key)
    for key in {"max_gap_hours", "estimate_per_commit_usd", "task_wait_seconds"} & value.keys():
        number(value[key], "dream." + key, positive=key == "max_gap_hours")
    prices = dict(DreamConfig().impression_prices)
    for key, price in table(value.get("impression_prices", {}), set(prices), set(), "dream.impression_prices").items():
        prices[key] = number(price, "dream.impression_prices." + key)
    value["impression_prices"] = prices
    return DreamConfig(**value)


@dataclass(frozen=True)
class InstanceConfig:
    name: str
    timezone: str
    owner: dict[str, str]
    provider: Json
    memory: Json
    adapters: dict[str, Json]
    usd_per_month: float
    heartbeat: HeartbeatConfig = field(default_factory=HeartbeatConfig)
    backoff: BackoffConfig = field(default_factory=BackoffConfig)
    guards: tuple[str, ...] = ()
    data_dir: str = "data"
    owner_name: str | None = None
    self_documents: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_SELF_DOCUMENTS))
    dream: DreamConfig = field(default_factory=DreamConfig)
    images: Json = field(default_factory=lambda: {"models": {}, "references": {}})

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


def _plugin(value: Any, label: str, allowed: set[str], kinds: set[str]) -> Json:
    value = table(value, allowed, {"kind"}, label)
    if not isinstance(value["kind"], str) or value["kind"] not in kinds:
        raise ConfigError(f"Unsupported plugin kind: {label}")
    for key, item in value.items():
        if key.endswith("_env"):
            env_name(item)
    if "prices" in value:
        prices = table(value["prices"], {"in_per_mtok", "out_per_mtok", "cached_per_mtok", "poll", "read", "write"}, set(), label + ".prices")
        for key, price in prices.items():
            number(price, key)
    for key in {"model", "url", "root_uri", "base_url"} & value.keys():
        string(value[key], key)
    return dict(value)


PROTOCOLS = {"openai_responses", "anthropic_messages", "gemini", "openai_chat"}
VENDOR_PROTOCOLS = {"openai": "openai_responses", "xai": "openai_responses",
                    "anthropic": "anthropic_messages", "google": "gemini"}


def image_name(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", value):
        raise ConfigError("Invalid image name")
    return value


def reference_path(value: Any) -> str:
    value = string(value, "image reference path")
    if (value.startswith("/") or "\\" in value or ":" in value or "%" in value
            or any(part in {"", ".", ".."} for part in value.split("/"))):
        raise ConfigError("Image reference path must be relative without traversal")
    return value


def images_config(value: Any) -> Json:
    value = table(value, {"models", "references"}, set(), "images")
    models = value.get("models", {})
    references = value.get("references", {})
    if not isinstance(models, dict) or not isinstance(references, dict):
        raise ConfigError("Image models and references must be mappings")
    checked: Json = {}
    for name, settings in models.items():
        image_name(name)
        settings = dict(table(settings, {"vendor", "protocol", "base_url", "model", "api_key_env",
                                         "options", "reference_price", "timeout_seconds", "token_prices"},
                              {"vendor", "protocol", "base_url", "model", "api_key_env", "options"}, "images.models"))
        if settings["protocol"] not in ("xai_images", "openai_images", "gemini_images"):
            raise ConfigError("Unsupported image provider protocol")
        string(settings["vendor"], "images.vendor")
        string(settings["model"], "images.model")
        settings["base_url"] = endpoint(settings["base_url"], "images.base_url")
        env_name(settings["api_key_env"])
        if "token_prices" in settings:
            prices = table(settings["token_prices"], {"in_per_mtok", "out_per_mtok", "image_in_per_mtok"},
                           {"in_per_mtok", "out_per_mtok"}, "images.token_prices")
            settings["token_prices"] = {key: number(price, "images.token_prices." + key)
                                        for key, price in prices.items()}
        options = settings["options"]
        if not isinstance(options, list) or not options:
            raise ConfigError("Image options must be a nonempty list")
        for option in options:
            if (not isinstance(option, dict) or "price_per_image" not in option
                    or not all(isinstance(key, str) for key in option)):
                raise ConfigError("Image options require price_per_image")
            number(option["price_per_image"], "images.price_per_image")
            if settings["protocol"] == "gemini_images":
                table(option, {"price_per_image", "aspect_ratio", "image_size"}, {"price_per_image"}, "images.options")
                for key in {"aspect_ratio", "image_size"} & option.keys():
                    string(option[key], "images.options." + key)
            elif {"model", "prompt", "n", "images", "response_format", "stream"} & option.keys():
                raise ConfigError("Reserved image option key")
        settings["reference_price"] = number(settings.get("reference_price", 0), "images.reference_price")
        settings["timeout_seconds"] = number(settings.get("timeout_seconds", 120), "images.timeout_seconds", positive=True)
        checked[name] = settings
    return {"models": checked, "references": {image_name(name): reference_path(path) for name, path in references.items()}}


def endpoint(value: Any, label: str) -> str:
    value = string(value, label)
    try:
        parsed = urlsplit(value)
        valid = parsed.hostname and (parsed.scheme == "https" or (
            parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1", "host.docker.internal"}))
        if not valid or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.port == 0:
            raise ValueError
    except ValueError:
        raise ConfigError(f"Invalid service URL: {label}") from None
    return value.rstrip("/")


def cdp_endpoint(value: Any, label: str) -> str:
    value = string(value, label)
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        if (not host or parsed.scheme not in {"http", "https", "ws", "wss"}
                or parsed.username is not None or parsed.password is not None
                or re.search(r"[\s\x00-\x1f\x7f\\?#]", value)
                or parsed.port == 0 or parsed.netloc.endswith(":")):
            raise ValueError
        if "[" in parsed.netloc:
            # urlsplit validates the address but can ignore text outside the brackets.
            if not re.fullmatch(r"\[[0-9a-fA-F:.]+\](?::[0-9]+)?", parsed.netloc):
                raise ValueError
        if parsed.scheme in {"http", "ws"}:
            if (host not in {"localhost", "127.0.0.1", "::1", "host.docker.internal"}
                    and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", host)):
                raise ValueError
        elif ":" not in host:
            domain = host.encode("idna").decode("ascii").removesuffix(".")
            if len(domain) > 253 or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
                                        for part in domain.split(".")):
                raise ValueError
    except ValueError:
        raise ConfigError(f"Invalid CDP URL: {label}") from None
    return value.rstrip("/")


def memory_root(value: Any) -> str:
    value = string(value, "root_uri")
    if not value.startswith("viking://") or not value.endswith("/") or ".." in value or "\\" in value:
        raise ConfigError("Invalid memory root_uri")
    parts = value[len("viking://"):-1].split("/")
    if any(not part or not re.fullmatch(r"[A-Za-z0-9_.-]+", part) for part in parts):
        raise ConfigError("Invalid memory root_uri")
    return value


def provider_config(value: Any) -> Json:
    value = dict(table(value, {"vendor", "protocol", "base_url", "model", "api_key_env", "prices",
                               "max_tokens", "timeout_seconds", "thinking"}, {"vendor"}, "provider"))
    vendor = string(value["vendor"], "vendor")
    if not re.fullmatch(r"[a-z][a-z0-9_-]*", vendor):
        raise ConfigError("Vendor must be a lowercase name")
    if "protocol" in value and (not isinstance(value["protocol"], str) or value["protocol"] not in PROTOCOLS):
        raise ConfigError("Unsupported provider protocol")
    value["max_tokens"] = integer(value.get("max_tokens", 1024), "max_tokens")
    value["timeout_seconds"] = number(value.get("timeout_seconds", 60), "timeout_seconds", positive=True)
    if "thinking" in value:
        thinking = table(value["thinking"], {"levels", "max_tokens"}, {"levels"}, "provider.thinking")
        levels = thinking["levels"]
        if (not isinstance(levels, list) or len(levels) < 2
                or any(not isinstance(level, str) or not re.fullmatch(r"[a-z]+", level) for level in levels)):
            raise ConfigError("Thinking levels must be a list of at least two lowercase names")
        if len(set(levels)) != len(levels):
            raise ConfigError("Thinking levels must differ")
        limits = table(thinking.get("max_tokens", {}), set(levels), set(), "provider.thinking.max_tokens")
        tokens = {level: integer(limits.get(level, value["max_tokens"]), "provider.thinking.max_tokens." + level)
                  for level in levels}
        if any(limit < value["max_tokens"] for limit in tokens.values()):
            raise ConfigError("Thinking max_tokens must not be smaller than provider.max_tokens")
        thinking = {"levels": list(levels), "max_tokens": tokens}
        value["thinking"] = thinking
    if vendor != "fake":
        table(value, set(value), {"base_url", "model", "api_key_env", "prices"}, "provider")
    if "base_url" in value:
        value["base_url"] = endpoint(value["base_url"], "base_url")
    if "model" in value:
        string(value["model"], "model")
    if "api_key_env" in value:
        env_name(value["api_key_env"])
    if "prices" in value:
        prices = dict(table(value["prices"], {"in_per_mtok", "out_per_mtok", "cached_per_mtok", "cache_write_per_mtok"},
                            {"in_per_mtok", "out_per_mtok"}, "provider.prices"))
        for key, price in prices.items():
            number(price, key)
        prices.setdefault("cached_per_mtok", prices["in_per_mtok"])
        prices.setdefault("cache_write_per_mtok", prices["in_per_mtok"])
        value["prices"] = prices
    return value


def memory_config(value: Any, *, ov_mode: bool = False) -> Json:
    if ov_mode:
        if isinstance(value, dict) and {"url", "root_uri", "api_key_env"} & value.keys():
            raise ConfigError("OV memory connection settings come from VESSEL_* environment variables")
        value = dict(table(value, {"kind", "timeout_seconds"}, set(), "memory"))
        if value.get("kind", "openviking") != "openviking":
            raise ConfigError("OV mode requires openviking memory")
        return {"kind": "openviking", "timeout_seconds": number(
            value.get("timeout_seconds", 30), "timeout_seconds", positive=True)}
    value = dict(table(value, {"kind", "url", "root_uri", "api_key_env", "timeout_seconds"}, {"kind"}, "memory"))
    if not isinstance(value["kind"], str) or value["kind"] not in {"local", "fake", "openviking"}:
        raise ConfigError("Unsupported memory kind")
    if value["kind"] == "openviking":
        table(value, set(value), {"url", "root_uri", "api_key_env"}, "memory")
    if "url" in value:
        value["url"] = endpoint(value["url"], "url")
    if "root_uri" in value:
        memory_root(value["root_uri"])
    if "api_key_env" in value:
        env_name(value["api_key_env"])
    value["timeout_seconds"] = number(value.get("timeout_seconds", 30), "timeout_seconds", positive=True)
    return value


_X_API_KEYS = {"client_id_env", "client_secret_env", "base_url", "authorize_url", "redirect_uri",
               "poll", "prices", "target_stop_hours", "chat_keys_env", "chat_key_version_env"}


def adapter_config(platform: str, value: Any) -> Json:
    if isinstance(value, dict) and value.get("kind") == "bilibili":
        value = dict(table(value, {"kind", "enabled", "max_requests_per_wake", "timeout_seconds"},
                           {"kind"}, "adapter.bilibili"))
        if platform != "bilibili":
            raise ConfigError("Bilibili adapter name must be bilibili")
        limit = integer(value.get("max_requests_per_wake", 60), "max_requests_per_wake")
        if limit > 200:
            raise ConfigError("Bilibili max_requests_per_wake must not exceed 200")
        value["max_requests_per_wake"] = limit
        value["timeout_seconds"] = number(value.get("timeout_seconds", 30), "timeout_seconds", positive=True)
        value.setdefault("enabled", True)
    elif isinstance(value, dict) and value.get("kind") == "telegram":
        value = dict(table(value, {"kind", "token_env", "enabled", "collect_minutes", "watch_minutes",
                                   "groups", "blocked_groups", "allow_bots"},
                           {"kind", "token_env"}, "adapter.telegram"))
        if platform != "telegram":
            raise ConfigError("Telegram adapter name must be telegram")
        env_name(value["token_env"])
        minutes = number(value.get("collect_minutes", 10), "collect_minutes", positive=True)
        if minutes > 720:
            raise ConfigError("Telegram collect_minutes must not exceed 720")
        value["collect_minutes"] = minutes
        value.setdefault("enabled", True)
        if "allow_bots" in value and type(value["allow_bots"]) is not bool:
            raise ConfigError("Telegram allow_bots must be boolean")
        for name in ("groups", "blocked_groups"):
            if name not in value or (name == "groups" and value[name] == "all"):
                continue
            identities = value[name]
            if (not isinstance(identities, list)
                    or any(not isinstance(item, str) or not re.fullmatch(r"-[1-9][0-9]*", item) for item in identities)
                    or len(set(identities)) != len(identities)):
                raise ConfigError(f"Telegram {name} must be distinct negative numeric ID strings")
        if isinstance(value.get("groups"), list) and set(value["groups"]) & set(value.get("blocked_groups", [])):
            raise ConfigError("Telegram groups and blocked_groups must not overlap")
    elif isinstance(value, dict) and value.get("kind") == "x" and value.get("mode") == "browser":
        value = dict(table(value, {"kind", "mode", "enabled", "account_id", "cdp_url", "max_operations_per_wake",
                                   "min_interval_seconds", "timeout_seconds", "pause_hours", "allow_writes",
                                   "browser_chat", "watch_minutes"} | _X_API_KEYS,
                           {"kind", "mode", "account_id", "cdp_url"}, "adapter.x"))
        if platform != "x":
            raise ConfigError("X adapter name must be x")
        if not isinstance(value["account_id"], str) or not re.fullmatch(r"[0-9]+", value["account_id"]):
            raise ConfigError("X account_id must be a quoted numeric ID")
        value["cdp_url"] = cdp_endpoint(value["cdp_url"], "cdp_url")
        if not isinstance(value.setdefault("allow_writes", True), bool):
            raise ConfigError("X allow_writes must be boolean")
        if not isinstance(value.setdefault("browser_chat", True), bool):
            raise ConfigError("X browser_chat must be boolean")
        limit = value.setdefault("max_operations_per_wake", None)
        if limit is not None and integer(limit, "max_operations_per_wake") > 100:
            raise ConfigError("X max_operations_per_wake must not exceed 100")
        for key, default, low, high in (("min_interval_seconds", 3, 1, 60), ("pause_hours", 2, 0.25, 168)):
            value[key] = number(value.get(key, default), key)
            if not low <= value[key] <= high:
                raise ConfigError(f"Invalid X browser range: {key}")
        value["timeout_seconds"] = number(value.get("timeout_seconds", 30), "timeout_seconds", positive=True)
        value.setdefault("enabled", True)
        if _X_API_KEYS.intersection(value):
            # Validate the fallback through the same API-only branch, without browser keys or mode.
            api_keys = _X_API_KEYS | {"kind", "account_id", "enabled", "timeout_seconds", "watch_minutes"}
            value.update(adapter_config(platform, {key: value[key] for key in api_keys if key in value}))
    elif isinstance(value, dict) and value.get("kind") == "x":
        from vessel.adapters.x.prices import DEFAULT_PRICES

        if value.get("mode", "api") != "api":
            raise ConfigError("X mode must be api or browser")
        value = dict(table(value, {"kind", "mode", "enabled", "account_id", "timeout_seconds", "watch_minutes"} | _X_API_KEYS,
                           {"kind", "account_id", "client_id_env", "client_secret_env"}, "adapter.x"))
        if platform != "x":
            raise ConfigError("X adapter name must be x")
        if not isinstance(value["account_id"], str) or not re.fullmatch(r"[0-9]+", value["account_id"]):
            raise ConfigError("X account_id must be a quoted numeric ID")
        for key in ("client_id_env", "client_secret_env"):
            env_name(value[key])
        if ("chat_keys_env" in value) != ("chat_key_version_env" in value):
            raise ConfigError("chat_keys_env and chat_key_version_env must be configured together")
        for key in ("chat_keys_env", "chat_key_version_env"):
            if key in value:
                env_name(value[key])
        for key, default in (("base_url", "https://api.x.com"), ("authorize_url", "https://x.com/i/oauth2/authorize")):
            value[key] = endpoint(value.get(key, default), key)
        redirect = string(value.get("redirect_uri", "http://127.0.0.1:8765/callback"), "redirect_uri")
        if not redirect.startswith(("http://", "https://")):
            raise ConfigError("Invalid redirect_uri")
        value["redirect_uri"] = redirect
        poll = dict(table(value.get("poll", {}), {"mention_page_size"}, set(), "adapter.x.poll"))
        for key, default, low, high in (("mention_page_size", 20, 5, 100),):
            size = integer(poll.get(key, default), key)
            if not low <= size <= high:
                raise ConfigError(f"Invalid poll range: {key}")
            poll[key] = size
        value["poll"] = poll
        overrides = table(value.get("prices", {}), set(DEFAULT_PRICES), set(), "adapter.x.prices")
        value["prices"] = {**DEFAULT_PRICES, **{key: number(price, key) for key, price in overrides.items()}}
        for key, default in (("target_stop_hours", 24), ("timeout_seconds", 30)):
            value[key] = number(value.get(key, default), key, positive=True)
        value.setdefault("enabled", True)
    else:
        value = _plugin(value, "adapter", {"kind", "enabled", "api_key_env", "client_id_env", "client_secret_env",
                                           "prices", "watch_minutes"}, {"fake"})
    if value["kind"] in {"telegram", "x"} or "watch_minutes" in value:
        watch_default = 10 if value["kind"] == "x" else 1
        minutes = number(value.get("watch_minutes", watch_default), "watch_minutes", positive=True)
        if minutes > 720:
            raise ConfigError("watch_minutes must not exceed 720")
        value["watch_minutes"] = minutes
    if not isinstance(value.get("enabled", True), bool):
        raise ConfigError("Adapter enabled must be boolean")
    return value


def load_config(instance_dir: Path | None = None, *, text: str | None = None,
                ov_mode: bool = False) -> InstanceConfig:
    try:
        if text is None:
            if instance_dir is None:
                raise ConfigError("Instance configuration is required")
            text = (instance_dir / "instance.yaml").read_text(encoding="utf-8")
        raw = yaml.load(text, Loader=UniqueLoader)
    except yaml.YAMLError:
        raise ConfigError("Invalid instance YAML") from None
    required = {"name", "timezone", "owner", "provider", "memory", "adapters", "budget", "heartbeat", "guards"}
    raw = table(raw, required | {"data_dir", "backoff", "owner_name", "self_documents", "dream", "images"}, required, "instance")
    name = string(raw["name"], "name")
    timezone = string(raw["timezone"], "timezone")
    try:
        ZoneInfo(timezone)
    except (ValueError, ZoneInfoNotFoundError):
        raise ConfigError("Unknown timezone") from None
    owner = table(raw["owner"], set(raw["owner"]) if isinstance(raw["owner"], dict) else set(), set(), "owner")
    for platform, identity in owner.items():
        if not re.fullmatch(r"[a-z][a-z0-9_]*", platform) or not isinstance(identity, str) or not re.fullmatch(r"[0-9]+", identity):
            raise ConfigError("Owner identities must be platform names and quoted numeric IDs")
    provider = provider_config(raw["provider"])
    memory = memory_config(raw["memory"], ov_mode=ov_mode)
    adapters = table(raw["adapters"], set(raw["adapters"]) if isinstance(raw["adapters"], dict) else set(), set(), "adapters")
    checked: dict[str, Json] = {}
    for platform, value in adapters.items():
        if not re.fullmatch(r"[a-z][a-z0-9_]*", platform):
            raise ConfigError("Invalid adapter name")
        checked[platform] = adapter_config(platform, value)
    budget = table(raw["budget"], {"usd_per_month"}, {"usd_per_month"}, "budget")
    usd_per_month = number(budget["usd_per_month"], "usd_per_month")
    hb_keys = set(HeartbeatConfig.__dataclass_fields__)
    heartbeat = dict(table(raw["heartbeat"], hb_keys, set(), "heartbeat"))
    for key in {"seen_retention_days"} & heartbeat.keys():
        integer(heartbeat[key], key)
    if "max_sleep_minutes" in heartbeat and integer(heartbeat["max_sleep_minutes"], "max_sleep_minutes") > 1440:
        raise ConfigError("max_sleep_minutes must be between 1 and 1440")
    if "minutes" in heartbeat:
        number(heartbeat["minutes"], "minutes", positive=True)
    if "jitter" in heartbeat and number(heartbeat["jitter"], "jitter") > 1:
        raise ConfigError("Jitter must be at most one")
    settlement = heartbeat.get("settlement_time", "04:30")
    if not isinstance(settlement, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", settlement):
        raise ConfigError("Invalid settlement time")
    backoff = dict(table(raw.get("backoff", {}), set(BackoffConfig.__dataclass_fields__), set(), "backoff"))
    for key, value in backoff.items():
        number(value, key, positive=True)
    if raw["guards"] != []:
        raise ConfigError("Configured guards must be empty; guards can only be injected programmatically")
    data_dir = string(raw.get("data_dir", "data"), "data_dir")
    owner_name = string(raw["owner_name"], "owner_name") if "owner_name" in raw else None
    self_documents = dict(DEFAULT_SELF_DOCUMENTS)
    for key, value in table(raw.get("self_documents", {}), set(DEFAULT_SELF_DOCUMENTS), set(), "self_documents").items():
        self_documents[key] = string(value, f"self_documents.{key}")
    return InstanceConfig(name, timezone, dict(owner), provider, memory, checked, usd_per_month,
                          HeartbeatConfig(**heartbeat), BackoffConfig(**backoff), (), data_dir,
                          owner_name, self_documents, dream_config(raw.get("dream", {})), images_config(raw.get("images", {})))

