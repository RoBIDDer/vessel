"""xAI image generations and edits through the replaceable HTTP transport."""

from __future__ import annotations

import base64

from vessel.images.common import BaseImageProvider, first_image, image_mime, reported_cost
from vessel.types import ImageData, ImageResult, Json


class XaiImageProvider(BaseImageProvider):
    def generate(self, prompt: str, references: list[ImageData], option: Json) -> ImageResult:
        body = {key: value for key, value in option.items() if key != "price_per_image"}
        body.update({"model": self.config["model"], "prompt": prompt, "n": 1, "response_format": "b64_json"})
        if references:
            body["images"] = [{"url": f"data:{item.mime};base64,{base64.b64encode(item.data).decode('ascii')}"}
                              for item in references]
        result = self.request("/images/edits" if references else "/images/generations", body)
        first = first_image(result)
        return self.image(first.get("b64_json"), first.get("mime_type"), self.cost(result, "xai_images"))
