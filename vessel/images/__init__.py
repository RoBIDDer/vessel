"""Image provider selection; credentials are resolved only from the environment."""

from __future__ import annotations

import os
from collections.abc import Mapping

from vessel.config import ConfigError, env_name
from vessel.http import Transport
from vessel.interfaces import ImageProvider
from vessel.images.xai import XaiImageProvider
from vessel.images.openai import OpenAIImageProvider
from vessel.images.gemini import GeminiImageProvider
from vessel.types import Json


def build_image_provider(name: str, config: Json, env: Mapping[str, str] | None = None,
                         *, transport: Transport | None = None) -> ImageProvider:
    providers = {"xai_images": XaiImageProvider, "openai_images": OpenAIImageProvider,
                 "gemini_images": GeminiImageProvider}
    protocol = config.get("protocol")
    if not isinstance(protocol, str) or protocol not in providers:
        raise ConfigError("Unsupported image provider protocol")
    variable = env_name(config.get("api_key_env"))
    key = (os.environ if env is None else env).get(variable)
    if not key:
        raise ConfigError(f"Required secret environment variable is missing: {variable}")
    return providers[protocol](config, key, transport)
