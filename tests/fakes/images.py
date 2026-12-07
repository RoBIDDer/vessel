"""Synthetic images and deterministic image generation without sockets."""

from __future__ import annotations

from copy import deepcopy
from typing import Callable

from vessel.types import ImageData, ImageResult, Json

PNG = b"\x89PNG\r\n\x1a\nfictional-image-bytes"
KEY = "fictional-image-key-marker"


def settings(**overrides: object) -> Json:
    return {"vendor": "xai", "protocol": "xai_images", "base_url": "https://images.example.invalid/v1",
            "model": "example-image-model", "api_key_env": "EXAMPLE_IMAGE_KEY",
            "options": [{"quality": "low", "price_per_image": 0.02}], "reference_price": 0.01, **overrides}


class FakeImageProvider:
    def __init__(self, result: ImageResult | Exception | None = None, *, before_generate: Callable[[], None] | None = None) -> None:
        self.result = result if result is not None else ImageResult(PNG, "image/png", 0.025)
        self.before_generate = before_generate
        self.calls: list[tuple[str, list[ImageData], Json]] = []

    def estimate(self, references: int, option: Json) -> float:
        return option["price_per_image"] + references * 0.01

    def generate(self, prompt: str, references: list[ImageData], option: Json) -> ImageResult:
        self.calls.append((prompt, deepcopy(references), deepcopy(option)))
        if self.before_generate:
            self.before_generate()
        if isinstance(self.result, Exception):
            raise self.result
        return self.result
