"""Image placeholders shared by transient model context and durable records."""

from __future__ import annotations

from copy import deepcopy
import re

from vessel.types import Json

DRAWING_LABEL = re.compile(r"\[Drawing ([dc][0-9]{4,})(?:\s|\])")
INCOMING_LABEL = re.compile(r"\[Image x[0-9]+\](?: \(preview frame of (?:a video|an animated GIF)\))?\Z")


def durable_text(text: str, *, references: bool = False) -> str:
    text = re.sub(r"\[(?:image|Image) x[0-9]+\](?: \(preview frame of (?:a video|an animated GIF)\))?", "[image]", text)
    # Tool JSON may also contain session-only references in ref/images fields.
    return re.sub(r'"x[0-9]+"', '"[image]"', text) if references else text


def image_placeholders(content: str | list[Json], *, shown: bool = False) -> str | list[Json]:
    if isinstance(content, str):
        return content
    labels = [match[1] for part in content if part.get("type") == "text"
              if (match := DRAWING_LABEL.search(part.get("text", "")))]
    identity: str | None = labels[0] if len(labels) == 1 else None
    result: list[Json] = []
    for part in content:
        if part.get("type") == "text":
            match = DRAWING_LABEL.search(part.get("text", ""))
            if match:
                identity = match[1]
            elif INCOMING_LABEL.fullmatch(part.get("text", "")):
                identity = None
            result.append(deepcopy(part))
        elif part.get("type") == "image":
            label = "image" + (f" {identity}" if identity else "") + (" shown" if shown else "")
            result.append({"type": "text", "text": f"[{label}]"})
    return result


def content_text(content: str | list[Json]) -> str:
    clean = image_placeholders(content)
    if isinstance(clean, str):
        return durable_text(clean)
    # Stored contexts also normalize an image already marked as shown.
    text = "\n".join(re.sub(r"\[image(?: ([dc][0-9]{4,}))? shown\]",
                           lambda match: "[image" + (f" {match[1]}" if match[1] else "") + "]", part["text"])
                     for part in clean if not INCOMING_LABEL.fullmatch(part["text"]))
    return durable_text(text)


def retire_images(messages: list[Json]) -> None:
    for message in messages:
        if isinstance(message.get("content"), list):
            message["content"] = image_placeholders(message["content"], shown=True)
