"""Private local drawing index, binary cache and confined reference images."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone, tzinfo
import json
import logging
import os
from pathlib import Path
import re
import tempfile
from typing import Callable

from vessel.config import image_name, reference_path
from vessel.core.state import private_mode, write_json
from vessel.images.xai import image_mime
from vessel.types import ImageData, Json, aware

DRAWING_ID = re.compile(r"[dc][0-9]{4,}\Z")
EXTENSIONS = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}
Download = Callable[[str], tuple[bytes, str]]
log = logging.getLogger(__name__)


def drawing_name(value: str) -> str:
    image_name(value)
    if DRAWING_ID.fullmatch(value):
        raise ValueError("Drawing names cannot look like IDs")
    return value


def card_field(value: object) -> str:
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 300:
        raise ValueError("Card fields must contain 1-300 characters")
    return " ".join(value.strip().splitlines())


def card_description(item: Json, shows: object = None, use_when: object = None) -> Json:
    previous = item.get("card") or {}
    return {"shows": card_field(previous.get("shows") if shows is None else shows),
            "use_when": card_field(previous.get("use_when") if use_when is None else use_when),
            "notes": deepcopy(previous.get("notes", []))[-5:]}


def atomic_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temp_path = Path(temporary)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        private_mode(temp_path)
        os.replace(temp_path, path)
        private_mode(path)
    finally:
        temp_path.unlink(missing_ok=True)


class DrawingStore:
    def __init__(self, data_dir: Path, download: Download | None = None,
                 *, load_index: Callable[[], str | None] | None = None,
                 clock: Callable[[], datetime] | None = None, zone: tzinfo = timezone.utc,
                 read_only: bool = False) -> None:
        self.directory = data_dir / "media" / "drawings"
        self.path = data_dir / "media" / "drawings.json"
        self.cards = data_dir / "media" / "cards"
        self.zone = zone
        self.download = download
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.data: Json = {"next": 1, "items": []}
        self._uploaded_index: str | None = None
        if self.path.exists():
            self.data = self._validate(json.loads(self.path.read_text(encoding="utf-8")))
        elif load_index is not None:
            try:
                text = load_index()
                restored = self._validate(json.loads(text)) if text is not None else None
            except Exception:
                log.info("action=drawing_index_restore_failed")
                restored = None
            if restored is not None:
                self.data = restored
                self._save()
                self._uploaded_index = text
        if not read_only:
            for item in self.stickers():
                path = self.card_path(item["id"])
                if not path.exists():
                    atomic_bytes(path, self.card_text(item["id"]).encode("utf-8"))

    @staticmethod
    def _validate(data: Json) -> Json:
        if (not isinstance(data, dict) or type(data.get("next")) is not int or data["next"] < 1
                or not isinstance(data.get("items"), list)):
            raise ValueError("Invalid drawing index")
        ids: set[str] = set()
        for item in data["items"]:
            if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
                    or not DRAWING_ID.fullmatch(item["id"]) or item["id"] in ids or item.get("mime") not in EXTENSIONS):
                raise ValueError("Invalid drawing index")
            ids.add(item["id"])
        for prefix, key in (("d", "next"), ("c", "next_collected")):
            if key in data or any(identity.startswith(prefix) for identity in ids):
                if type(data.get(key, 1)) is not int or data.get(key, 1) < 1:
                    raise ValueError("Invalid drawing sequence")
                data[key] = max(data.get(key, 1), max((int(identity[1:]) + 1 for identity in ids if identity.startswith(prefix)), default=1))
        deletions = data.get("card_deletions", [])
        if not isinstance(deletions, list) or any(not isinstance(item, str) or not DRAWING_ID.fullmatch(item) for item in deletions):
            raise ValueError("Invalid card deletion queue")
        return data

    def _save(self) -> None:
        write_json(self.path, self.data)

    def index_for_upload(self) -> str | None:
        if not self.path.exists():
            return None
        text = self.path.read_text(encoding="utf-8")
        return text if text != self._uploaded_index else None

    def mark_index_uploaded(self, text: str) -> None:
        self._uploaded_index = text

    def _item(self, id_or_name: str) -> Json:
        if not isinstance(id_or_name, str):
            raise KeyError("Unknown drawing")
        for item in self.data["items"]:
            if item["id"] == id_or_name or item.get("name") == id_or_name:
                return item
        raise KeyError("Unknown drawing")

    def resolve(self, id_or_name: str) -> Json:
        return deepcopy(self._item(id_or_name))

    def file(self, id_or_name: str) -> Path:
        item = self._item(id_or_name)
        return self.directory / (item["id"] + EXTENSIONS[item["mime"]])

    def add(self, data: bytes, mime: str, meta: Json) -> Json:
        return self._add(data, mime, meta, "d")

    def collect(self, data: bytes, mime: str, source: Json) -> Json:
        if source.get("kind") not in {"x_post", "x_chat", "telegram_photo", "bilibili_cover"}:
            raise ValueError("Invalid collected image source")
        if source["kind"] == "bilibili_cover" and not re.fullmatch(r"BV[0-9A-Za-z]{10}", source.get("bvid", "")):
            raise ValueError("Invalid Bilibili cover ID")
        return self._add(data, mime, {"source": source}, "c")

    def _add(self, data: bytes, mime: str, meta: Json, prefix: str) -> Json:
        if not data or mime not in EXTENSIONS:
            raise ValueError("Unsupported or empty image")
        name = meta.get("name")
        if name is not None:
            drawing_name(name)
        sequence_key = "next" if prefix == "d" else "next_collected"
        sequence = self.data.get(sequence_key, 1)
        # Do not reuse an orphan's ID after a crash between binary and index writes.
        while any((self.directory / (f"{prefix}{sequence:04d}" + suffix)).exists() for suffix in EXTENSIONS.values()):
            sequence += 1
        item = {key: deepcopy(meta.get(key)) for key in ("prompt", "model", "option", "references", "cost_usd")}
        item.update({"id": f"{prefix}{sequence:04d}", "name": name, "mime": mime,
                     "created_at": aware(self.clock()).isoformat(), "uploaded": False})
        item["source"] = deepcopy(meta.get("source", {"kind": "drawn"}))
        if prefix == "c" and item["source"]["kind"] == "bilibili_cover":
            # Preserve the common source schema as well as the cover's origin.bvid.
            item["origin"] = {"bvid": item["source"]["bvid"]}
        atomic_bytes(self.directory / (item["id"] + EXTENSIONS[mime]), data)
        if name:
            for previous in self.data["items"]:
                if previous.get("name") == name:
                    self._unname(previous)
        self.data["items"].append(item)
        self.data[sequence_key] = sequence + 1
        self._save()
        return deepcopy(item)

    def image(self, id_or_name: str) -> tuple[bytes, str]:
        item = self._item(id_or_name)
        path = self.file(item["id"])
        if not path.is_file():
            if self.download is None:
                raise KeyError("Drawing bytes are unavailable")
            data, _ = self.download(item["id"] + "/" + path.name)
            if not data:
                raise KeyError("Drawing bytes are unavailable")
            atomic_bytes(path, data)
        return path.read_bytes(), item["mime"]

    def _unname(self, item: Json) -> None:
        item["name"] = None
        item.pop("card", None)
        item.pop("card_pending", None)
        self.card_path(item["id"]).unlink(missing_ok=True)
        queue = self.data.setdefault("card_deletions", [])
        if item["id"] not in queue:
            queue.append(item["id"])

    def rename(self, identity: str, name: str, shows: object = None, use_when: object = None) -> Json:
        drawing_name(name)
        item = self._item(identity)
        card = card_description(item, shows, use_when)
        for previous in self.data["items"]:
            if previous is not item and previous.get("name") == name:
                self._unname(previous)
        item["name"] = name
        item["card"] = card
        self._write_card(item)
        self._save()
        return deepcopy(item)

    def card_path(self, identity: str) -> Path:
        if not DRAWING_ID.fullmatch(identity):
            raise ValueError("Invalid drawing ID")
        return self.cards / (identity + ".md")

    def card_text(self, identity: str) -> str:
        item = self._item(identity)
        card = item["card"]
        source = item.get("source") or {"kind": "drawn"}
        day = source.get("date") or aware(datetime.fromisoformat(item["created_at"])).astimezone(self.zone).date().isoformat()
        if source["kind"] == "drawn":
            origin = f"drawn by me, {day}."
        elif source["kind"] == "x_post":
            origin = f"saved from https://x.com/i/status/{source['post_id']}, {day}."
        elif source["kind"] == "bilibili_cover":
            origin = f"saved from Bilibili video {source['bvid']}, {day}."
        else:
            platform = "telegram" if source["kind"] == "telegram_photo" else "x"
            context = "group" if source.get("group") else "private"
            origin = f"saved from a {context} message from {platform}:{source['author_id']}, {day}."
        lines = [f"# {item['name']} ({identity})", f"Shows: {card['shows']}",
                 f"Use when: {card['use_when']}", f"Source: {origin}", "Notes:"]
        lines.extend(f"- {note['date']}: {note['text']}" for note in card.get("notes", [])[-5:])
        return "\n".join(lines) + "\n"

    def _write_card(self, item: Json) -> None:
        atomic_bytes(self.card_path(item["id"]), self.card_text(item["id"]).encode("utf-8"))
        item["card_pending"] = True
        queue = self.data.setdefault("card_deletions", [])
        if item["id"] in queue:
            queue.remove(item["id"])

    def add_note(self, identity: str, day: str, text: str) -> None:
        item = self._item(identity)
        if not item.get("name") or not item.get("card"):
            raise KeyError("Sticker card is unavailable")
        note = {"date": day, "text": card_field(text)}
        notes = item["card"].setdefault("notes", [])
        if note not in notes:
            notes.append(note)
            item["card"]["notes"] = notes[-5:]
        self._write_card(item)
        self._save()

    def stickers(self) -> list[Json]:
        return [item for item in self.named() if item.get("card")]

    def match_cards(self, hits: list[Json], root: str, limit: int) -> list[Json]:
        by_uri = {root + item["id"] + ".md": item for item in self.stickers()}
        selected: dict[str, Json] = {}
        for hit in hits:
            uri = hit.get("uri")
            if (not isinstance(uri, str) or hit.get("isDir") or hit.get("is_dir")
                    or hit.get("type") in {"dir", "directory"} or uri not in by_uri):
                continue
            if len(selected) >= limit:
                break
            selected[uri] = by_uri[uri]
        return list(selected.values())

    def pending_cards(self) -> list[Json]:
        return [item for item in self.stickers() if item.get("card_pending")]

    def mark_card_uploaded(self, identity: str) -> None:
        self._item(identity)["card_pending"] = False
        self._save()

    def pending_card_deletions(self) -> list[str]:
        return list(self.data.get("card_deletions", []))

    def mark_card_deleted(self, identity: str) -> None:
        self.data["card_deletions"].remove(identity)
        self._save()

    def recent(self, limit: int = 10) -> list[Json]:
        return deepcopy(sorted(reversed(self.data["items"]), key=lambda item: aware(datetime.fromisoformat(item["created_at"])),
                               reverse=True)[:max(0, limit)])

    def named(self) -> list[Json]:
        return deepcopy([item for item in self.data["items"] if item.get("name")])

    def pending_uploads(self) -> list[Json]:
        return deepcopy([item for item in self.data["items"] if not item.get("uploaded", False)])

    def mark_uploaded(self, identity: str) -> None:
        self._item(identity)["uploaded"] = True
        self._save()


class ReferenceImages:
    def __init__(self, references: dict[str, str], instance_dir: Path | None = None,
                 download: Download | None = None) -> None:
        self.references = references
        self.instance_dir = instance_dir
        self.download = download
        self.cache: dict[str, ImageData] = {}

    def image(self, name: str) -> ImageData:
        if name in self.cache:
            return self.cache[name]
        relative = reference_path(self.references[name])
        if self.download is not None:
            data, mime = self.download(relative)
        else:
            if self.instance_dir is None:
                raise KeyError("Reference image is unavailable")
            root = self.instance_dir.resolve()
            path = (root / relative).resolve()
            if not path.is_relative_to(root):
                raise ValueError("Reference image is outside the instance directory")
            data = path.read_bytes()
            mime = image_mime(data)
        self.cache[name] = ImageData(data, mime)
        return self.cache[name]
