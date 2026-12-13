"""OpenAI-compatible chat completions translation."""

from __future__ import annotations

from vessel.providers.base import BaseProvider, ProviderError, argument_text, arguments, image_content, native
from vessel.types import ChatResult, Json, ToolCall, ToolSpec, Usage


class OpenAIChatProvider(BaseProvider):
    protocol = "openai_chat"

    def chat(self, messages: list[Json], tools: list[ToolSpec], max_tokens: int, *,
             thinking: str | None = None) -> ChatResult:
        if thinking is not None:
            raise ValueError("Thinking is unsupported for this provider protocol")
        translated: list[Json] = []
        for message in messages:
            role = message["role"]
            item = {"role": role, "content": message["content"]}
            if role == "user":
                item["content"] = image_content(message["content"], self.protocol)
            if role == "assistant":
                item["content"] = message["content"] or None
                saved = native(message, self.protocol)
                if isinstance(saved, dict) and isinstance(saved.get("reasoning_content"), str):
                    item["reasoning_content"] = saved["reasoning_content"]
                if message.get("tool_calls"):
                    item["tool_calls"] = [{"id": call["id"], "type": "function", "function": {
                        "name": call["name"], "arguments": argument_text(call["arguments"])}}
                        for call in message["tool_calls"]]
            elif role == "tool":
                item["tool_call_id"] = message["tool_call_id"]
            translated.append(item)
        body = {"model": self.model, "messages": translated, "max_tokens": max_tokens}
        if tools:
            body["tools"] = [{"type": "function", "function": {"name": tool.name,
                              "description": tool.description, "parameters": tool.parameters}} for tool in tools]
        data = self.request("/chat/completions", body)
        try:
            message = data["choices"][0]["message"]
            calls = tuple(ToolCall(call["id"], call["function"]["name"], arguments(call["function"]["arguments"]))
                          for call in message.get("tool_calls", []))
            raw = data.get("usage")
            values = raw or {}
            details = values.get("prompt_tokens_details") or {}
            cached = details.get("cached_tokens")
            if cached is None:
                cached = values.get("prompt_cache_hit_tokens") or 0
            cache_write = details.get("cache_write_tokens") or 0
            usage = Usage(max(0, (values.get("prompt_tokens") or 0) - cached - cache_write),
                          values.get("completion_tokens") or 0, cached,
                          (values.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0,
                          cache_write)
            cost, source = self.cost(raw, usage)
            state = ({"protocol": self.protocol, "data": {"reasoning_content": message["reasoning_content"]}}
                     if isinstance(message.get("reasoning_content"), str) else None)
            return ChatResult(message.get("content") or "", calls, usage, cost, source, state)
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            raise ProviderError("unknown") from None
