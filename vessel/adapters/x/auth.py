"""OAuth2 PKCE credentials with atomic rotation under a separate file lock."""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import secrets
import time
from types import TracebackType
from typing import Callable, Self
from urllib.parse import parse_qs, urlencode, urlsplit

from vessel.adapters.x.errors import XError, redact
from vessel.core.state import private_mode, write_json
from vessel.http import Transport, TransportError, UrllibTransport
from vessel.types import Json, aware

SCOPES = "tweet.read tweet.write users.read like.read like.write dm.read dm.write media.write offline.access"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class TokenLock:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.fd: int | None = None

    def __enter__(self) -> Self:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
            private_mode(self.path)
            deadline = time.monotonic() + 30
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt

                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise XError(says="X token lock timed out", auth_failed=True) from None
                    time.sleep(0.05)
        except BaseException:
            os.close(fd)
            raise
        self.fd = fd
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 traceback: TracebackType | None) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


class XAuth:
    def __init__(self, settings: Json, data_dir: Path, client_id: str, client_secret: str,
                 transport: Transport | None = None, *, clock: Callable[[], datetime] = utcnow) -> None:
        self.settings = settings
        self.path = data_dir / "x_tokens.json"
        self.pending_path = data_dir / "x_pending_auth.json"
        self.lock_path = data_dir / "x_tokens.lock"
        self.client_id = client_id
        self.client_secret = client_secret
        self.transport = transport if transport is not None else UrllibTransport()
        self.clock = clock
        self.tokens: Json = {}
        self.secrets = [client_secret]

    def read_tokens(self) -> Json:
        if not self.path.exists():
            raise XError(says="no X tokens; run x-auth", auth_failed=True)
        try:
            tokens = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(tokens, dict) or not isinstance(tokens.get("access_token"), str) or not tokens["access_token"]:
                raise ValueError
            aware(datetime.fromisoformat(tokens["expires_at"]))
        except (OSError, ValueError, KeyError, TypeError):
            raise XError(says="invalid X token file; run x-auth", auth_failed=True) from None
        self.tokens = tokens
        self.secrets.extend(value for key in ("access_token", "refresh_token") if isinstance(value := tokens.get(key), str))
        # Keep values only in memory for redaction, including recently rotated tokens.
        self.secrets = list(dict.fromkeys(self.secrets))
        return tokens

    def init(self) -> str:
        verifier = secrets.token_urlsafe(64)[:96]
        state = secrets.token_urlsafe(24)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
        write_json(self.pending_path, {"verifier": verifier, "state": state, "created": aware(self.clock()).isoformat()})
        return self.settings.get("authorize_url", "https://x.com/i/oauth2/authorize") + "?" + urlencode({
            "response_type": "code", "client_id": self.client_id,
            "redirect_uri": self.settings.get("redirect_uri", "http://127.0.0.1:8765/callback"),
            "scope": SCOPES, "state": state, "code_challenge": challenge, "code_challenge_method": "S256"})

    def _exchange(self, fields: dict[str, str], old: Json, now: datetime) -> Json:
        path = "/2/oauth2/token"
        basic = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode("utf-8")).decode("ascii")
        sensitive = self.secrets + [basic, *fields.values()]
        try:
            response = self.transport.request("POST", self.settings.get("base_url", "https://api.x.com").rstrip("/") + path,
                {"Authorization": "Basic " + basic, "Content-Type": "application/x-www-form-urlencoded"},
                urlencode(fields).encode("ascii"), self.settings.get("timeout_seconds", 30))
        except TransportError as error:
            raise XError(says=f"no response from X ({type(error).__name__})", path=path) from None
        says = redact(response.body.decode("utf-8", errors="replace"), sensitive)
        if not 200 <= response.status < 300:
            raise XError(response.status, says, response.headers, path, auth_failed=400 <= response.status < 500)
        try:
            tokens = json.loads(response.body)
            if not isinstance(tokens, dict) or not isinstance(tokens.get("access_token"), str) or not tokens["access_token"]:
                raise ValueError
            expires = tokens.get("expires_in", 7200)
            if isinstance(expires, bool) or not isinstance(expires, (int, float)) or not math.isfinite(expires) or expires < 0:
                raise ValueError
            tokens["expires_at"] = (aware(now) + timedelta(seconds=expires)).isoformat()
            if not tokens.get("refresh_token") and old.get("refresh_token"):
                tokens["refresh_token"] = old["refresh_token"]
        except (ValueError, TypeError, OverflowError):
            raise XError(response.status, "unparsable response from X", path=path, unparsable=True) from None
        write_json(self.path, tokens)
        self.tokens = tokens
        self.secrets.extend(value for key in ("access_token", "refresh_token") if isinstance(value := tokens.get(key), str))
        return tokens

    def paste(self, url: str) -> str:
        query = parse_qs(urlsplit(url.strip()).query)
        if "error" in query:
            raise ValueError("Authorization was rejected; run x-auth init again")
        try:
            pending = json.loads(self.pending_path.read_text(encoding="utf-8"))
            state = query.get("state", [""])
            code = query.get("code", [""])
            if len(state) != 1 or len(code) != 1 or not code[0] or not secrets.compare_digest(state[0], pending["state"]):
                raise ValueError
            verifier = pending["verifier"]
            if not isinstance(verifier, str):
                raise ValueError
        except (OSError, ValueError, KeyError, TypeError):
            raise ValueError("Authorization state mismatch; run x-auth init again") from None
        with TokenLock(self.lock_path):
            tokens = self._exchange({"grant_type": "authorization_code", "code": code[0],
                "redirect_uri": self.settings.get("redirect_uri", "http://127.0.0.1:8765/callback"),
                "code_verifier": verifier, "client_id": self.client_id}, {}, self.clock())
            self.pending_path.unlink(missing_ok=True)
        return self.safe_scope(tokens)

    def token(self, *, force: bool = False, rejected_token: str | None = None) -> str:
        tokens = self.read_tokens()
        if not force and aware(datetime.fromisoformat(tokens["expires_at"])) - aware(self.clock()) > timedelta(seconds=120):
            return tokens["access_token"]
        with TokenLock(self.lock_path):
            tokens = self.read_tokens()
            if ((not force and aware(datetime.fromisoformat(tokens["expires_at"])) - aware(self.clock()) > timedelta(seconds=120)) or
                (force and rejected_token is not None and tokens["access_token"] != rejected_token)):
                return tokens["access_token"]
            if not isinstance(tokens.get("refresh_token"), str) or not tokens["refresh_token"]:
                raise XError(says="no X refresh token; run x-auth", auth_failed=True)
            tokens = self._exchange({"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"],
                                     "client_id": self.client_id}, tokens, self.clock())
            return tokens["access_token"]

    def safe_scope(self, tokens: Json) -> str:
        return redact(str(tokens.get("scope", "")), self.secrets)

    def status(self) -> str:
        if not self.path.exists():
            return "X: no token file"
        tokens = self.read_tokens()
        seconds = int((aware(datetime.fromisoformat(tokens["expires_at"])) - aware(self.clock())).total_seconds())
        refresh = "yes" if tokens.get("refresh_token") else "no"
        return f"X: token file present; expires in {seconds} s; refresh token: {refresh}; scope: {self.safe_scope(tokens)}"
