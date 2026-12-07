"""OpenAI JSON image generations and reference image edits."""

from __future__ import annotations

import base64

from vessel.images.common import BaseImageProvider, first_image
from vessel.types import ImageData, ImageResult, Json


class OpenAIImageProvider(BaseImageProvider):
    def generate(self, prompt: str, references: list[ImageData], option: Json) -> ImageResult:
        body = {key: value for key, value in option.items() if key != "price_per_image"}
        body.update({"model": self.config["model"], "prompt": prompt, "n": 1})
        if references:
            body["images"] = [{"image_url": f"data:{item.mime};base64,{base64.b64encode(item.data).decode('ascii')}"}
                              for item in references]
        result = self.request("/images/edits" if references else "/images/generations", body)
        first = first_image(result)
        output_format = result.get("output_format")
        mime = {"png": "image/png", "jpeg": "image/jpeg", "jpg": "image/jpeg", "webp": "image/webp"}.get(
            output_format if isinstance(output_format, str) else "")
        return self.image(first.get("b64_json"), mime, self.cost(result, "openai_images"))
