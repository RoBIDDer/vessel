"""Incoming media references live only for one provider session."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass

from vessel.types import FetchedImage, Json


def media_text(text: str, media: Json) -> str:
    refs = media.get("image_refs")
    if refs is not None:
        return text + "".join(f" [image {ref}]" for ref in refs)
    return text + " [image]" * len(media.get("media", []))


@dataclass
class IncomingImage:
    source: Json
    viewed: FetchedImage | None = None


class IncomingImages:
    def __init__(self) -> None:
        self.items: dict[str, IncomingImage] = {}
        self.identities: dict[tuple[str, ...], str] = {}

    def register(self, source: Json) -> str:
        if source["kind"] == "x_post":
            identity = ("x_post", source["post_id"], source["media_key"])
        elif source["kind"] == "x_chat":
            attachment = (("browser", str(source["index"])) if source.get("source") == "browser"
                          else ("api", source["media_hash_key"]))
            identity = ("x_chat", source["conversation_id"], source["event_id"], *attachment)
        elif source["kind"] == "telegram_photo":
            identity = ("telegram_photo", source["conversation_id"], source["event_id"], source["file_id"])
        elif source["kind"] == "bilibili_cover":
            identity = ("bilibili_cover", source["bvid"])
        else:
            raise ValueError("Unsupported image source")
        if identity not in self.identities:
            ref = f"x{len(self.items) + 1}"
            self.identities[identity] = ref
            self.items[ref] = IncomingImage(deepcopy(source))
        return self.identities[identity]

    def attach(self, payload: Json) -> Json:
        prepared = deepcopy(payload)

        def attach_cover(item: Json) -> None:
            if isinstance(item.get("cover_media"), dict):
                ref = self.register(item.pop("cover_media"))
                item.update(cover_ref=ref, cover=f"[image {ref}]")

        attach_cover(prepared)
        if isinstance(prepared.get("videos"), list):
            for video in prepared["videos"]:
                if isinstance(video, dict):
                    attach_cover(video)
        return prepared

    def events(self, events: list[Json]) -> list[Json]:
        prepared = deepcopy(events)
        # All new messages precede every context attachment in reference order.
        for event in prepared:
            raw = event.setdefault("raw", {})
            refs = []
            for source in raw.get("media", []):
                if source["kind"] == "x_chat":
                    source = {**source, "encoded_event": raw.get("encoded_event", ""), "author_id": event["author_id"]}
                elif source["kind"] == "telegram_photo":
                    source = {**source, "author_id": event["author_id"]}
                refs.append(self.register(source))
            raw["image_refs"] = refs
        for event in prepared:
            for context in event["raw"].get("context", []):
                context["image_refs"] = [self.register(source) for source in context.get("media", [])]
        return prepared

    def posts(self, posts: list[Json]) -> list[Json]:
        prepared = deepcopy(posts)
        for post in prepared:
            if "media" not in post:
                continue
            refs = [self.register(source) for source in post.pop("media")]
            post["images"] = refs
            post["text"] = media_text(post["text"], {"image_refs": refs})
        return prepared
