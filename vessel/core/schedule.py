"""Persisted wake plans and injectable, timezone-aware scheduling decisions."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from zoneinfo import ZoneInfo

from vessel.config import HeartbeatConfig
from vessel.core.backoff import pause_until
from vessel.core.state import StateStore
from vessel.types import Json, ToolSpec, aware

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Wake:
    at: datetime
    reason: str = "default"
    plan: Json | None = None
    platforms: tuple[str, ...] = ()


def plan_sleeps(plan: Json | None) -> bool:
    return plan is None or plan.get("sleep", True) is not False


def next_wake_tool(maximum: int) -> ToolSpec:
    return ToolSpec("next_wake", (
        "Decide how many minutes to sleep or stay awake watching for messages. "
        "With sleep: true (default), you sleep until the scheduled time. Nothing can wake you early. "
        "With sleep: false, you stay awake with notifications on. Periodic checks for new mentions, "
        "private messages and unmuted group messages wake you early if any arrive. "
        "In muted groups only mentions and replies to you wake you early. Otherwise you wake on time. "
        "You see mentions and private conversation listings when you wake. "
        "Each wake requires at least one model call. "
        f"You can choose up to {maximum} minutes from this decision. "
        "Without this tool the default heartbeat interval applies."), {
        "type": "object", "properties": {
            "minutes": {"type": "integer", "minimum": 1, "maximum": maximum},
            "sleep": {"type": "boolean", "default": True},
            "note": {"type": "string", "maxLength": 500}},
        "required": ["minutes"], "additionalProperties": False}, price_usd=0)


def set_plan(store: StateStore, args: Json, now: datetime, maximum: int,
             zone: ZoneInfo) -> str:
    aware(now)
    if set(args) - {"minutes", "sleep", "note"}:
        raise ValueError("Unknown schedule argument")
    minutes = args.get("minutes")
    sleep = args.get("sleep", True)
    note = args.get("note", "")
    if type(minutes) is not int or not 1 <= minutes <= maximum:
        raise ValueError("Invalid minutes")
    if type(sleep) is not bool or not isinstance(note, str) or len(note) > 500:
        raise ValueError("Invalid schedule arguments")
    at = now + timedelta(minutes=minutes)
    store.data["schedule"] = {"at": at.isoformat(), "minutes": minutes, "sleep": sleep,
        "note": note, "decided_at": now.isoformat(), "reason": "planned"}
    store.data["schedule_pending"] = True
    store.save()
    log.info("action=next_wake_set sleep=%s", str(sleep).lower())
    deadline = f"{at.astimezone(zone):%Y-%m-%d %H:%M} ({zone.key})"
    if sleep:
        return f"Scheduled to wake at {deadline}."
    return f"Staying awake until {deadline}; new messages will wake you early."


def planned_wake(state: Json, now: datetime, config: HeartbeatConfig, *,
                 startup: bool = False, jitter_factor: float = 1, exhausted: bool = False,
                 platforms: list[str] | None = None) -> Wake:
    aware(now)
    plan = state.get("schedule")
    if plan and not exhausted and (not startup or aware(datetime.fromisoformat(plan["at"])) > now):
        at = aware(datetime.fromisoformat(plan["at"]))
        # Persisted reasons from older versions do not change the wake deadline.
        wake = Wake(at, "planned", deepcopy(plan))
    elif startup:
        wake = Wake(now, "startup", deepcopy(plan))
    else:
        wake = Wake(now + timedelta(minutes=config.minutes * jitter_factor), "default")
    backoff = state.get("backoff", {})
    enabled = list(backoff.get("platforms", {})) if platforms is None else platforms
    pause = pause_until(backoff, enabled, now)
    if pause and not exhausted:
        if pause >= wake.at:
            wake = Wake(pause, "pause_ended", wake.plan)
    return wake


def wake_text(wake: Wake, zone: ZoneInfo, labels: dict[str, str] | None = None) -> str:
    platforms = ", ".join((labels or {}).get(name, name) for name in wake.platforms)
    source = f" on {platforms}" if platforms else ""
    reasons = {"startup": "startup (starting without a future wake plan)",
               "message": f"message (new activity arrived{source} while you were awake)",
               "default": "default (no completed wake plan; using the default interval)",
               "pause_ended": "pause_ended (the runtime pause has ended)",
               "planned": "planned (the time you chose has arrived)"}
    lines = ["Reason: " + reasons[wake.reason]]
    if wake.plan:
        plan = wake.plan
        decided = aware(datetime.fromisoformat(plan["decided_at"])).astimezone(zone)
        at = aware(datetime.fromisoformat(plan["at"])).astimezone(zone)
        if plan_sleeps(plan):
            lines.append(f"You asked at {decided:%Y-%m-%d %H:%M} to wake at {at:%Y-%m-%d %H:%M}.")
        else:
            lines.append(f"You chose at {decided:%Y-%m-%d %H:%M} to stay awake until {at:%Y-%m-%d %H:%M}.")
    if wake.plan and wake.plan.get("note"):
        lines.append("Your note: " + wake.plan["note"])
    return "\n".join(lines)
