"""Rate limits, per-wake accounting and blocking signals shared by browser adapters."""

from __future__ import annotations

import re
import time
from typing import Callable, Iterable
from urllib.parse import quote, quote_plus, unquote, urlsplit

from vessel.browser.types import BrowserError, BrowserStep, PageSnapshot
from vessel.interfaces import BrowserDriver


_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def redact_secrets(text: str, secrets: Iterable[str]) -> str:
    text = _CONTROLS.sub("", text)
    forms: set[str] = set()
    for secret in secrets:
        for raw in (secret, unquote(secret)):
            if raw:
                forms.update((_CONTROLS.sub("", raw), quote(raw), quote(raw, safe=""), quote_plus(raw)))
    forms.discard("")
    for value in sorted(forms, key=len, reverse=True):
        if "%" in value:
            text = re.sub(re.escape(value), "[redacted]", text, flags=re.IGNORECASE)
        else:
            text = text.replace(value, "[redacted]")
    return text[:2000]


def _safe_url(url: str, secrets: Iterable[str]) -> str:
    try:
        parts = urlsplit(url)
        safe = parts._replace(netloc=parts.netloc.rsplit("@", 1)[-1], query="", fragment="").geturl()
    except ValueError:
        return ""
    return redact_secrets(safe, secrets)


def check_block(snapshot: PageSnapshot, *, login_paths: tuple[str, ...], challenge_paths: tuple[str, ...],
                challenge_markers: tuple[str, ...], secrets: Iterable[str] = ()) -> None:
    url = _safe_url(snapshot.url, secrets)
    if any(response.status == 429 for response in snapshot.responses):
        raise BrowserError("rate_limited", status=429, says="Rate limited by platform (HTTP 429)", url=url)
    path = urlsplit(snapshot.url).path.lower()
    if path.startswith(login_paths):
        raise BrowserError("auth", says="Browser session is not logged in", url=url)
    if path.startswith(challenge_paths):
        raise BrowserError("challenge", says="Account verification or challenge required", url=url)
    for field in (snapshot.title, snapshot.text, snapshot.html_excerpt):
        lowered = field.lower()
        if any(marker.lower() in lowered for marker in challenge_markers):
            raise BrowserError("challenge", says="Challenge or restriction page detected", url=url)


class PacedBrowser:
    def __init__(self, driver: BrowserDriver, *, max_operations_per_wake: int | None = None,
                 min_interval_seconds: float = 3.0, timeout_seconds: float = 30.0,
                 monotonic: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], object] = time.sleep) -> None:
        self.driver = driver
        self.max_operations_per_wake = max_operations_per_wake
        self.min_interval_seconds = min_interval_seconds
        self.timeout_seconds = timeout_seconds
        self.monotonic = monotonic
        self.sleep = sleep
        self.operations_used = 0
        self.last_operation_monotonic: float | None = None
        self._secrets: set[str] = set()

    def reset_wake(self) -> None:
        self.operations_used = 0

    def remember_cookies(self, cookies: dict[str, str]) -> None:
        for value in cookies.values():
            # Quoted cookie values can surface unquoted in browser diagnostics.
            for raw in (value, unquote(value).strip('"')):
                if len(raw) >= 4:
                    self._secrets.add(raw)

    def clean(self, text: str) -> str:
        return redact_secrets(text, self._secrets)

    def open_page(self, url: str, *, wait_patterns: tuple[str, ...] = (), capture_patterns: tuple[str, ...] = (),
                  login_paths: tuple[str, ...] = (), challenge_paths: tuple[str, ...] = (),
                  challenge_markers: tuple[str, ...] = (), count_quota: bool = True,
                  secrets: Iterable[str] = (), evaluate: str | None = None) -> PageSnapshot:
        return self._visit(url, None, wait_patterns, capture_patterns, login_paths, challenge_paths,
                           challenge_markers, None, count_quota, secrets, evaluate)

    def run_steps(self, url: str, steps: tuple[BrowserStep, ...], *, wait_patterns: tuple[str, ...] = (),
                  capture_patterns: tuple[str, ...] = (), login_paths: tuple[str, ...] = (),
                  challenge_paths: tuple[str, ...] = (), challenge_markers: tuple[str, ...] = (),
                  preflight: Callable[[PageSnapshot], None] | None = None, count_quota: bool = True,
                  secrets: Iterable[str] = (), evaluate: str | None = None) -> PageSnapshot:
        return self._visit(url, steps, wait_patterns, capture_patterns, login_paths, challenge_paths,
                           challenge_markers, preflight, count_quota, secrets, evaluate)

    def _visit(self, url: str, steps: tuple[BrowserStep, ...] | None, wait_patterns: tuple[str, ...],
               capture_patterns: tuple[str, ...], login_paths: tuple[str, ...], challenge_paths: tuple[str, ...],
               challenge_markers: tuple[str, ...], preflight: Callable[[PageSnapshot], None] | None,
               count_quota: bool, secrets: Iterable[str], evaluate: str | None = None) -> PageSnapshot:
        if (count_quota and self.max_operations_per_wake is not None
                and self.operations_used >= self.max_operations_per_wake):
            raise BrowserError("quota_exceeded", says="Browser operation limit reached for this wake")
        if self.last_operation_monotonic is not None:
            elapsed = self.monotonic() - self.last_operation_monotonic
            if elapsed < self.min_interval_seconds:
                self.sleep(self.min_interval_seconds - elapsed)
        if count_quota:
            self.operations_used += 1
        self.last_operation_monotonic = self.monotonic()
        hidden = set(secrets)
        committed = False

        def inspect(page: PageSnapshot) -> None:
            self.remember_cookies(page.cookies)
            check_block(page, login_paths=login_paths, challenge_paths=challenge_paths,
                        challenge_markers=challenge_markers, secrets=self._secrets | hidden)

        def wrapped_preflight(page: PageSnapshot) -> None:
            inspect(page)
            if preflight is not None:
                preflight(page)

        try:
            if steps is None:
                snapshot = self.driver.open_page(url, wait_patterns=wait_patterns, timeout_seconds=self.timeout_seconds,
                                                 capture_patterns=capture_patterns, evaluate=evaluate)
            else:
                snapshot = self.driver.run_steps(url, steps, wait_patterns=wait_patterns,
                                                 timeout_seconds=self.timeout_seconds,
                                                 capture_patterns=capture_patterns, preflight=wrapped_preflight,
                                                 evaluate=evaluate)
                committed = (snapshot.committed if snapshot.committed is not None
                             else any(step.commit for step in steps))
            inspect(snapshot)
            return snapshot
        except BrowserError as error:
            hidden.update(self._secrets)
            raise BrowserError(error.kind, status=error.status, says=redact_secrets(error.says, hidden),
                               url=_safe_url(error.url, hidden), cost_usd=error.cost_usd, code=error.code,
                               target=error.target, committed=committed or error.committed) from None
        except Exception as error:
            raise BrowserError("unavailable", says=self.clean(type(error).__name__), committed=committed) from None
