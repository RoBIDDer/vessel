"""Anthropic Messages translation with signed thinking blocks preserved."""

from __future__ import annotations

from vessel.providers.base import BaseProvider, ProviderError, arguments, image_content, native
from vessel.types import ChatResult, Json, ToolCall, ToolSpec, Usage


class AnthropicMessagesProvider(BaseProvider):
    protocol = "anthropic_messages"
    keeps_images: bool = True

    def chat(self, messages: list[Json], tools: list[ToolSpec], max_tokens: int, *,
             thinking: str | None = None) -> ChatResult:
        if thinking is not None:
            raise ValueError("Thinking is unsupported for this provider protocol")
        translated: list[Json] = []
        previous_tool = False
        for message in messages:
            role = message["role"]
            if role == "tool":
                block = {"type": "tool_result", "tool_use_id": message["tool_call_id"], "content": message["content"]}
                if previous_tool:
                    translated[-1]["content"].append(block)
                else:
                    translated.append({"role": "user", "content": [block]})
            elif role == "user":
                blocks = image_content(message["content"], self.protocol)
                if translated and translated[-1]["role"] == "user" and isinstance(blocks, list):
                    previous = translated[-1]["content"]
                    if isinstance(previous, str):
                        translated[-1]["content"] = [{"type": "text", "text": previous}]
                    translated[-1]["content"].extend(blocks)
                else:
                    translated.append({"role": "user", "content": blocks})
            elif role == "assistant":
                saved = native(message, self.protocol)
                if isinstance(saved, list):
                    blocks = saved
                else:
                    blocks = [{"type": "text", "text": message["content"]}] if message["content"] else []
                    blocks += [{"type": "tool_use", "id": call["id"], "name": call["name"],
                                "input": call["arguments"] if isinstance(call["arguments"], dict) else {}}
                               for call in message.get("tool_calls", [])]
                translated.append({"role": "assistant", "content": blocks})
            previous_tool = role == "tool"
        body = {"model": self.model, "max_tokens": max_tokens, "system": [{"type": "text",
                "text": messages[0]["content"], "cache_control": {"type": "ephemeral"}}], "messages": translated,
                "cache_control": {"type": "ephemeral"}}
        if tools:
            body["tools"] = [{"name": tool.name, "description": tool.description,
                              "input_schema": tool.parameters} for tool in tools]
        data = self.request("/messages", body, {"x-api-key": self.api_key, "anthropic-version": "2023-06-01"})
        try:
            blocks = data["content"]
            text = "".join(block["text"] for block in blocks if block["type"] == "text")
            calls = tuple(ToolCall(block["id"], block["name"], arguments(block["input"]))
                          for block in blocks if block["type"] == "tool_use")
            raw = data.get("usage")
            values = raw or {}
            usage = Usage(values.get("input_tokens", 0), values.get("output_tokens", 0),
                          values.get("cache_read_input_tokens", 0),
                          (values.get("output_tokens_details") or {}).get("thinking_tokens") or 0,
                          values.get("cache_creation_input_tokens", 0))
            cost, source = self.cost(raw, usage)
            return ChatResult(text, calls, usage, cost, source, {"protocol": self.protocol, "data": blocks})
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            raise ProviderError("unknown") from None
