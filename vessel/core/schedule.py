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


def next_wake_tool(maximum: int) -> ToolSpec:
    return ToolSpec("next_wake", (
        "Decide how many minutes to sleep before waking. Nothing can wake you while "
        "you sleep; you wake only when that time arrives. Mentions and private "
        "conversation listings will both be shown when you wake. "
        "Each wake requires at least one model call. "
        f"The maximum sleep is {maximum} minutes from this decision. "
        "Without this tool the default heartbeat interval applies."), {
        "type": "object", "properties": {
            "minutes": {"type": "integer", "minimum": 1, "maximum": maximum},
            "note": {"type": "string", "maxLength": 500}},
        "required": ["minutes"], "additionalProperties": False}, price_usd=0)


def set_plan(store: StateStore, args: Json, now: datetime, maximum: int,
             zone: ZoneInfo) -> str:
    aware(now)
    if set(args) - {"minutes", "note"}:
        raise ValueError("Unknown schedule argument")
    minutes = args.get("minutes")
    note = args.get("note", "")
    if type(minutes) is not int or not 1 <= minutes <= maximum:
        raise ValueError("Invalid minutes")
    if not isinstance(note, str) or len(note) > 500:
        raise ValueError("Invalid schedule arguments")
    at = now + timedelta(minutes=minutes)
    store.data["schedule"] = {"at": at.isoformat(), "minutes": minutes,
        "note": note, "decided_at": now.isoformat(), "reason": "planned"}
    store.data["schedule_pending"] = True
    store.save()
    log.info("action=next_wake_set")
    return f"Scheduled to wake at {at.astimezone(zone):%Y-%m-%d %H:%M} ({zone.key})."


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


def wake_text(wake: Wake, zone: ZoneInfo) -> str:
    reasons = {"startup": "startup (starting without a future wake plan)",
               "default": "default (no completed wake plan; using the default interval)",
               "pause_ended": "pause_ended (the runtime pause has ended)",
               "planned": "planned (the time you chose has arrived)"}
    lines = ["Reason: " + reasons[wake.reason]]
    if wake.plan:
        plan = wake.plan
        decided = aware(datetime.fromisoformat(plan["decided_at"])).astimezone(zone)
        at = aware(datetime.fromisoformat(plan["at"])).astimezone(zone)
        lines.append(f"You asked at {decided:%Y-%m-%d %H:%M} to wake at {at:%Y-%m-%d %H:%M}.")
    if wake.plan and wake.plan.get("note"):
        lines.append("Your note: " + wake.plan["note"])
    return "\n".join(lines)
