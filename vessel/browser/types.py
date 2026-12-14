"""In-memory browser captures and sanitized failures."""

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class BrowserFile:
    name: str
    mime: str
    data: bytes = field(repr=False)


@dataclass(frozen=True)
class BrowserStep:
    action: str
    selector: str
    text: str = ""
    files: tuple[BrowserFile, ...] = ()
    optional: bool = False
    commit: bool = False
    timeout_seconds: float | None = None
    preflight_evaluate: str | None = None


@dataclass(frozen=True)
class CapturedResponse:
    url: str = field(repr=False)
    status: int
    content_type: str
    body: bytes = field(repr=False)


@dataclass(frozen=True, repr=False)
class PageSnapshot:
    url: str
    title: str
    text: str
    html_excerpt: str
    cookies: dict[str, str]
    responses: tuple[CapturedResponse, ...] = ()
    committed: bool | None = None
    skipped_steps: tuple[int, ...] = field(default=(), kw_only=True)
    evaluated: Any = None


class BrowserError(Exception):
    def __init__(self, kind: str, says: str = "", *, status: int | None = None,
                 url: str = "", cost_usd: float = 0.0, committed: bool = False,
                 code: int | None = None, target: str | None = None) -> None:
        self.kind = kind
        self.committed = committed
        self.code = code
        self.target = target
        self.status = status
        self.says = says[:2000]
        self.url = url
        self.cost_usd = cost_usd
        super().__init__(self.says)
