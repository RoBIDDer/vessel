"""Gemini generateContent image generation with inline reference data."""

from __future__ import annotations

import base64
from urllib.parse import quote

from vessel.images.common import BaseImageProvider, NO_IMAGE
from vessel.types import ImageData, ImageResult, Json


class GeminiImageProvider(BaseImageProvider):
    def generate(self, prompt: str, references: list[ImageData], option: Json) -> ImageResult:
        parts: list[Json] = [{"text": prompt}]
        parts.extend({"inline_data": {"mime_type": item.mime, "data": base64.b64encode(item.data).decode("ascii")}}
                     for item in references)
        generation: Json = {"responseModalities": ["TEXT", "IMAGE"]}
        image_config = {destination: option[source] for source, destination in (
            ("aspect_ratio", "aspectRatio"), ("image_size", "imageSize")) if source in option}
        if image_config:
            generation["imageConfig"] = image_config
        result = self.request(f"/models/{quote(self.config['model'], safe='')}:generateContent",
                              {"contents": [{"role": "user", "parts": parts}], "generationConfig": generation},
                              {"x-goog-api-key": self.api_key})
        cost = self.cost(result, "gemini_images")
        candidates = result.get("candidates")
        first = candidates[0] if isinstance(candidates, list) and candidates and isinstance(candidates[0], dict) else {}
        content = first.get("content")
        output = content.get("parts", []) if isinstance(content, dict) else []
        says: str | None = None
        if isinstance(output, list):
            for part in output:
                if not isinstance(part, dict):
                    continue
                if says is None and isinstance(part.get("text"), str):
                    says = part["text"]
                for key in ("inlineData", "inline_data"):
                    inline = part.get(key)
                    if isinstance(inline, dict) and inline.get("data"):
                        return self.image(inline["data"], inline.get("mimeType") or inline.get("mime_type"), cost)
        return self.image(None, None, cost, says if says is not None else NO_IMAGE)
