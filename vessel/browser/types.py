"""In-memory browser captures and sanitized failures."""

from dataclasses import dataclass, field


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


class BrowserError(Exception):
    def __init__(self, kind: str, says: str = "", *, status: int | None = None,
                 url: str = "", cost_usd: float = 0.0) -> None:
        self.kind = kind
        self.status = status
        self.says = says[:2000]
        self.url = url
        self.cost_usd = cost_usd
        super().__init__(self.says)
