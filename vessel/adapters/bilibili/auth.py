"""Local, read-only login credentials. QR login and Set-Cookie behavior informed
by c1overzz/dsh-bili-scroll and AGI_Ananas/bilibili-mcp (both MIT).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
import logging
from pathlib import Path
import re
from typing import TYPE_CHECKING, Callable

from vessel.adapters.bilibili.qr import render_terminal
from vessel.core.state import write_json
from vessel.types import Json, aware

if TYPE_CHECKING:
    from vessel.adapters.bilibili.client import BilibiliClient

log = logging.getLogger(__name__)
COOKIE_NAMES = ("SESSDATA", "DedeUserID", "buvid3")
POLL_STATES = {86101: "waiting", 86090: "scanned", 86038: "expired", 0: "ok"}


def is_expired(cred: Json, now: datetime) -> bool:
    return cred.get("expires_at") is not None and aware(datetime.fromisoformat(cred["expires_at"])) <= aware(now)


def days_remaining(cred: Json, now: datetime) -> int | None:
    if cred.get("expires_at") is None:
        return None
    expires = aware(datetime.fromisoformat(cred["expires_at"]))
    return max(0, int((expires - aware(now)).total_seconds() // 86400))


def masked_uid(uid: str) -> str:
    return "***" + uid[-4:] if len(uid) > 4 and uid.isascii() and uid.isdigit() else "****"


def cookie_value(value: object) -> str:
    if isinstance(value, str) and re.fullmatch(r"[!-~]+", value) and ";" not in value:
        return value
    return ""


def _expiry(attributes: dict[str, str], now: datetime) -> str | None:
    if "max-age" in attributes:
        try:
            return (now + timedelta(seconds=int(attributes["max-age"]))).isoformat()
        except (ValueError, OverflowError):
            pass
    if "expires" in attributes:
        try:
            stamp = parsedate_to_datetime(attributes["expires"])
            return aware(stamp).astimezone(timezone.utc).isoformat()
        except (ValueError, TypeError, OverflowError):
            pass
    return None


def credentials(headers: tuple[str, ...], now: datetime) -> Json:
    now = aware(now).astimezone(timezone.utc)
    cred: Json = {"sessdata": "", "dedeuserid": "", "buvid3": "", "expires_at": None,
                  "logged_in_at": now.isoformat()}
    for header in headers:
        pair, *attributes = header.split(";")
        name, _, value = pair.strip().partition("=")
        # Discard bili_jct and all other cookies before constructing the credential.
        if name not in COOKIE_NAMES:
            continue
        cred[name.lower()] = cookie_value(value.strip('"'))
        if name == "SESSDATA":
            fields = {}
            for attribute in attributes:
                key, _, val = attribute.strip().partition("=")
                fields[key.lower()] = val.strip()
            cred["expires_at"] = _expiry(fields, now)
    if not cred["sessdata"]:
        raise ValueError("Bilibili login did not return a session cookie")
    return cred


class BilibiliAuth:
    def __init__(self, data_dir: Path, client: BilibiliClient) -> None:
        self.path = data_dir / "bilibili_login.json"
        self.client = client

    def load(self) -> Json | None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or not cookie_value(raw.get("sessdata")):
                raise ValueError
            if raw.get("expires_at") is not None:
                aware(datetime.fromisoformat(raw["expires_at"]))
            cred = {name.lower(): cookie_value(raw.get(name.lower())) for name in COOKIE_NAMES}
            self.client.remember_cookies(cred)
            return {**cred, "expires_at": raw.get("expires_at"), "logged_in_at": raw.get("logged_in_at")}
        except FileNotFoundError:
            return None
        except (ValueError, TypeError, OSError, RecursionError, OverflowError):
            log.info("action=bilibili_login_invalid")
            return None

    def logout(self) -> bool:
        try:
            self.path.unlink()
            return True
        except FileNotFoundError:
            return False

    def login(self, printer: Callable[[str], object], *, sleep: Callable[[float], object],
              timeout_seconds: float = 180, poll_interval: float = 2.0) -> bool:
        if poll_interval <= 0:
            raise ValueError("Invalid polling interval")
        info, _ = self.client.passport("generate")
        url, key = info.get("url"), info.get("qrcode_key")
        if not isinstance(url, str) or not url.isprintable() or not isinstance(key, str) or not key:
            raise ValueError("Invalid Bilibili QR login response")
        printer("Scan with the Bilibili app and select long-term login.")
        printer(render_terminal(url))
        printer(url)
        deadline = self.client.monotonic() + timeout_seconds
        # Bound scheduled time as well, including when sleep is a no-op in offline callers.
        remaining = timeout_seconds
        scanned = False
        while remaining > 0:
            remaining = min(remaining, deadline - self.client.monotonic())
            if remaining <= 0:
                break
            delay = min(poll_interval, remaining)
            sleep(delay)
            remaining -= delay
            if delay < poll_interval or self.client.monotonic() >= deadline:
                break
            data, cookies = self.client.passport("poll", key, deadline=deadline)
            code = data.get("code")
            state = POLL_STATES.get(code, "unknown") if type(code) is int else "unknown"
            if state == "ok":
                cred = credentials(cookies, self.client.clock())
                self.client.remember_cookies(cred)
                if not cred["buvid3"]:
                    cred["buvid3"] = self.client.fingerprint(login=True)
                write_json(self.path, cred)
                return True
            if state == "scanned" and not scanned:
                printer("QR code scanned. Confirm login in the app.")
                scanned = True
            if state in {"expired", "unknown"}:
                printer("QR code expired." if state == "expired" else "Unknown Bilibili login status.")
                return False
        printer("Bilibili login timed out.")
        return False
