"""Conservative reservations, usage billing and sanitized provider errors."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
import math
from typing import Literal

from vessel.http import Transport, TransportError, UrllibTransport
from vessel.types import Json, ProviderError, ToolSpec, Usage


def arguments(value: object) -> Json | str:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
            if isinstance(decoded, dict):
                return decoded
        except ValueError:
            pass
        return value
    return json.dumps(value, ensure_ascii=False)


def argument_text(value: Json | str) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def native(message: Json, protocol: str) -> object:
    state = message.get("provider_state")
    return state.get("data") if isinstance(state, dict) and state.get("protocol") == protocol else None


def image_content(content: str | list[Json], protocol: str) -> str | list[Json]:
    if isinstance(content, str):
        return [{"text": content}] if protocol == "gemini" else content
    result: list[Json] = []
    for part in content:
        if part["type"] == "text":
            result.append({"text": part["text"]} if protocol == "gemini" else
                          {"type": "input_text" if protocol == "openai_responses" else "text", "text": part["text"]})
            continue
        mime, data = part["mime"], part["data"]
        url = f"data:{mime};base64,{data}"
        if protocol == "openai_responses":
            result.append({"type": "input_image", "image_url": url})
        elif protocol == "openai_chat":
            result.append({"type": "image_url", "image_url": {"url": url}})
        elif protocol == "anthropic_messages":
            result.append({"type": "image", "source": {"type": "base64", "media_type": mime, "data": data}})
        elif protocol == "gemini":
            result.append({"inline_data": {"mime_type": mime, "data": data}})
    return result


def retry_until(value: str | None) -> datetime:
    now = datetime.now(timezone.utc)
    if value:
        try:
            seconds = float(value)
            if not math.isfinite(seconds) or seconds < 0:
                raise ValueError
            return now + timedelta(seconds=min(seconds, 24 * 60 * 60))
        except (ValueError, OverflowError):
            try:
                date = parsedate_to_datetime(value)
                if date.tzinfo is not None:
                    return min(date, now + timedelta(hours=24))
            except (TypeError, ValueError, OverflowError):
                pass
    return now + timedelta(minutes=30)


class BaseProvider:
    protocol: str

    def __init__(self, config: Json, api_key: str, transport: Transport | None = None) -> None:
        self.config = config
        self.api_key = api_key
        self.transport = transport if transport is not None else UrllibTransport()
        self.base_url = config["base_url"].rstrip("/")
        self.model = config["model"]
        self.prices = config["prices"]

    def estimate_max_cost(self, messages: list[Json], tools: list[ToolSpec], max_tokens: int) -> float:
        estimated: list[Json] = []
        images = 0
        for message in messages:
            item = dict(message)
            if isinstance(item.get("content"), list):
                images += sum(part.get("type") == "image" for part in item["content"])
                item["content"] = [part for part in item["content"] if part.get("type") != "image"]
            estimated.append(item)
        tokens_in = images * 2000 + len(json.dumps({"messages": estimated, "tools": [asdict(tool) for tool in tools]},
                                   ensure_ascii=False).encode("utf-8")) + 64 * (1 + len(messages) + len(tools))
        return (tokens_in * self.prices["in_per_mtok"] + max_tokens * self.prices["out_per_mtok"]) / 1e6

    def request(self, path: str, body: Json, headers: dict[str, str] | None = None) -> Json:
        headers = {"Authorization": f"Bearer {self.api_key}"} if headers is None else headers
        headers = {**headers, "Content-Type": "application/json"}
        try:
            response = self.transport.request("POST", self.base_url + path, headers,
                                              json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                              self.config.get("timeout_seconds", 60))
        except TransportError:
            raise ProviderError("unknown") from None
        if response.status == 429:
            raise ProviderError("rate_limited", retry_until(response.headers.get("retry-after")))
        if response.status in {401, 402, 403}:
            raise ProviderError("auth")
        if response.status >= 300:
            raise ProviderError("rejected")
        try:
            data = json.loads(response.body)
            if not isinstance(data, dict):
                raise ValueError
            return data
        except (ValueError, UnicodeError):
            raise ProviderError("unknown") from None

    def cost(self, raw: Json | None, usage: Usage) -> tuple[float | None, Literal["vendor", "tokens", "unknown"]]:
        if raw is None:
            return None, "unknown"
        for key, divisor in (("cost_in_usd_ticks", 1e10), ("cost", 1)):
            value = raw.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0:
                return value / divisor, "vendor"
        token_keys = {"prompt_tokens", "completion_tokens", "input_tokens", "output_tokens",
                      "cache_read_input_tokens", "cache_creation_input_tokens", "promptTokenCount",
                      "candidatesTokenCount", "thoughtsTokenCount", "cachedContentTokenCount"}
        if not token_keys.intersection(raw):
            return None, "unknown"
        price = self.prices
        total = (usage.input_tokens * price["in_per_mtok"] + usage.output_tokens * price["out_per_mtok"]
                 + usage.cached_tokens * price.get("cached_per_mtok", price["in_per_mtok"])
                 + usage.cache_write_tokens * price.get("cache_write_per_mtok", price["in_per_mtok"]))
        return total / 1e6, "tokens"
