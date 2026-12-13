"""Gemini native content translation and thought signature replay."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote
from uuid import uuid4

from vessel.providers.base import BaseProvider, ProviderError, arguments, image_content, native
from vessel.types import ChatResult, Json, ToolCall, ToolSpec, Usage


def schema(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: schema(item) for key, item in value.items() if key != "additionalProperties"}
    if isinstance(value, list):
        return [schema(item) for item in value]
    return value


class GeminiProvider(BaseProvider):
    protocol = "gemini"

    def chat(self, messages: list[Json], tools: list[ToolSpec], max_tokens: int, *,
             thinking: str | None = None) -> ChatResult:
        contents: list[Json] = []
        original_ids: dict[str, str] = {}
        previous_tool = False
        for message in messages:
            role = message["role"]
            if role == "tool":
                response = {"name": message["name"], "response": {"result": message["content"]}}
                if message["tool_call_id"] in original_ids:
                    response["id"] = original_ids[message["tool_call_id"]]
                block = {"functionResponse": response}
                if previous_tool:
                    contents[-1]["parts"].append(block)
                else:
                    contents.append({"role": "user", "parts": [block]})
            elif role == "user":
                parts = image_content(message["content"], self.protocol)
                if contents and contents[-1]["role"] == "user" and isinstance(message["content"], list):
                    contents[-1]["parts"].extend(parts)
                else:
                    contents.append({"role": "user", "parts": parts})
            elif role == "assistant":
                saved = native(message, self.protocol)
                if isinstance(saved, list):
                    parts = saved
                    calls = message.get("tool_calls", [])
                    native_calls = [part["functionCall"] for part in parts if "functionCall" in part]
                    for call, raw in zip(calls, native_calls):
                        if "id" in raw:
                            original_ids[call["id"]] = raw["id"]
                else:
                    parts = [{"text": message["content"]}] if message["content"] else []
                    for call in message.get("tool_calls", []):
                        item = {"name": call["name"], "args": call["arguments"] if isinstance(call["arguments"], dict) else {}}
                        parts.append({"functionCall": item})
                contents.append({"role": "model", "parts": parts})
            previous_tool = role == "tool"
        body = {"systemInstruction": {"parts": [{"text": messages[0]["content"]}]}, "contents": contents,
                "generationConfig": {"maxOutputTokens": max_tokens}}
        if thinking is not None:
            body["generationConfig"]["thinkingConfig"] = {"thinkingLevel": thinking}
        if tools:
            body["tools"] = [{"functionDeclarations": [{"name": tool.name, "description": tool.description,
                                                        "parameters": schema(tool.parameters)} for tool in tools]}]
        data = self.request(f"/models/{quote(self.model, safe='')}:generateContent", body, {"x-goog-api-key": self.api_key})
        try:
            parts = data["candidates"][0]["content"]["parts"]
            text = "".join(part["text"] for part in parts if "text" in part and not part.get("thought", False))
            native_calls = [part["functionCall"] for part in parts if "functionCall" in part]
            calls = tuple(ToolCall(call.get("id") or f"gemini-{uuid4().hex}", call["name"], arguments(call.get("args", {})))
                          for call in native_calls)
            raw = data.get("usageMetadata")
            values = raw or {}
            cached = values.get("cachedContentTokenCount", 0)
            thoughts = values.get("thoughtsTokenCount", 0)
            usage = Usage(max(0, values.get("promptTokenCount", 0) - cached),
                          values.get("candidatesTokenCount", 0) + thoughts, cached, thoughts)
            cost, source = self.cost(raw, usage)
            return ChatResult(text, calls, usage, cost, source, {"protocol": self.protocol, "data": parts})
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            raise ProviderError("unknown") from None
