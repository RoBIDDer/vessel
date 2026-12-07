from __future__ import annotations

from io import BytesIO
from email.message import Message
from types import SimpleNamespace
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import BaseHandler, ProxyHandler, Request
from urllib.response import addinfourl

import pytest

from vessel import http
from vessel.http import HttpResponse, TransportError, UrllibTransport


def test_success_reads_body_and_passes_request(monkeypatch: pytest.MonkeyPatch) -> None:
    class SuccessfulResponse(BytesIO):
        code = 200
        headers = {"Content-Type": "application/json"}

    def opened(request: Any, *, timeout: float) -> SuccessfulResponse:
        assert request.get_method() == "POST" and request.data == b"{}" and timeout == 3
        assert request.get_header("X-example") == "example"
        return SuccessfulResponse(b"{}")

    monkeypatch.setattr(http, "build_opener", lambda *handlers: SimpleNamespace(open=opened))
    assert UrllibTransport().request("POST", "https://llm.example.invalid", {"X-Example": "example"}, b"{}", 3) == HttpResponse(200, {"content-type": "application/json"}, b"{}")


def test_http_error_is_a_response_and_headers_are_lowercase(monkeypatch: pytest.MonkeyPatch) -> None:
    def open_error(request: Any, *, timeout: float) -> None:
        assert request.full_url == "https://llm.example.invalid/v1"
        assert timeout == 7
        raise HTTPError(request.full_url, 429, "fictional response", {"Retry-After": "4"}, BytesIO(b"limited"))

    monkeypatch.setattr(http, "build_opener", lambda *handlers: SimpleNamespace(open=open_error))
    result = UrllibTransport().request("POST", "https://llm.example.invalid/v1", {}, b"{}", 7)
    assert result == HttpResponse(429, {"retry-after": "4"}, b"limited")


@pytest.mark.parametrize("failure", [URLError("fictional-secret-marker"), TimeoutError("fictional-secret-marker")])
def test_connection_errors_do_not_include_details(monkeypatch: pytest.MonkeyPatch, failure: Exception) -> None:
    def broken(*args: Any, **kwargs: Any) -> None:
        raise failure

    monkeypatch.setattr(http, "build_opener", lambda *handlers: SimpleNamespace(open=broken))
    with pytest.raises(TransportError) as error:
        UrllibTransport().request("GET", "https://llm.example.invalid", {}, None, 1)
    assert str(error.value) == type(failure).__name__


def test_interrupted_read_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    class BrokenResponse(BytesIO):
        code = 200
        headers: dict[str, str] = {}

        def read(self, *args: Any, **kwargs: Any) -> bytes:
            raise OSError("fictional-secret-marker")

    monkeypatch.setattr(http, "build_opener", lambda *handlers: SimpleNamespace(open=lambda *args, **kwargs: BrokenResponse()))
    with pytest.raises(TransportError, match="^OSError$"):
        UrllibTransport().request("GET", "https://llm.example.invalid", {}, None, 1)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("key_header", ["Authorization", "x-api-key", "x-goog-api-key"])
def test_redirect_returns_original_response_without_forwarding_credentials(monkeypatch: pytest.MonkeyPatch,
                                                                           status: int, key_header: str) -> None:
    requests: list[Request] = []
    source = "https://llm.example.invalid/v1"
    target = "https://redirect.example.invalid/v1"

    class FakeHTTPS(BaseHandler):
        handler_order = 400

        def https_open(self, request: Request) -> Any:
            requests.append(request)
            headers = Message()
            headers["Location"] = target
            result = addinfourl(BytesIO(b"redirect-body"), headers, request.full_url,
                                status if request.full_url == source else 200)
            result.msg = "Fictional response"
            return result

    build = http.build_opener
    monkeypatch.setattr(http, "build_opener", lambda *handlers: build(*handlers, ProxyHandler({}), FakeHTTPS()))
    result = UrllibTransport().request("POST", source, {key_header: "fictional-key"}, b"{}", 1)
    assert result == HttpResponse(status, {"location": target}, b"redirect-body")
    assert len(requests) == 1 and requests[0].full_url == source
    assert requests[0].get_header(key_header.capitalize()) == "fictional-key"
