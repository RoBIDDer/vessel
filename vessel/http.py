"""Replaceable HTTP transport; HTTP failures remain ordinary responses."""

from __future__ import annotations

from dataclasses import dataclass
from email.message import Message
from typing import Any, Protocol
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes
    set_cookies: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "headers", {key.lower(): value for key, value in self.headers.items()})


class TransportError(Exception):
    """A connection or response read failed with an unknown outcome."""


class Transport(Protocol):
    def request(self, method: str, url: str, headers: dict[str, str],
                body: bytes | None, timeout: float) -> HttpResponse: ...


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req: Request, fp: Any, code: int, msg: str,
                         headers: Message, newurl: str) -> None:
        return None


class UrllibTransport:
    def __init__(self) -> None:
        self.opener = build_opener(_NoRedirect())

    def request(self, method: str, url: str, headers: dict[str, str],
                body: bytes | None, timeout: float) -> HttpResponse:
        try:
            request = Request(url, data=body, headers=headers, method=method)
            try:
                response = self.opener.open(request, timeout=timeout)
            except HTTPError as error:
                response = error
            with response:
                # Some injected openers use a plain mapping instead of email.message.Message.
                get_all = getattr(response.headers, "get_all", None)
                cookies = tuple(get_all("Set-Cookie") or ()) if get_all else tuple(
                    value for key, value in response.headers.items() if key.lower() == "set-cookie")
                return HttpResponse(response.code, dict(response.headers.items()), response.read(), cookies)
        except Exception as error:
            raise TransportError(type(error).__name__) from None
