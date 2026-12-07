"""Explicit protocol selection without runtime fallback."""

from __future__ import annotations

from vessel.config import resolve_secret
from vessel.http import Transport
from vessel.interfaces import Provider
from vessel.types import Json

VENDOR_PROTOCOLS = {"openai": "openai_responses", "xai": "openai_responses",
                    "anthropic": "anthropic_messages", "google": "gemini"}


def build_provider(config: Json, transport: Transport | None = None) -> Provider:
    from vessel.fakes import FakeProvider
    from vessel.providers.anthropic_messages import AnthropicMessagesProvider
    from vessel.providers.gemini import GeminiProvider
    from vessel.providers.openai_chat import OpenAIChatProvider
    from vessel.providers.openai_responses import OpenAIResponsesProvider

    if config["vendor"] == "fake":
        return FakeProvider()
    protocol = config.get("protocol", VENDOR_PROTOCOLS.get(config["vendor"], "openai_chat"))
    implementation = {"openai_chat": OpenAIChatProvider, "openai_responses": OpenAIResponsesProvider,
                      "anthropic_messages": AnthropicMessagesProvider, "gemini": GeminiProvider}[protocol]
    return implementation(config, resolve_secret(config["api_key_env"]), transport)
