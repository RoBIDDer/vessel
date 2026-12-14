"""Queued browser snapshots and an in-memory CDP peer."""

from __future__ import annotations

import base64
from collections import deque
from dataclasses import replace
import hashlib
import json
import struct
from typing import Callable

from tests.conftest import NOW
from tests.fakes.clock import EventClock
from tests.fakes.transport import FakeTransport
from vessel.adapters.x import browser_selectors as selectors
from vessel.adapters.x.browser_adapter import XBrowserAdapter
from vessel.browser.types import BrowserStep, CapturedResponse, PageSnapshot
from vessel.types import Json

ACCOUNT = "1000002"
AUTHOR = "1000003"
SETTINGS = {"kind": "x", "mode": "browser", "account_id": ACCOUNT, "cdp_url": "http://browser:9222"}
COOKIES = {"twid": "u%3D" + ACCOUNT, "auth_token": "test/auth+value", "ct0": "test csrf&value",
           "kdt": "test-device", "att": "test-att"}
PHOTO = "https://pbs.twimg.com/media/fictional.png"
IMAGE = {"id_str": "3000001", "media_url_https": PHOTO, "type": "photo", "original_info": {"width": 12, "height": 34}}


class FakeBrowserDriver:
    def __init__(self, pages: list[PageSnapshot | Exception], *, preflights: tuple[PageSnapshot, ...] = ()) -> None:
        self.pages = deque(pages)
        self.preflights = deque(preflights)
        self.executed: list[BrowserStep] = []
        self.calls: list[Json] = []
        self.closed = False

    def open_page(self, url: str, *, wait_patterns: tuple[str, ...] = (),
                  timeout_seconds: float = 30.0, capture_patterns: tuple[str, ...] = (),
                  evaluate: str | None = None) -> PageSnapshot:
        self.calls.append({"url": url, "wait_patterns": wait_patterns, "timeout_seconds": timeout_seconds,
                           "capture_patterns": capture_patterns, "evaluate": evaluate})
        if self.closed or not self.pages:
            raise AssertionError("Unexpected browser operation")
        result = self.pages.popleft()
        if isinstance(result, Exception):
            raise result
        return result

    def run_steps(self, url: str, steps: tuple[BrowserStep, ...], *,
                  wait_patterns: tuple[str, ...] = (), timeout_seconds: float = 30.0,
                  capture_patterns: tuple[str, ...] = (),
                  preflight: Callable[[PageSnapshot], None] | None = None,
                  evaluate: str | None = None) -> PageSnapshot:
        self.calls.append({"url": url, "steps": steps, "wait_patterns": wait_patterns,
                           "timeout_seconds": timeout_seconds, "capture_patterns": capture_patterns, "evaluate": evaluate})
        if self.closed or not self.pages:
            raise AssertionError("Unexpected scripted browser operation")
        result = self.pages.popleft()
        supplied = bool(self.preflights)
        preliminary = self.preflights.popleft() if supplied else (
            result if isinstance(result, PageSnapshot) else snapshot(url=url))
        if preflight is not None:
            preflight(preliminary)
        if isinstance(result, Exception) and not getattr(result, "committed", False):
            raise result
        for index, step in enumerate(steps):
            if isinstance(result, PageSnapshot) and index in result.skipped_steps:
                continue
            if step.commit and step.preflight_evaluate and preflight is not None:
                rows = (preliminary.evaluated or {}).get("messages", []) if supplied else []
                preflight(replace(preliminary, evaluated={"before_ids": [row["id"] for row in rows]}))
            self.executed.append(step)
        if isinstance(result, Exception):
            raise result
        return result

    def close(self) -> None:
        self.closed = True


def platform(driver: FakeBrowserDriver, transport: FakeTransport | None = None, **settings: object) -> XBrowserAdapter:
    clock = EventClock()
    return XBrowserAdapter({**SETTINGS, **settings}, driver=driver, clock=lambda: NOW,
                           monotonic=clock.now, sleep=clock.sleep,
                           transport=transport if transport is not None else FakeTransport([]))


def capture(operation: str, payload: object, status: int = 200) -> CapturedResponse:
    path = operation if operation.startswith("/") else "/i/api/graphql/example/" + operation
    return CapturedResponse("https://x.example.invalid" + path, status, "application/json",
                            json.dumps(payload).encode("utf-8"))


def snapshot(*responses: CapturedResponse, url: str = selectors.HOME_URL, title: str = "", text: str = "",
             html: str = "", cookies: dict[str, str] | None = None, evaluated: object = None) -> PageSnapshot:
    return PageSnapshot(url, title, text, html, dict(COOKIES if cookies is None else cookies), responses,
                        evaluated=evaluated)


def tweet(identity: str = "2000001", *, author: str = AUTHOR, **legacy: object) -> Json:
    return {"__typename": "Tweet", "rest_id": identity, "core": {"user_results": {"result": {"rest_id": author}}},
            "legacy": {"full_text": "Example &amp; test", "created_at": NOW.isoformat(), **legacy}}


def item(post: Json) -> Json:
    return {"itemContent": {"tweet_results": {"result": post}}}


def timeline(operation: str, *posts: Json) -> CapturedResponse:
    entries = [{"content": item(post)} for post in posts]
    instructions = [{"type": "TimelineAddEntries", "entries": entries}]
    return capture(operation, {"data": {"home": {"home_timeline_urt": {"instructions": instructions}}}})


def mentions(*posts: Json) -> PageSnapshot:
    return snapshot(timeline("NotificationsTimeline", *posts), url=selectors.MENTIONS_URL)


def server_frame(payload: bytes, opcode: int = 1, *, final: bool = True) -> bytes:
    size = len(payload)
    header = bytes([opcode | (128 if final else 0)])
    if size < 126:
        return header + bytes([size]) + payload
    if size <= 65535:
        return header + b"\x7e" + struct.pack(">H", size) + payload
    return header + b"\x7f" + struct.pack(">Q", size) + payload


def event(method: str, **params: object) -> Json:
    return {"sessionId": "our-session", "method": method, "params": params}


class FakeCdpSocket:
    """Decode actual client frames and respond to each command without any network I/O."""

    def __init__(self) -> None:
        self.clock = EventClock()
        self.timeout = 0.0
        self.closed = False
        self.incoming: deque[bytes | memoryview] = deque()
        self.handshake = ""
        self.status = "101 Switching Protocols"
        self.bad_accept = False
        self.handshake_tail = b""
        self.fragment_eval = False
        self.controls: list[tuple[int, bytes]] = []
        self.calls: list[Json] = []
        self.before_reply: dict[str, list[Json | bytes]] = {}
        self.after_release: deque[list[Json]] = deque()
        self.after_navigation: list[Json] = []
        self.load_event: str | None = "Page.domContentEventFired"
        self.point: Json | None = {"x": 12.5, "y": 30}
        self.evaluations: dict[str, object] = {}
        self.shadow_text = ""
        self.focused = True
        self.scrolls = 0
        self.cookies = dict(COOKIES)
        self.navigation: Json = {}
        self.fail: str | None = None
        self.no_reply: str | None = None
        self.page = {"url": selectors.HOME_URL, "title": "Home", "text": "a" * 9000, "html": "b" * 17000}
        self.bodies: dict[str, Json | None] = {}

    @property
    def methods(self) -> list[str]:
        return [call["method"] for call in self.calls]

    def response(self, url: str, body: str | None = "{}", *, encoded: bool = False, status: int = 200,
                 mime: str = "application/json", length: int | None = None, finished: bool = True) -> str:
        request_id = str(len(self.bodies))
        self.bodies[request_id] = None if body is None else {"body": body, "base64Encoded": encoded}
        headers = {"Content-Type": mime}
        if length is not None:
            headers["Content-Length"] = str(length)
        response = {"url": url, "status": status, "headers": headers}
        self.after_navigation.append(event("Network.responseReceived", requestId=request_id, response=response))
        if finished:
            self.after_navigation.append(event("Network.loadingFinished", requestId=request_id))
        return request_id

    def settimeout(self, seconds: float) -> None:
        self.timeout = seconds

    def recv(self, size: int) -> bytes:
        if not self.incoming:
            self.clock.sleep(self.timeout)
            raise TimeoutError("private-timeout")
        data = self.incoming.popleft()
        if len(data) > size:
            self.incoming.appendleft(memoryview(data)[size:])
        return bytes(data[:size])

    def close(self) -> None:
        self.closed = True

    def _upgrade(self, data: bytes) -> None:
        self.handshake = data.decode("ascii")
        key = data.split(b"Sec-WebSocket-Key: ", 1)[1].split(b"\r\n", 1)[0]
        assert len(base64.b64decode(key)) == 16
        digest = hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest()
        accept = b"private-accept" if self.bad_accept else base64.b64encode(digest)
        response = (f"HTTP/1.1 {self.status}\r\n".encode("ascii")
                    + b"Upgrade: websocket\r\nConnection: keep-alive, Upgrade\r\n"
                    + b"Sec-WebSocket-Accept: " + accept + b"\r\n\r\n")
        self.incoming.extend((response[:7], response[7:] + self.handshake_tail))

    def sendall(self, data: bytes) -> None:
        assert not self.closed and self.timeout > 0
        if data.startswith(b"GET "):
            self._upgrade(data)
            return
        assert data[0] & 0xF0 == 0x80 and data[1] & 0x80
        opcode = data[0] & 15
        length = data[1] & 127
        offset = 2
        if length in (126, 127):
            offset += 2 if length == 126 else 8
            length = int.from_bytes(data[2:offset], "big")
        mask = data[offset:offset + 4]
        payload = data[offset + 4:]
        assert len(payload) == length
        unmasked = bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))
        if opcode != 1:
            self.controls.append((opcode, unmasked))
            return
        command = json.loads(unmasked)
        self.calls.append(command)
        method = command["method"]
        for message in self.before_reply.get(method, []):
            self.incoming.append(message if isinstance(message, bytes) else server_frame(json.dumps(message).encode()))
        if method == self.no_reply:
            return
        result = self._result(command)
        reply: Json = {"id": command["id"]}
        if "sessionId" in command:
            reply["sessionId"] = command["sessionId"]
        if method == self.fail or result is None:
            reply["error"] = {"code": -1, "message": "private-error"}
        else:
            reply["result"] = result
        raw = json.dumps(reply).encode()
        if method == "Runtime.evaluate" and self.fragment_eval:
            self.incoming.extend((server_frame(raw[:5], final=False), server_frame(b"ping", 9),
                                  server_frame(raw[5:], 0)))
        else:
            self.incoming.append(server_frame(raw))
        if method == "Page.navigate":
            self.incoming.extend(server_frame(json.dumps(item).encode()) for item in self.after_navigation)
            if self.load_event:
                self.incoming.append(server_frame(json.dumps(event(self.load_event)).encode()))
        if (method == "Input.dispatchMouseEvent" and command["params"]["type"] == "mouseReleased"
                and self.after_release):
            self.incoming.extend(server_frame(json.dumps(item).encode()) for item in self.after_release.popleft())

    def _result(self, command: Json) -> Json | None:
        match command["method"]:
            case "Target.createTarget":
                return {"targetId": "temporary"}
            case "Target.attachToTarget":
                return {"sessionId": "our-session"}
            case "Page.navigate":
                return self.navigation
            case "Runtime.evaluate":
                expression = command["params"]["expression"]
                if expression in self.evaluations:
                    value = self.evaluations[expression]
                    if isinstance(value, Exception):
                        return {"exceptionDetails": {"text": str(value)}}
                    return {"result": {"value": value}}
                if "scrollTop = 0" in expression:
                    if self.point is not None:
                        self.scrolls += 1
                    return {"result": {"value": {} if self.point is not None else None}}
                if "scrollIntoView" in expression:
                    return {"result": {"value": self.point}}
                if "getRootNode().activeElement" in expression:
                    return {"result": {"value": self.focused}}
                if "new DataTransfer()" in expression:
                    return {"result": {"value": True}}
                page = dict(self.page)
                if "shadowRoot" in expression:
                    page["text"] = self.shadow_text + page["text"]
                return {"result": {"value": page}}
            case "Network.getCookies":
                return {"cookies": [{"name": key, "value": value} for key, value in self.cookies.items()]}
            case "Network.getResponseBody":
                return self.bodies[command["params"]["requestId"]]
            case _:
                return {}
