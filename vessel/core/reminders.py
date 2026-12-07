"""Instance-local settlement periods; only settle_done acknowledges them."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from vessel.core.state import StateStore
from vessel.types import Json, aware


def due(now: datetime, zone: ZoneInfo, settlement_time: str, done: Json,
        start: date | None = None) -> list[dict[str, str]]:
    local = aware(now).astimezone(zone)
    if local.strftime("%H:%M") < settlement_time:
        return []
    day = local.date()
    yesterday = day - timedelta(days=1)
    # Latest completed periods remain due after their boundary day until acknowledged.
    monday = day - timedelta(days=day.weekday())
    previous_week = monday - timedelta(days=7)
    year, week, _ = previous_week.isocalendar()
    previous_month = day.replace(day=1) - timedelta(days=1)
    periods = [("day", yesterday.isoformat(), yesterday),
               ("week", f"{year}-w{week:02d}", previous_week + timedelta(days=6)),
               ("month", previous_month.strftime("%Y-%m"), previous_month),
               ("year", str(day.year - 1), date(day.year - 1, 12, 31))]
    return [{"kind": kind, "period": period} for kind, period, end in periods
            if period not in done.get(kind, []) and (start is None or end >= start)]


def settle_done(store: StateStore, kind: str, period: str, reminders: list[dict[str, str]]) -> None:
    if {"kind": kind, "period": period} not in reminders:
        raise ValueError("Settlement must match a currently due period")
    if store.dry_run:
        store.dry_run_log.skip("settlement")
        return
    completed = store.data["settlements"].setdefault(kind, [])
    if period not in completed:
        completed.append(period)
        store.data["reminder_pending"] = [item for item in store.data["reminder_pending"]
                                          if item != {"kind": kind, "period": period}]
        store.save()


def pending_due(store: StateStore, now: datetime, zone: ZoneInfo, settlement_time: str) -> list[dict[str, str]]:
    start = store.data["settlement_start"]
    changed = start is None
    if start is None:
        start = aware(now).astimezone(zone).date().isoformat()
        store.data["settlement_start"] = start
    reminders = list(store.data["reminder_pending"])
    for item in due(now, zone, settlement_time, store.data["settlements"], date.fromisoformat(start)):
        if item not in reminders:
            reminders.append(item)
    if (changed or reminders != store.data["reminder_pending"]) and not store.dry_run:
        store.data["reminder_pending"] = reminders
        store.save()
    return reminders

