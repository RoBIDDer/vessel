"""Stateless Responses requests with opaque reasoning item replay."""

from __future__ import annotations

from vessel.providers.base import BaseProvider, ProviderError, argument_text, arguments, image_content, native
from vessel.types import ChatResult, Json, ToolCall, ToolSpec, Usage


class OpenAIResponsesProvider(BaseProvider):
    protocol = "openai_responses"

    def chat(self, messages: list[Json], tools: list[ToolSpec], max_tokens: int, *,
             thinking: str | None = None) -> ChatResult:
        inputs: list[Json] = []
        for message in messages:
            role = message["role"]
            if role == "user":
                inputs.append({"role": "user", "content": image_content(message["content"], self.protocol)})
            elif role == "assistant":
                saved = native(message, self.protocol)
                if isinstance(saved, list):
                    inputs.extend(saved)
                else:
                    if message["content"]:
                        inputs.append({"role": "assistant", "content": message["content"]})
                    inputs.extend({"type": "function_call", "call_id": call["id"], "name": call["name"],
                                   "arguments": argument_text(call["arguments"])} for call in message.get("tool_calls", []))
            elif role == "tool":
                inputs.append({"type": "function_call_output", "call_id": message["tool_call_id"],
                               "output": message["content"]})
        body = {"model": self.model, "instructions": messages[0]["content"], "input": inputs,
                "max_output_tokens": max_tokens, "store": False, "include": ["reasoning.encrypted_content"]}
        if thinking is not None:
            body["reasoning"] = {"effort": thinking}
        if tools:
            body["tools"] = [{"type": "function", "name": tool.name, "description": tool.description,
                              "parameters": tool.parameters} for tool in tools]
        data = self.request("/responses", body)
        try:
            output = data["output"]
            text = "".join(part["text"] for item in output if item["type"] == "message"
                           for part in item["content"] if part["type"] == "output_text")
            calls = tuple(ToolCall(item["call_id"], item["name"], arguments(item["arguments"]))
                          for item in output if item["type"] == "function_call")
            raw = data.get("usage")
            values = raw or {}
            details = values.get("input_tokens_details") or {}
            cached = details.get("cached_tokens") or 0
            cache_write = details.get("cache_write_tokens") or 0
            usage = Usage(max(0, (values.get("input_tokens") or 0) - cached - cache_write),
                          values.get("output_tokens") or 0, cached,
                          (values.get("output_tokens_details") or {}).get("reasoning_tokens") or 0,
                          cache_write)
            cost, source = self.cost(raw, usage)
            return ChatResult(text, calls, usage, cost, source, {"protocol": self.protocol, "data": output})
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            raise ProviderError("unknown") from None
