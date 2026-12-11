"""Confined OpenViking access with read-after-write confirmation."""

from __future__ import annotations

import json
import logging
import math
import re
from urllib.parse import quote, urlencode
from uuid import uuid4

from vessel.config import endpoint, memory_root
from vessel.core.isolation import canon, prefix_canon
from vessel.http import HttpResponse, Transport, UrllibTransport
from vessel.types import Json, MemoryHit, MemoryUnavailable

log = logging.getLogger(__name__)


def visible_uri(uri: object, root: str) -> bool:
    if not isinstance(uri, str) or not uri.startswith(root):
        return False
    parts = uri[len(root):].rstrip("/").split("/")
    return bool(parts) and all(part and not part.startswith(".") and "\\" not in part and "%" not in part for part in parts)


def ranked(items: list[Json]) -> list[Json]:
    def score(item: Json) -> float:
        value = item.get("score")
        return float(value) if isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value) else float("-inf")
    return sorted(items, key=score, reverse=True)


class OpenVikingClient:
    def __init__(self, config: Json, api_key: str, transport: Transport | None = None) -> None:
        self.url = endpoint(config["url"], "url")
        self.root_uri = memory_root(config["root_uri"])
        self.api_key = api_key
        self.timeout = config.get("timeout_seconds", 30)
        self.transport = transport if transport is not None else UrllibTransport()
        self._find_limit: int | None = None

    def _request(self, method: str, path: str, values: Json, *, timeout: float | None = None) -> HttpResponse:
        headers = {"Authorization": f"Bearer {self.api_key}"}
        body = None
        if method in {"GET", "DELETE"}:
            path += "?" + urlencode(values)
        else:
            headers["Content-Type"] = "application/json"
            body = json.dumps(values, ensure_ascii=False).encode("utf-8")
        try:
            return self.transport.request(method, self.url + "/api/v1/" + path, headers, body,
                                          self.timeout if timeout is None else min(self.timeout, timeout))
        except Exception:
            raise MemoryUnavailable("Memory is temporarily unavailable") from None

    def _decode(self, response: HttpResponse, *, allow_ok: bool = False) -> Json:
        try:
            data = json.loads(response.body)
            if not 200 <= response.status < 300 or not isinstance(data, dict) or not (
                data.get("status") == "ok" or (allow_ok and data.get("ok") is True)
            ):
                raise ValueError
            return data
        except (ValueError, UnicodeError):
            raise MemoryUnavailable("Memory is temporarily unavailable") from None

    def read_text(self, uri: str) -> str | None:
        response = self._request("GET", "content/read", {"uri": uri, "raw": "true"})
        if response.status == 404:
            return None
        data = self._decode(response)
        if not isinstance(data.get("result"), str):
            raise MemoryUnavailable("Memory is temporarily unavailable")
        return data["result"]

    def download_uri(self, uri: str) -> tuple[bytes, str]:
        if not visible_uri(uri, self.root_uri):
            raise ValueError("Image URI must be inside the resource root")
        response = self._request("GET", "content/download", {"uri": uri})
        if response.status == 404:
            raise KeyError("Image is unavailable")
        if not 200 <= response.status < 300 or not response.body:
            raise MemoryUnavailable("Image is temporarily unavailable")
        from vessel.images.xai import image_mime
        mime = response.headers.get("content-type", "").split(";", 1)[0].strip()
        return response.body, mime if mime in {"image/png", "image/jpeg", "image/webp"} else image_mime(response.body)

    def upload_drawing(self, identity: str, data: bytes, mime: str, *, directory: str | None = None) -> None:
        if not re.fullmatch(r"[dc][0-9]{4,}", identity):
            raise ValueError("Invalid drawing ID")
        directory = directory or ("collected" if identity.startswith("c") else "drawings")
        if directory not in {"drawings", "collected"}:
            raise ValueError("Invalid image directory")
        from vessel.core.drawings import EXTENSIONS
        suffix = EXTENSIONS[mime]
        boundary = "vessel-" + uuid4().hex
        body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{identity}{suffix}"\r\n'
                f"Content-Type: {mime}\r\n\r\n").encode("ascii") + data + f"\r\n--{boundary}--\r\n".encode("ascii")
        try:
            response = self.transport.request("POST", self.url + "/api/v1/resources/temp_upload",
                {"Authorization": "Bearer " + self.api_key, "Content-Type": "multipart/form-data; boundary=" + boundary},
                body, self.timeout)
        except Exception:
            raise MemoryUnavailable("Image upload is temporarily unavailable") from None
        result = self._decode(response).get("result")
        temporary = result.get("temp_file_id") if isinstance(result, dict) else None
        if not isinstance(temporary, str) or not temporary:
            raise MemoryUnavailable("Image upload was not confirmed")
        self._decode(self._request("POST", "resources", {"temp_file_id": temporary,
                     "to": self.root_uri + "media/" + directory + "/" + identity, "wait": False,
                     "processing_mode": "vectors_only"}))

    def write_text(self, uri: str, text: str, *, index: bool = True) -> bool:
        values: Json = {"uri": uri, "content": text, "mode": "replace", "wait": False}
        if index:
            values["processing_mode"] = "vectors_only"
        else:
            values["defer_processing"] = True
        self._decode(self._request("POST", "content/write", values))
        return self.read_text(uri) == text

    def delete_uri(self, uri: str) -> bool:
        response = self._request("DELETE", "fs", {"uri": uri, "recursive": "false"})
        if response.status != 404:
            self._decode(response)
        return self.read_text(uri) is None

    def list_uri(self, uri: str) -> list[Json]:
        root = uri.rstrip("/") + "/"
        response = self._request("GET", "fs/ls", {"uri": root, "recursive": "false"})
        if response.status == 404:
            return []
        result = self._decode(response, allow_ok=True).get("result")
        if not isinstance(result, list):
            raise MemoryUnavailable("Memory is temporarily unavailable")
        return [item for item in result if isinstance(item, dict) and visible_uri(item.get("uri"), root)
                and "/" not in item["uri"][len(root):].rstrip("/")]

    def search_uri(self, query: str, target_uri: str, limit: int) -> list[Json]:
        if limit <= 0:
            return []
        count = min(limit, self._find_limit) if self._find_limit is not None else limit
        response = self._request("POST", "search/find", {"query": query, "target_uri": target_uri, "limit": count, "level": [2]})
        if response.status == 422:
            # Learn the server's real API ceiling from its validation response.
            try:
                details = json.loads(response.body).get("detail", [])
                for detail in details if isinstance(details, list) else []:
                    ceiling = detail.get("ctx", {}).get("le")
                    if detail.get("loc", [])[-1:] == ["limit"] and type(ceiling) is int and 0 < ceiling < count:
                        self._find_limit = count = ceiling
                        break
                if count < limit:
                    response = self._request("POST", "search/find", {"query": query, "target_uri": target_uri, "limit": count, "level": [2]})
            except (ValueError, TypeError, AttributeError):
                raise MemoryUnavailable("Memory is temporarily unavailable") from None
        if count < limit:
            log.info("action=intuition_search_limited requested=%d limit=%d", limit, count)
        result = self._decode(response).get("result")
        if not isinstance(result, dict):
            raise MemoryUnavailable("Memory is temporarily unavailable")
        found: list[Json] = []
        for key in ("memories", "resources", "skills"):
            entries = result.get(key, [])
            if not isinstance(entries, list):
                raise MemoryUnavailable("Memory is temporarily unavailable")
            found.extend(item for item in entries if isinstance(item, dict) and visible_uri(item.get("uri"), target_uri))
        return ranked(found)

    def commit_session(self, session_id: str) -> str:
        result = self._decode(self._request("POST", "sessions/" + quote(session_id, safe="") + "/commit", {})).get("result")
        identity = result.get("task_id") if isinstance(result, dict) else None
        if not isinstance(identity, str) or not identity:
            raise MemoryUnavailable("Memory task was not confirmed")
        return identity

    def task_status(self, task_id: str, *, timeout: float | None = None) -> Json | None:
        response = self._request("GET", "tasks/" + quote(task_id, safe=""), {}, timeout=timeout)
        if response.status == 404:
            return None
        result = self._decode(response).get("result")
        if not isinstance(result, dict):
            raise MemoryUnavailable("Memory task is temporarily unavailable")
        return result


class OpenVikingMemory(OpenVikingClient):

    def _path(self, uri: object, prefixes: list[str]) -> str | None:
        if not isinstance(uri, str) or not uri.startswith(self.root_uri):
            return None
        try:
            path = canon(uri[len(self.root_uri):])
            return path if any(path.startswith(prefix) for prefix in prefixes) else None
        except (ValueError, TypeError):
            return None

    def read(self, path: str) -> str | None:
        return self.read_text(self.root_uri + canon(path))

    def write(self, path: str, text: str) -> bool:
        path = canon(path)
        try:
            return self.write_text(self.root_uri + path, text)
        except Exception:
            return False

    def list(self, prefix: str) -> list[str]:
        prefix = prefix_canon(prefix)
        data = self._decode(self._request("GET", "fs/ls", {"uri": self.root_uri + prefix,
                            "recursive": "true", "limit": 200}), allow_ok=True)
        if not isinstance(data.get("result"), list):
            raise MemoryUnavailable("Memory is temporarily unavailable")
        paths = set()
        for item in data["result"]:
            if isinstance(item, dict) and item.get("isDir") is False:
                path = self._path(item.get("uri"), [prefix])
                if path is not None:
                    paths.add(path)
        return sorted(paths)

    def search(self, query: str, prefixes: list[str]) -> list[MemoryHit]:
        prefixes = [prefix_canon(prefix) for prefix in prefixes]
        found: list[MemoryHit] = []
        grepped: list[MemoryHit] = []
        successes = 0
        for prefix in prefixes:
            for operation in ("find", "grep"):
                values = ({"query": query, "limit": 8, "target_uri": self.root_uri + prefix, "level": [2]} if operation == "find"
                          else {"uri": self.root_uri + prefix, "pattern": re.escape(query)})
                try:
                    data = self._decode(self._request("POST", "search/" + operation, values))
                    result = data.get("result")
                    if not isinstance(result, dict):
                        raise MemoryUnavailable("Memory is temporarily unavailable")
                    items = []
                    for key in (("memories", "resources", "skills") if operation == "find" else ("matches",)):
                        entries = result.get(key, [])
                        if not isinstance(entries, list):
                            raise MemoryUnavailable("Memory is temporarily unavailable")
                        items.extend(entries)
                    successes += 1
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        path = self._path(item.get("uri"), [prefix])
                        if path is None:
                            continue
                        if operation == "find":
                            if (item.get("isDir") is True or item.get("is_dir") is True or
                                    item.get("type") in ("directory", "dir") or str(item.get("uri", "")).endswith("/")):
                                continue
                            try:
                                text = self.read(path)
                            except MemoryUnavailable:
                                continue
                            if text is not None:
                                match = re.search(re.escape(query), text, re.IGNORECASE)
                                start = min(max(0, match.start() - 250), max(0, len(text) - 500)) if match else 0
                                text = text[start:start + 500]
                        else:
                            text = item.get("content", "")
                        if path is not None and isinstance(text, str):
                            (found if operation == "find" else grepped).append(MemoryHit(path, text[:500]))
                except MemoryUnavailable:
                    continue
        if not successes:
            raise MemoryUnavailable("Memory is temporarily unavailable")
        hits: dict[str, MemoryHit] = {}
        for hit in [*found, *grepped]:
            hits.setdefault(hit.path, hit)
        return list(hits.values())[:8]
