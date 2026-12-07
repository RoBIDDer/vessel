"""Sanitized X failures shared by authorization and API requests."""

from __future__ import annotations


def redact(text: str, secrets: list[str]) -> str:
    for secret in sorted(set(secrets), key=len, reverse=True):
        if secret:
            text = text.replace(secret, "[redacted]")
    return text[:2000]


class XError(Exception):
    def __init__(self, status: int | None = None, says: str = "", headers: dict[str, str] | None = None,
                 path: str = "", *, unparsable: bool = False, auth_failed: bool = False,
                 cost_usd: float | None = None) -> None:
        self.status = status
        self.says = says[:2000]
        self.headers = {key.lower(): value for key, value in (headers or {}).items()}
        self.path = path
        self.unparsable = unparsable
        self.auth_failed = auth_failed
        self.cost_usd = cost_usd
        self.target: str | None = None
        self.person: str | None = None
        self.writes = False
        super().__init__(f"X HTTP {status if status is not None else 'unavailable'} {path}")
