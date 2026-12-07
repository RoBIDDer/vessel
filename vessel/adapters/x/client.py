"""X JSON API requests, with one forced OAuth refresh after a 401."""

from __future__ import annotations

import json
from typing import Callable
from urllib.parse import urlencode

from vessel.adapters.x.auth import XAuth
from vessel.adapters.x.errors import XError, redact
from vessel.http import TransportError
from vessel.types import Json


class XClient:
    def __init__(self, auth: XAuth) -> None:
        self.auth = auth

    def request(self, method: str, path: str, *, params: Json | None = None, body: Json | None = None,
                before_attempt: Callable[[], None] | None = None) -> Json:
        encoded = None if body is None else json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
        response = self.request_bytes(method, path, params=params, body=encoded,
                                      content_type="application/json" if body is not None else None, before_attempt=before_attempt)
        if not response:
            return {}
        try:
            result = json.loads(response)
            if not isinstance(result, dict):
                raise ValueError
            return result
        except (ValueError, UnicodeError):
            raise XError(200, "unparsable response from X", path=path, unparsable=True) from None

    def request_bytes(self, method: str, path: str, *, params: Json | None = None,
                      body: bytes | None = None, content_type: str | None = None,
                      before_attempt: Callable[[], None] | None = None) -> bytes:
        token = self.auth.token()
        url = self.auth.settings.get("base_url", "https://api.x.com").rstrip("/") + path
        if params:
            url += "?" + urlencode(params)
        for retry in range(2):
            headers = {"Authorization": "Bearer " + token}
            if content_type is not None:
                headers["Content-Type"] = content_type
            if before_attempt is not None:
                before_attempt()
            try:
                response = self.auth.transport.request(method, url, headers, body, self.auth.settings.get("timeout_seconds", 30))
            except TransportError as error:
                raise XError(says=f"no response from X ({type(error).__name__})", path=path) from None
            if response.status == 401 and retry == 0:
                token = self.auth.token(force=True, rejected_token=token)
                continue
            if not 200 <= response.status < 300:
                says = redact(response.body.decode("utf-8", errors="replace"), self.auth.secrets)
                raise XError(response.status, says, response.headers, path)
            return response.body
        raise AssertionError("Unreachable X request retry")
