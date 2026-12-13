"""Bot API requests whose errors never retain token-bearing addresses."""

from __future__ import annotations

import json
import math
import re
from uuid import uuid4

from vessel.http import HttpResponse, Transport, UrllibTransport
from vessel.types import Json

API = "https://api.telegram.org"


class TelegramError(Exception):
    def __init__(self, status: int | None, says: str, retry_after: float | None = None, *,
                 writes: bool = False, target: str | None = None, unparsable: bool = False,
                 download: bool = False) -> None:
        self.status = status
        self.says = says[:2000]
        self.retry_after = retry_after
        self.writes = writes
        self.target = target
        self.unparsable = unparsable
        self.download = download
        self.migrate_to_chat_id: str | None = None
        self.cost_usd = 0.0
        super().__init__(f"Telegram HTTP {status if status is not None else 'unavailable'}")


def multipart(fields: dict[str, str], files: list[tuple[str, bytes, str]]) -> tuple[bytes, str]:
    boundary = "vessel-" + uuid4().hex
    parts: list[bytes] = []
    for name, value in fields.items():
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
                      + value + "\r\n").encode("utf-8"))
    for name, data, mime in files:
        extension = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}[mime]
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; '
                      f'filename="{name}.{extension}"\r\nContent-Type: {mime}\r\n\r\n').encode("ascii")
                     + data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode("ascii"))
    return b"".join(parts), "multipart/form-data; boundary=" + boundary


class TelegramClient:
    def __init__(self, token: str, transport: Transport | None = None) -> None:
        self._token = token
        self.transport = transport if transport is not None else UrllibTransport()

    def clean(self, text: str) -> str:
        # Remove complete API/file addresses as well as a token echoed by itself.
        text = re.sub(r"https?://api\.telegram\.org/[^\s\"'<>]+", "[redacted]", text, flags=re.IGNORECASE)
        return text.replace(self._token, "[redacted]")[:2000]

    def error(self, status: int | None, says: str, *, writes: bool = False,
              target: str | None = None, unparsable: bool = False, download: bool = False) -> TelegramError:
        return TelegramError(status, self.clean(says), writes=writes, target=target,
                             unparsable=unparsable, download=download)

    def _transport(self, method: str, suffix: str, headers: dict[str, str], body: bytes | None, *,
                   writes: bool = False, target: str | None = None, download: bool = False) -> HttpResponse:
        try:
            prefix = "/file/bot" if download else "/bot"
            return self.transport.request(method, API + prefix + self._token + "/" + suffix,
                                          headers, body, 30)
        except Exception:
            raise self.error(None, "no response from Telegram", writes=writes, target=target, download=download) from None

    def request(self, method: str, params: Json | None = None, *, writes: bool = False,
                target: str | None = None, files: list[tuple[str, bytes, str]] | None = None) -> object:
        if files:
            body, content_type = multipart({key: json.dumps(value, ensure_ascii=False, allow_nan=False)
                                           if isinstance(value, dict) else str(value)
                                           for key, value in (params or {}).items()}, files)
        else:
            body = json.dumps(params or {}, ensure_ascii=False, allow_nan=False).encode("utf-8")
            content_type = "application/json"
        response = self._transport("POST", method, {"Content-Type": content_type}, body,
                                   writes=writes, target=target)
        try:
            result = json.loads(response.body)
            if not isinstance(result, dict):
                raise ValueError
        except (ValueError, UnicodeError):
            status = response.status
            raise self.error(status, "unparsable response from Telegram", writes=writes, target=target,
                             unparsable=True) from None
        if not 200 <= response.status < 300 or result.get("ok") is False:
            code = result.get("error_code")
            status = code if response.status == 200 and type(code) is int else response.status
            says = result.get("description")
            error = self.error(status, says if isinstance(says, str) else "request rejected by Telegram",
                               writes=writes, target=target)
            parameters = result.get("parameters")
            seconds = parameters.get("retry_after") if isinstance(parameters, dict) else None
            if type(seconds) in (int, float) and math.isfinite(seconds) and seconds >= 0:
                error.retry_after = float(seconds)
            migration = parameters.get("migrate_to_chat_id") if isinstance(parameters, dict) else None
            if type(migration) is int and migration < 0:
                error.migrate_to_chat_id = str(migration)
            raise error
        if result.get("ok") is not True or "result" not in result:
            raise self.error(response.status, "unparsable response from Telegram", writes=writes,
                             target=target, unparsable=True)
        return result["result"]

    def download(self, path: str) -> bytes:
        # Telegram paths are relative; never accept an address or path traversal.
        if (not isinstance(path, str) or not re.fullmatch(r"[A-Za-z0-9_./-]+", path)
                or any(part in {"", ".", ".."} for part in path.split("/"))):
            raise self.error(400, "Invalid Telegram file path", download=True)
        response = self._transport("GET", path, {}, None, download=True)
        if not 200 <= response.status < 300:
            raise self.error(response.status, "Telegram image download failed", download=True)
        return response.body
