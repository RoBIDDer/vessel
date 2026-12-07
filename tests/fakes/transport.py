"""Queued HTTP responses with request capture, never opening a socket."""

from __future__ import annotations

from collections import deque
import json

from vessel.http import HttpResponse
from vessel.types import Json


def response(data: object, status: int = 200, headers: dict[str, str] | None = None) -> HttpResponse:
    return HttpResponse(status, headers or {}, json.dumps(data).encode("utf-8"))


class FakeTransport:
    def __init__(self, responses: list[HttpResponse | Exception]) -> None:
        self.responses = deque(responses)
        self.calls: list[tuple[str, str, dict[str, str], bytes | None, float]] = []

    def request(self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> HttpResponse:
        self.calls.append((method, url, headers, body, timeout))
        if not self.responses:
            raise AssertionError("Unexpected HTTP request")
        result = self.responses.popleft()
        if isinstance(result, Exception):
            raise result
        return result

    def body(self, index: int = -1) -> Json:
        body = self.calls[index][3]
        assert body is not None
        return json.loads(body)
