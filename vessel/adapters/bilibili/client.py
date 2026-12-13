"""Paced read-only requests. Web API behavior informed by c1overzz/dsh-bili-scroll
and AGI_Ananas/bilibili-mcp (both MIT).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import time
from typing import Callable
from urllib.parse import quote, quote_plus, unquote, urlencode, urlsplit

from vessel.adapters.bilibili.auth import BilibiliAuth, COOKIE_NAMES, cookie_value, is_expired
from vessel.adapters.bilibili.wbi import extract_key, sign_params
from vessel.http import HttpResponse, Transport, TransportError, UrllibTransport
from vessel.images.common import MAX_IMAGE_BYTES
from vessel.types import Json, aware


API = "https://api.bilibili.com"
PASSPORT = "https://passport.bilibili.com/x/passport-login/web/qrcode/"
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
    "Referer": "https://www.bilibili.com/",
}
DAY = timedelta(hours=24)
UNPARSABLE = "unparsable response from Bilibili"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class BilibiliError(Exception):
    def __init__(self, status: int | None = None, says: str = "", *, code: int | None = None,
                 risk_control: bool = False, auth_expired: bool = False, not_found: bool = False,
                 unparsable: bool = False, quota_exceeded: bool = False) -> None:
        self.status = status
        self.code = code
        self.says = says[:2000]
        self.risk_control = risk_control
        self.auth_expired = auth_expired
        self.not_found = not_found
        self.unparsable = unparsable
        self.quota_exceeded = quota_exceeded
        self.cost_usd = 0.0
        super().__init__(f"Bilibili HTTP {status if status is not None else 'unavailable'}")


def require_object(value: object, status: int = 200) -> Json:
    if not isinstance(value, dict):
        raise BilibiliError(status, UNPARSABLE, unparsable=True)
    return value


def media_url(url: str, *, subtitle: bool = False) -> str:
    """Validate the entire authority before upgrading to HTTPS. No redirects or credentials."""
    try:
        if not isinstance(url, str) or re.search(r"[\s\\\x00-\x1f\x7f]", url):
            raise ValueError
        parts = urlsplit("https:" + url if url.startswith("//") else url)
        domains = (".hdslb.com", ".bilibili.com") if subtitle else (".hdslb.com",)
        if (parts.scheme not in {"http", "https"} or not parts.path or parts.path == "/"
                or not re.fullmatch(r"[a-zA-Z0-9.-]+(?::443)?", parts.netloc)
                or not parts.hostname or not parts.hostname.endswith(domains)
                or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                       for label in parts.hostname.split("."))):
            raise ValueError
        return parts._replace(scheme="https", fragment="").geturl()
    except ValueError:
        raise BilibiliError(says="Invalid Bilibili media URL", not_found=True) from None


class BilibiliClient:
    def __init__(self, settings: Json, data_dir: Path, transport: Transport | None = None, *,
                 clock: Callable[[], datetime] = utcnow, monotonic: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], object] = time.sleep) -> None:
        self.transport = transport if transport is not None else UrllibTransport()
        self.clock = clock
        self.monotonic = monotonic
        self.sleep = sleep
        self.timeout = settings.get("timeout_seconds", 30)
        self.max_requests_per_wake = settings.get("max_requests_per_wake", 60)
        self.requests_used = 0
        self.last_request_monotonic: float | None = None
        self._keys: tuple[str, str] | None = None
        self._keys_until: datetime | None = None
        self._anonymous = ""
        self._anonymous_until: datetime | None = None
        self._secrets: set[str] = set()
        self.auth = BilibiliAuth(data_dir, self)

    def reset_wake(self) -> None:
        self.requests_used = 0

    def remember_cookies(self, cred: Json) -> None:
        for name in COOKIE_NAMES:
            value = cred.get(name.lower())
            if value:
                for raw in (value, unquote(value)):
                    if raw:
                        self._secrets.update((raw, quote(raw, safe=""), quote_plus(raw), quote(raw)))

    def clean(self, text: str) -> str:
        # A CDN failure can be the first call, or login can change while a request is in flight.
        self.auth.load()
        text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
        for secret in sorted(self._secrets, key=len, reverse=True):
            if "%" in secret:
                text = re.sub(re.escape(secret), "[redacted]", text, flags=re.IGNORECASE)
            else:
                text = text.replace(secret, "[redacted]")
        return text[:2000]

    def _get(self, url: str, *, cookie: str = "", login: bool = False,
             deadline: float | None = None) -> HttpResponse:
        # Interactive login has its own three-minute deadline and runs outside wakes.
        if not login and self.requests_used >= self.max_requests_per_wake:
            raise BilibiliError(says="Bilibili request limit reached for this wake", quota_exceeded=True)
        if self.last_request_monotonic is not None:
            elapsed = self.monotonic() - self.last_request_monotonic
            if elapsed < 1.0:
                self.sleep(1.0 - elapsed)
        timeout = self.timeout
        if deadline is not None:
            timeout = min(timeout, deadline - self.monotonic())
            if timeout <= 0:
                raise BilibiliError(says="Bilibili login timed out")
        headers = HEADERS.copy()
        if cookie and url.startswith(API + "/"):
            headers["Cookie"] = cookie
        if not login:
            self.requests_used += 1
        self.last_request_monotonic = self.monotonic()
        try:
            response = self.transport.request("GET", url, headers, None, timeout)
        except TransportError:
            raise BilibiliError(says="no response from Bilibili") from None
        if not 200 <= response.status < 300:
            message = response.body.decode("utf-8", errors="replace") or f"HTTP {response.status}"
            try:
                body = json.loads(message)
            except (ValueError, RecursionError):
                body = None
            code = body.get("code") if isinstance(body, dict) else None
            if type(code) is not int:
                code = None
            if isinstance(body, dict) and body.get("message"):
                message = str(body["message"])
            raise BilibiliError(response.status, self.clean(message), code=code,
                                risk_control=response.status == 412 or code in {-412, -352})
        return response

    def _json(self, response: HttpResponse, *, allow_not_logged_in: bool = False,
              subtitle: bool = False) -> Json:
        try:
            result = require_object(json.loads(response.body), response.status)
        except (ValueError, RecursionError):
            raise BilibiliError(response.status, UNPARSABLE, unparsable=True) from None
        code = result.get("code", 0 if subtitle else None)
        if type(code) is not int:
            raise BilibiliError(response.status, UNPARSABLE, unparsable=True)
        if code != 0 and not (allow_not_logged_in and code == -101):
            message = result.get("message") or result.get("msg") or str(code)
            raise BilibiliError(response.status, self.clean(str(message)), code=code,
                                risk_control=code in {-412, -352}, auth_expired=code == -101,
                                not_found=code not in {-412, -352, -101})
        return result

    def passport(self, operation: str, key: str = "", *, deadline: float | None = None) -> tuple[Json, tuple[str, ...]]:
        params = {"qrcode_key": key} if key else {}
        params["source"] = "main-fe-header"
        response = self._get(PASSPORT + operation + "?" + urlencode(params), login=True, deadline=deadline)
        result = self._json(response)
        return require_object(result.get("data"), response.status), response.set_cookies

    def fingerprint(self, *, login: bool = False) -> str:
        try:
            result = self._json(self._get(API + "/x/frontend/finger/spi", login=login))
            value = cookie_value(require_object(result.get("data")).get("b_3"))
            self.remember_cookies({"buvid3": value})
            return value
        except BilibiliError as error:
            if error.risk_control or error.quota_exceeded:
                raise
            return ""

    def _cookie(self, cred: Json | None, *, anonymous: bool = False) -> str:
        now = aware(self.clock())
        if cred and not is_expired(cred, now):
            return "; ".join(f"{name}={cred[name.lower()]}" for name in COOKIE_NAMES if cred.get(name.lower()))
        if not anonymous:
            return ""
        if self._anonymous_until is None or now >= self._anonymous_until:
            self._anonymous = ""
            # Do not spend the last available request on an optional cookie.
            if self.requests_used + 1 < self.max_requests_per_wake:
                self._anonymous = self.fingerprint()
                self._anonymous_until = now + DAY
        return f"buvid3={self._anonymous}" if self._anonymous else ""

    def nav(self) -> Json:
        response = self._get(API + "/x/web-interface/nav", cookie=self._cookie(self.auth.load()))
        result = self._json(response, allow_not_logged_in=True)
        data = require_object(result.get("data"), response.status)
        images = require_object(data.get("wbi_img"), response.status)
        try:
            self._keys = (extract_key(images.get("img_url")), extract_key(images.get("sub_url")))
        except ValueError:
            raise BilibiliError(response.status, "invalid Bilibili WBI keys", unparsable=True) from None
        self._keys_until = aware(self.clock()) + DAY
        return data

    def request(self, path: str, params: dict[str, str | int], *, signed: bool = False) -> Json:
        if signed:
            if self._keys is None or self._keys_until is None or aware(self.clock()) >= self._keys_until:
                self.nav()
            assert self._keys is not None
            query = sign_params(params, *self._keys, int(aware(self.clock()).timestamp()))
        else:
            query = urlencode(params)
        cookie = self._cookie(self.auth.load(), anonymous=True)
        response = self._get(API + path + "?" + query, cookie=cookie)
        return require_object(self._json(response).get("data"), response.status)

    def download_subtitle(self, url: str) -> Json:
        return self._json(self._get(media_url(url, subtitle=True)), subtitle=True)

    def download_cover(self, url: str, *, original: bool = False) -> bytes:
        parts = urlsplit(media_url(url))
        if not original:
            parts = parts._replace(path=parts.path.split("@", 1)[0] + "@512w.jpg")
        response = self._get(parts.geturl())
        if len(response.body) > MAX_IMAGE_BYTES:
            raise BilibiliError(response.status, "Bilibili cover exceeds 5 MB", not_found=True)
        return response.body
