"""Global and platform-qualified target stops with unknown-error escalation."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from vessel.config import BackoffConfig
from vessel.core.state import StateStore
from vessel.types import BackoffSignal, Json, aware


class Backoff:
    def __init__(self, store: StateStore, config: BackoffConfig) -> None:
        self.store = store
        self.config = config

    @property
    def data(self) -> Json:
        return self.store.data["backoff"]

    def paused(self, now: datetime) -> bool:
        until = self.data.get("until")
        return bool(until and aware(datetime.fromisoformat(until)) > aware(now))

    def stopped(self, platform: str, target: str, now: datetime) -> bool:
        targets = self.data.get("targets", {})
        key = f"{platform}:{target}"
        if key not in targets:
            return False
        until = targets[key]
        return until is None or aware(datetime.fromisoformat(until)) > aware(now)

    def apply(self, signal: BackoffSignal, platform: str, now: datetime) -> None:
        aware(now)
        if signal.kind == "none":
            return
        if signal.kind == "global_pause":
            if signal.until is None:
                raise ValueError("Global pause requires an expiry")
            until = aware(signal.until)
            previous = self.data.get("until")
            if previous:
                until = max(until, datetime.fromisoformat(previous))
            self.data["until"] = until.isoformat()
        elif signal.kind in {"target_stop", "permanent"}:
            if not signal.target or (signal.kind == "target_stop" and signal.until is None):
                raise ValueError("Target stop requires a target and expiry")
            until = None if signal.kind == "permanent" else aware(signal.until).isoformat()
            key = f"{platform}:{signal.target}"
            targets = self.data.setdefault("targets", {})
            if key not in targets or targets[key] is not None:
                previous = targets.get(key)
                if until is not None and previous is not None:
                    until = max(datetime.fromisoformat(until), datetime.fromisoformat(previous)).isoformat()
                targets[key] = until
        else:
            window = timedelta(minutes=self.config.unknown_window_minutes)
            errors = [stamp for stamp in self.data.get("unknown", [])
                      if now - aware(datetime.fromisoformat(stamp)) <= window]
            errors.append(now.isoformat())
            if len(errors) >= 2:
                self.apply(BackoffSignal("global_pause", until=now + timedelta(minutes=self.config.unknown_pause_minutes)), platform, now)
                errors = []
            self.data["unknown"] = errors
        self.store.save()

    def action(self, signal: BackoffSignal, platform: str, now: datetime, zone: ZoneInfo) -> str:
        if self.paused(now):
            until = aware(datetime.fromisoformat(self.data["until"])).astimezone(zone)
            return f"runtime paused until {until.isoformat()}"
        if signal.kind in {"target_stop", "permanent"}:
            until = self.data["targets"][f"{platform}:{signal.target}"]
            ending = "permanently" if until is None else f"until {aware(datetime.fromisoformat(until)).astimezone(zone).isoformat()}"
            return f"target {signal.target} stopped {ending}"
        if signal.kind == "unknown":
            return ("counted as an unexplained error; a second one within "
                    f"{self.config.unknown_window_minutes:g} minutes pauses the runtime")
        return "none"

    def notice(self, signal: BackoffSignal, platform: str, origin: str, now: datetime, action: str) -> None:
        cutoff = aware(now) - timedelta(days=7)
        notices = [item for item in self.store.data["platform_notices"]
                   if aware(datetime.fromisoformat(item["ts"])) >= cutoff]
        notices.append({"ts": now.isoformat(), "platform": platform, "origin": origin, "status": signal.status,
                        "says": signal.says[:500], "action": action, "target": signal.target, "person": signal.person})
        notices.sort(key=lambda item: aware(datetime.fromisoformat(item["ts"])))
        self.store.data["platform_notices"] = notices[-20:]
        self.store.save()

