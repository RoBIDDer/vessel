"""Snapshots and scripted interactions in a temporary, externally managed browser tab."""

from __future__ import annotations

import base64
from contextlib import ExitStack, suppress
from dataclasses import replace
import hashlib
from ipaddress import ip_address
import json
import os
import socket
import ssl
import struct
import time
from typing import Callable
from urllib.error import URLError
from urllib.parse import SplitResult, quote, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from vessel.browser.types import BrowserError, BrowserStep, CapturedResponse, PageSnapshot
from vessel.http import _NoRedirect
from vessel.types import Json

MAX_BODY = 5 * 1024 * 1024
MAX_RESPONSES = 30
# A CDP JSON envelope can contain base64 or up to six bytes per escaped character.
_MAX_MESSAGE = 32 * 1024 * 1024
_MAX_HEADERS = 64 * 1024
_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _remaining(deadline: float) -> float:
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def _port(endpoint: SplitResult) -> int:
    return endpoint.port or (443 if endpoint.scheme in ("https", "wss") else 80)


def _host_header(endpoint: SplitResult) -> str:
    # Chrome accepts IP literals and localhost. Keep the configured name for TCP and TLS.
    if endpoint.hostname != "localhost":
        try:
            ip_address(endpoint.hostname or "")
        except ValueError:
            return f"127.0.0.1:{_port(endpoint)}"
    return endpoint.netloc


def _endpoint(cdp_url: str, deadline: float) -> SplitResult:
    endpoint = urlsplit(cdp_url)
    if endpoint.scheme in ("ws", "wss"):
        return endpoint
    if endpoint.scheme not in ("http", "https"):
        raise ValueError
    request = Request(cdp_url.rstrip("/") + "/json/version", headers={"Host": _host_header(endpoint)})
    # Discovery and the socket must reach the very same browser, even with a system proxy.
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(request, timeout=_remaining(deadline)) as response:
            data = response.read(_MAX_HEADERS + 1)
    except URLError as error:
        if isinstance(error.reason, TimeoutError):
            raise TimeoutError from None
        raise
    if len(data) > _MAX_HEADERS:
        raise ValueError
    advertised = urlsplit(json.loads(data)["webSocketDebuggerUrl"])
    if advertised.scheme not in ("ws", "wss") or not advertised.hostname:
        raise ValueError
    scheme = "wss" if endpoint.scheme == "https" else "ws"
    return advertised._replace(scheme=scheme, netloc=endpoint.netloc, fragment="")


class _WebSocket:
    """One synchronous RFC 6455 text stream, with no negotiated extensions."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.buffer = bytearray()
        self.fragments: bytearray | None = None
        self.closed = False

    def _read_more(self, deadline: float) -> None:
        self.sock.settimeout(_remaining(deadline))
        chunk = self.sock.recv(65536)
        if not chunk:
            raise ConnectionError
        self.buffer.extend(chunk)

    def handshake(self, endpoint: SplitResult, deadline: float) -> None:
        key = base64.b64encode(os.urandom(16))
        path = endpoint.path or "/"
        if endpoint.query:
            path += "?" + endpoint.query
        path = quote(path, safe="/%?&=+:;,@!$'()*~")
        request = (
            f"GET {path} HTTP/1.1\r\nHost: {_host_header(endpoint)}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
            f"Sec-WebSocket-Key: {key.decode('ascii')}\r\n\r\n"
        )
        self.sock.settimeout(_remaining(deadline))
        self.sock.sendall(request.encode("ascii"))
        while (end := self.buffer.find(b"\r\n\r\n")) < 0:
            if len(self.buffer) >= _MAX_HEADERS:
                raise ValueError
            self._read_more(deadline)
        if end > _MAX_HEADERS:
            raise ValueError
        status, *lines = bytes(self.buffer[:end]).split(b"\r\n")
        del self.buffer[:end + 4]
        headers = {}
        for line in lines:
            name, value = line.split(b":", 1)
            headers[name.lower()] = value.strip()
        expected = base64.b64encode(hashlib.sha1(key + _GUID).digest())
        if (status.split()[:2] != [b"HTTP/1.1", b"101"]
                or headers.get(b"upgrade", b"").lower() != b"websocket"
                or b"upgrade" not in {token.strip().lower() for token in headers.get(b"connection", b"").split(b",")}
                or headers.get(b"sec-websocket-accept") != expected):
            raise ConnectionError

    def send(self, payload: bytes, deadline: float, opcode: int = 1) -> None:
        if self.closed:
            raise ConnectionError
        size = len(payload)
        if size > _MAX_MESSAGE:
            raise ValueError
        if size < 126:
            length = bytes([0x80 | size])
        elif size < 65536:
            length = struct.pack("!BH", 0xFE, size)
        else:
            length = struct.pack("!BQ", 0xFF, size)
        mask = os.urandom(4)
        masked = bytes(value ^ mask[i % 4] for i, value in enumerate(payload))
        self.sock.settimeout(_remaining(deadline))
        self.sock.sendall(bytes([0x80 | opcode]) + length + mask + masked)

    def close(self, deadline: float, payload: bytes = b"") -> None:
        if not self.closed:
            with suppress(OSError):
                self.send(payload, deadline, 8)
            self.closed = True

    def _frame(self, deadline: float) -> tuple[bool, int, bytes]:
        # Consume only whole frames so an event wait can expire halfway through a read.
        while len(self.buffer) < 2:
            self._read_more(deadline)
        first, size = self.buffer[:2]
        final, opcode = bool(first & 0x80), first & 0x0F
        if first & 0x70 or size & 0x80 or opcode not in (0, 1, 8, 9, 10):
            raise ValueError
        if opcode >= 8 and (not final or size > 125 or (opcode == 8 and size == 1)):
            raise ValueError
        offset = 2
        if size >= 126:
            offset += 2 if size == 126 else 8
            while len(self.buffer) < offset:
                self._read_more(deadline)
            size = int.from_bytes(self.buffer[2:offset], "big")
            if size < (126 if offset == 4 else 65536):
                raise ValueError
        if opcode < 8:
            if (opcode == 0) != (self.fragments is not None):
                raise ValueError
            if size + len(self.fragments or b"") > _MAX_MESSAGE:
                raise ValueError
        end = offset + size
        while len(self.buffer) < end:
            self._read_more(deadline)
        data = bytes(self.buffer[offset:end])
        del self.buffer[:end]
        return final, opcode, data

    def receive(self, deadline: float) -> Json:
        while True:
            _remaining(deadline)
            final, opcode, data = self._frame(deadline)
            if opcode == 8:
                self.close(deadline, data)
                raise ConnectionError
            if opcode == 9:
                self.send(data, deadline, 10)
                continue
            if opcode == 10:
                continue
            if not final:
                if self.fragments is None:
                    self.fragments = bytearray()
                self.fragments.extend(data)
                continue
            if self.fragments is not None:
                self.fragments.extend(data)
                data = bytes(self.fragments)
                self.fragments = None
            message = json.loads(data.decode("utf-8"))
            if not isinstance(message, dict):
                raise ValueError
            return message


class _CommandError(Exception):
    """CDP rejected a command on an otherwise usable connection."""


class _RateLimited(Exception):
    def __init__(self, url: str) -> None:
        super().__init__()
        self.response = CapturedResponse(url, 429, "", b"")


class _Capture:
    def __init__(self, wait_patterns: tuple[str, ...], capture_patterns: tuple[str, ...]) -> None:
        self.wait_patterns = wait_patterns
        self.capture_patterns = capture_patterns
        self.pending: dict[str, CapturedResponse] = {}
        self.finished: set[str] = set()
        self.bodies: dict[str, CapturedResponse] = {}
        self.ready = False
        self.loaded = False

    def event(self, method: str, params: Json) -> None:
        if method == "Network.responseReceived":
            response = params["response"]
            url, status = response["url"], response["status"]
            # A platform stop overrides every filter, including the capture count.
            if status == 429:
                raise _RateLimited(url)
            if len(self.pending) >= MAX_RESPONSES:
                return
            headers = {key.lower(): value for key, value in response.get("headers", {}).items()}
            mime = headers.get("content-type", response.get("mimeType", ""))
            if self.capture_patterns:
                if not any(pattern in url for pattern in self.capture_patterns):
                    return
            elif "application/json" not in mime.lower():
                return
            length = str(headers.get("content-length", ""))
            if length.isdecimal() and (len(length) > 10 or int(length) > MAX_BODY):
                return
            self.pending[params["requestId"]] = CapturedResponse(url, status, mime, b"")
        elif method == "Network.loadingFinished":
            request_id = params["requestId"]
            if request_id in self.pending:
                self.finished.add(request_id)
                if any(pattern in self.pending[request_id].url for pattern in self.wait_patterns):
                    self.ready = True
        elif method in ("Page.loadEventFired", "Page.domContentEventFired"):
            self.loaded = True
            if not self.wait_patterns:
                self.ready = True


_PAGE_INFO = """(() => {
    let text = "";
    function collect(root) {
        for (const host of root.querySelectorAll("*")) {
            if (text.length >= 8000) return;
            if (!host.shadowRoot) continue;
            collect(host.shadowRoot);
            for (const child of host.shadowRoot.children) {
                if (child.getClientRects().length && getComputedStyle(child).visibility === "visible")
                    text += (child.innerText || "").slice(0, 8000) + "\\n";
            }
        }
    }
    collect(document);
    return {
        url: location.href,
        title: document.title,
        text: (text + (document.body?.innerText ?? '')).slice(0, 8000),
        html: (document.head?.outerHTML ?? '').slice(0, 2000) +
              (document.body?.outerHTML ?? '').slice(0, 14000)
    };
})()"""


_QUERY_DEEP = """
    function queryDeep(selector, root = document) {
        const direct = root.querySelector(selector);
        if (direct) return direct;
        for (const host of root.querySelectorAll("*")) {
            if (!host.shadowRoot) continue;
            const found = queryDeep(selector, host.shadowRoot);
            if (found) return found;
        }
        return null;
    }
"""


_LOCATE = """(selector, fileInput) => {""" + _QUERY_DEEP + """
    const el = queryDeep(selector);
    if (!el || el.disabled || el.getAttribute("aria-disabled") === "true") return null;
    if (fileInput) return el.type === "file" ? {} : null;
    el.scrollIntoView({block: "center", inline: "center"});
    const r = el.getBoundingClientRect();
    if (!r.width || !r.height || getComputedStyle(el).visibility !== "visible") return null;
    const x = r.left + r.width / 2, y = r.top + r.height / 2;
    // Document hit tests return the shadow host. Follow the hit into its open roots.
    let hit = document.elementFromPoint(x, y);
    while (hit?.shadowRoot && !el.contains(hit)) {
        const deeper = hit.shadowRoot.elementFromPoint(x, y);
        if (deeper === hit) break;
        hit = deeper;
    }
    if (!el.contains(hit)) return null;
    return {x, y};
}"""

_ATTACH = """(selector, files) => {""" + _QUERY_DEEP + """
    const input = queryDeep(selector);
    const transfer = new DataTransfer();
    for (const file of files) {
        const data = Uint8Array.from(atob(file.data), c => c.charCodeAt(0));
        transfer.items.add(new File([data], file.name, {type: file.mime}));
    }
    input.files = transfer.files;
    input.dispatchEvent(new Event("change", {bubbles: true}));
    return true;
}"""

_SCROLL_TOP = """(selector) => {""" + _QUERY_DEEP + """
    const el = queryDeep(selector);
    if (!el) return null;
    el.scrollTop = 0;
    el.dispatchEvent(new Event("scroll", {bubbles: true}));
    return {};
}"""

_FOCUSED = """(selector) => {""" + _QUERY_DEEP + """
    const el = queryDeep(selector);
    return Boolean(el && el.getRootNode().activeElement === el);
}"""


class _Cdp:
    """Serialize commands while consuming interleaved events for just our tab."""

    def __init__(self, ws: _WebSocket, deadline: float) -> None:
        self.ws = ws
        self.deadline = deadline
        self.sequence = 0
        self.session_id: str | None = None
        self.capture: _Capture | None = None
        self.committed = False

    def _receive(self, deadline: float) -> Json:
        message = self.ws.receive(deadline)
        if (self.capture is not None and message.get("sessionId") == self.session_id
                and "method" in message):
            self.capture.event(message["method"], message.get("params", {}))
        return message

    def call(self, method: str, params: Json | None = None) -> Json:
        self.sequence += 1
        command: Json = {"id": self.sequence, "method": method, "params": params or {}}
        if self.session_id is not None:
            command["sessionId"] = self.session_id
        self.ws.send(json.dumps(command).encode("utf-8"), self.deadline)
        while True:
            message = self._receive(self.deadline)
            if message.get("id") != self.sequence:
                continue
            if "error" in message:
                raise _CommandError
            result = message["result"]
            if not isinstance(result, dict):
                raise ValueError
            return result

    def _wait(self, capture: _Capture) -> None:
        # Reserve part of the same budget to inspect a login or challenge page.
        until = self.deadline - min(1.0, _remaining(self.deadline) * 0.2)
        try:
            while not capture.ready:
                self._receive(until)
            if capture.wait_patterns:
                # Collect nearby completions without waiting for the whole page to go idle.
                drain = min(until, time.monotonic() + 0.05)
                while True:
                    self._receive(drain)
        except TimeoutError:
            pass

    def _bodies(self, capture: _Capture) -> tuple[CapturedResponse, ...]:
        responses = []
        # Freeze the selection. More network events may arrive during each body read.
        completed = [(key, item) for key, item in capture.pending.items() if key in capture.finished]
        for request_id, item in completed:
            if request_id in capture.bodies:
                responses.append(capture.bodies[request_id])
                continue
            try:
                result = self.call("Network.getResponseBody", {"requestId": request_id})
            except _CommandError:
                # A cancelled request can have headers but no readable body.
                continue
            raw = result.get("body")
            if not isinstance(raw, str):
                continue
            try:
                if result.get("base64Encoded"):
                    if len(raw) > 4 * ((MAX_BODY + 2) // 3):
                        continue
                    body = base64.b64decode(raw, validate=True)
                else:
                    if len(raw) > MAX_BODY:
                        continue
                    body = raw.encode("utf-8")
            except ValueError:
                continue
            if len(body) <= MAX_BODY:
                capture.bodies[request_id] = replace(item, body=body)
                responses.append(capture.bodies[request_id])
        return tuple(responses)

    def _evaluate(self, expression: str, *, await_promise: bool = False) -> object:
        params: Json = {"expression": expression, "returnByValue": True}
        if await_promise:
            params["awaitPromise"] = True
        result = self.call("Runtime.evaluate", params)
        if "exceptionDetails" in result:
            raise _CommandError
        return result["result"].get("value")

    def _page(self, capture: _Capture, evaluate: str | None = None) -> PageSnapshot:
        evaluated = self._evaluate(evaluate, await_promise=True) if evaluate else None
        page = self._evaluate(_PAGE_INFO)
        if not isinstance(page, dict):
            raise _CommandError
        cookies = self.call("Network.getCookies", {"urls": [page["url"]]})
        values = {item["name"]: item["value"] for item in cookies["cookies"]}
        return PageSnapshot(page["url"], page["title"], page["text"][:8000], page["html"][:16000],
                            values, self._bodies(capture), evaluated=evaluated)

    def _locate(self, step: BrowserStep, recheck: Callable[[], None]) -> Json | None:
        limit = step.timeout_seconds
        if limit is None and step.optional:
            limit = 1.0
        end = self.deadline if limit is None else min(self.deadline, time.monotonic() + limit)
        next_check = time.monotonic() + 0.5
        expression = f"({_LOCATE})({json.dumps(step.selector)}, {json.dumps(step.action == 'attach_files')})"
        if step.action == "scroll_top":
            expression = f"({_SCROLL_TOP})({json.dumps(step.selector)})"
        while True:
            if not self.committed and time.monotonic() >= next_check:
                # A late redirect, challenge or already-active state can replace the expected button.
                recheck()
                next_check = time.monotonic() + 0.5
            point = self._evaluate(expression)
            if isinstance(point, dict):
                return point
            remaining = end - time.monotonic()
            if remaining <= 0.1:
                if step.optional:
                    return None
                raise BrowserError("unavailable", says="Expected browser element did not appear",
                                   committed=self.committed)
            time.sleep(min(0.1, remaining / 2))

    def _step(self, step: BrowserStep, recheck: Callable[[], None]) -> bool:
        if step.action not in {"wait_selector", "click", "insert_text", "attach_files", "scroll_top"}:
            raise _CommandError
        point = self._locate(step, recheck)
        if point is None:
            return False
        if step.action in {"wait_selector", "scroll_top"}:
            return True
        if not self.committed and (step.commit or step.preflight_evaluate):
            recheck()
        if step.action == "attach_files":
            files = [{"name": file.name, "mime": file.mime, "data": base64.b64encode(file.data).decode("ascii")}
                     for file in step.files]
            self._evaluate(f"({_ATTACH})({json.dumps(step.selector)}, {json.dumps(files)})")
            return True
        mouse = {"x": point["x"], "y": point["y"], "button": "left", "clickCount": 1}
        # A disconnect on mousePressed is already ambiguous. Never retry that send.
        if step.commit:
            self.committed = True
        for event in ("mousePressed", "mouseReleased"):
            self.call("Input.dispatchMouseEvent", {**mouse, "type": event})
        if step.action == "insert_text":
            # Native input targets the focused field, which can change when a modal opens.
            if step.preflight_evaluate and self._evaluate(f"({_FOCUSED})({json.dumps(step.selector)})") is not True:
                recheck()
                raise BrowserError("unavailable", "Browser editor lost focus", committed=self.committed)
            self.call("Input.insertText", {"text": step.text})
        return True

    def snapshot(self, url: str, capture: _Capture, steps: tuple[BrowserStep, ...] | None = None,
                 preflight: Callable[[PageSnapshot], None] | None = None,
                 evaluate: str | None = None) -> PageSnapshot:
        target = self.call("Target.createTarget", {"url": "about:blank"})["targetId"]
        deadline = self.deadline
        try:
            # Leave time to send closeTarget even if a session command times out.
            self.deadline -= min(0.1, _remaining(deadline) * 0.05)
            attached = self.call("Target.attachToTarget", {"targetId": target, "flatten": True})
            self.session_id = attached["sessionId"]
            if not isinstance(self.session_id, str) or not self.session_id:
                raise ValueError
            self.call("Network.enable")
            self.call("Page.enable")
            self.capture = capture
            navigation = self.call("Page.navigate", {"url": url})
            # Chrome can still render a challenge page after an HTTP error.
            error = navigation.get("errorText")
            if error and error != "net::ERR_HTTP_RESPONSE_CODE_FAILURE":
                raise _CommandError
            skipped: list[int] = []
            if steps is not None:
                until = time.monotonic() + min(3.0, _remaining(self.deadline) * 0.25)
                with suppress(TimeoutError):
                    while not capture.loaded:
                        self._receive(until)
                preliminary = self._page(capture)
                if preflight is not None:
                    preflight(preliminary)

                def recheck() -> None:
                    if preflight is not None:
                        current = self._page(capture, step.preflight_evaluate)
                        if current != preliminary:
                            preflight(current)

                for index, step in enumerate(steps):
                    if not self._step(step, recheck):
                        skipped.append(index)
            self._wait(capture)
            page = self._page(capture, evaluate)
            return replace(page, committed=self.committed, skipped_steps=tuple(skipped)) if steps is not None else page
        except _RateLimited as stop:
            return PageSnapshot(url, "", "", "", {}, (stop.response,), self.committed if steps is not None else None)
        finally:
            self.capture = None
            self.session_id = None
            self.deadline = min(deadline, time.monotonic() + 1.0)
            with suppress(Exception):
                self.call("Target.closeTarget", {"targetId": target})


class CdpDriver:
    def __init__(self, cdp_url: str) -> None:
        self.cdp_url = cdp_url

    def close(self) -> None:
        """Each open_page already releases its socket and temporary target."""

    def open_page(self, url: str, *, wait_patterns: tuple[str, ...] = (),
                  timeout_seconds: float = 30.0, capture_patterns: tuple[str, ...] = (),
                  evaluate: str | None = None) -> PageSnapshot:
        return self._visit(url, None, wait_patterns, timeout_seconds, capture_patterns, None, evaluate)

    def run_steps(self, url: str, steps: tuple[BrowserStep, ...], *,
                  wait_patterns: tuple[str, ...] = (), timeout_seconds: float = 30.0,
                  capture_patterns: tuple[str, ...] = (),
                  preflight: Callable[[PageSnapshot], None] | None = None,
                  evaluate: str | None = None) -> PageSnapshot:
        return self._visit(url, steps, wait_patterns, timeout_seconds, capture_patterns, preflight, evaluate)

    def _visit(self, url: str, steps: tuple[BrowserStep, ...] | None, wait_patterns: tuple[str, ...],
               timeout_seconds: float, capture_patterns: tuple[str, ...],
               preflight: Callable[[PageSnapshot], None] | None, evaluate: str | None = None) -> PageSnapshot:
        deadline = time.monotonic() + timeout_seconds
        cdp = None
        try:
            endpoint = _endpoint(self.cdp_url, deadline)
            host = endpoint.hostname
            if not host:
                raise ValueError
            with ExitStack() as stack:
                sock = socket.create_connection((host, _port(endpoint)), timeout=_remaining(deadline))
                stack.callback(sock.close)
                if endpoint.scheme == "wss":
                    context = ssl.create_default_context()
                    sock.settimeout(_remaining(deadline))
                    sock = context.wrap_socket(sock, server_hostname=host)
                    stack.callback(sock.close)
                ws = _WebSocket(sock)
                ws.handshake(endpoint, deadline)
                stack.callback(ws.close, deadline)
                cdp = _Cdp(ws, deadline)
                return cdp.snapshot(url, _Capture(wait_patterns, capture_patterns), steps, preflight, evaluate)
        except BrowserError:
            raise
        except TimeoutError:
            raise BrowserError("timeout", says="Browser connection or navigation timed out",
                               committed=cdp is not None and cdp.committed) from None
        except Exception:
            # Transport and protocol errors can contain endpoint URLs or page data.
            raise BrowserError("unavailable", says="Browser connection or page unavailable",
                               committed=cdp is not None and cdp.committed) from None
