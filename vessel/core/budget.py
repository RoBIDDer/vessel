"""Monthly model allowance and separate durable platform accounting."""

from __future__ import annotations

from calendar import monthrange
from datetime import datetime
from decimal import Decimal, InvalidOperation
import logging
import math
import re
from uuid import uuid4
from zoneinfo import ZoneInfo

from vessel.core.state import StateStore
from vessel.types import Json, aware

log = logging.getLogger(__name__)

ALLOWANCE_POOLS = frozenset({"model", "model_deep", "provider", "draw"})


def is_allowance_pool(pool: str) -> bool:
    return pool in ALLOWANCE_POOLS or re.fullmatch(r"model_[a-z]+", pool) is not None


def money(value: str | float | int | Decimal) -> Decimal:
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("Invalid monetary amount") from None
    if not result.is_finite() or result < 0:
        raise ValueError("Invalid monetary amount")
    return result


def format_money(value: str | float | int | Decimal) -> str:
    amount = money(value)
    return f"${amount:.2f}" if amount >= 1 else f"${amount:.4f}"


class Budget:
    def __init__(self, store: StateStore, limit: float, zone: ZoneInfo) -> None:
        self.store = store
        self.limit = money(limit)
        self.zone = zone
        changed = False
        for data in (store.data["budget"], *store.data["budget_history"].values()):
            if "entries" in data:
                del data["entries"]
                changed = True
            for field in ("spent", "counts"):
                values = data.get(field, {})
                for pool in tuple(values):
                    if is_allowance_pool(pool):
                        continue
                    platform = store.data.setdefault("platform_spend", {}).setdefault(
                        data["month"], {"spent": {}, "counts": {}})
                    target = platform[field]
                    value = values.pop(pool)
                    target[pool] = (str(money(target.get(pool, "0")) + money(value)) if field == "spent"
                                    else target.get(pool, 0) + value)
                    changed = True
            for reservation in data.get("reservations", {}).values():
                if not is_allowance_pool(reservation["pool"]) and reservation.get("platform") is not True:
                    reservation["platform"] = True
                    changed = True
        if changed:
            store.save()

    def current(self, now: datetime) -> Json:
        month = aware(now).astimezone(self.zone).strftime("%Y-%m")
        data = self.store.data["budget"]
        if data.get("month") != month:
            history = self.store.data["budget_history"]
            if data.get("month"):
                history[data["month"]] = data
            data = history.pop(month, {"month": month, "spent": {}, "reservations": {}, "counts": {},
                                       "daily": {}, "logged": False})
            self.store.data["budget"] = data
            self.store.save()
        return data

    def remaining(self, now: datetime) -> Decimal:
        data = self.current(now)
        spent = sum((money(value) for pool, value in data["spent"].items() if is_allowance_pool(pool)), Decimal(0))
        held = sum((money(item["amount"]) for item in data["reservations"].values()
                    if is_allowance_pool(item["pool"])), Decimal(0))
        return max(Decimal(0), self.limit - spent - held)

    def exhausted(self, now: datetime) -> bool:
        exhausted = self.remaining(now) <= 0
        data = self.current(now)
        if exhausted and not data["logged"]:
            log.info("action=budget_exhausted")
            data["logged"] = True
            self.store.save()
        return exhausted

    def reserve(self, pool: str, estimate: float, now: datetime) -> str | None:
        platform = not is_allowance_pool(pool)
        amount = money(0 if platform and estimate == math.inf else estimate)
        if not platform and (self.exhausted(now) or amount > self.remaining(now)):
            return None
        token = uuid4().hex
        reservation: Json = {"pool": pool, "amount": str(amount), "ts": now.isoformat()}
        if platform:
            reservation["platform"] = True
        self.current(now)["reservations"][token] = reservation
        self.store.save()
        return token

    def settle(self, token: str, actual: float | None, now: datetime) -> None:
        data = self.current(now)
        reservation = data["reservations"].get(token)
        if reservation is None:
            for previous in self.store.data["budget_history"].values():
                if token in previous["reservations"]:
                    data = previous
                    reservation = previous["reservations"][token]
                    break
        if reservation is None:
            return
        cost = money(reservation["amount"] if actual is None else actual)
        pool = reservation["pool"]
        if not is_allowance_pool(pool):
            platform = self.store.data.setdefault("platform_spend", {}).setdefault(
                data["month"], {"spent": {}, "counts": {}})
            platform["spent"][pool] = str(money(platform["spent"].get(pool, "0")) + cost)
            platform["counts"][pool] = platform["counts"].get(pool, 0) + 1
            del data["reservations"][token]
            self.store.save()
            return
        data["spent"][pool] = str(money(data["spent"].get(pool, "0")) + cost)
        counts = data.setdefault("counts", {})
        counts[pool] = counts.get(pool, 0) + 1
        stamp = aware(now).astimezone(self.zone)
        if stamp.strftime("%Y-%m") != data["month"]:
            if "ts" in reservation:
                stamp = aware(datetime.fromisoformat(reservation["ts"])).astimezone(self.zone)
            else:
                stamp = datetime.fromisoformat(data["month"] + "-01T00:00:00").replace(tzinfo=self.zone)
        day = stamp.date().isoformat()
        daily = data.setdefault("daily", {})
        daily[day] = str(money(daily.get(day, "0")) + cost)
        del data["reservations"][token]
        self.store.save()
        self.exhausted(now)

    def view(self, now: datetime) -> Json:
        data = self.current(now)
        local = aware(now).astimezone(self.zone)
        remaining = self.remaining(now)
        days = monthrange(local.year, local.month)[1] - local.day + 1
        categories: Json = {}
        for category, amount in data["spent"].items():
            if not is_allowance_pool(category):
                continue
            label = {"provider": "model", "model_deep": "deep thinking"}.get(category,
                f"model, {category[6:]} thinking" if re.fullmatch(r"model_[a-z]+", category) else
                f"{category} (other)" if "_" not in category and category != "model" else category)
            item = categories.setdefault(label, {"amount": Decimal(0), "count": 0})
            item["amount"] += money(amount)
            item["count"] += data.get("counts", {}).get(category, 0)
        return {"month": data["month"], "timezone": self.zone.key, "total": self.limit,
                "spent": sum((money(value) for pool, value in data["spent"].items() if is_allowance_pool(pool)), Decimal(0)),
                "remaining": remaining, "categories": categories,
                "today": money(data.get("daily", {}).get(local.date().isoformat(), "0")),
                "days_left": days, "per_day": remaining / days}

    def record_maintenance(self, category: str, amount: float | Decimal, now: datetime) -> None:
        month = aware(now).astimezone(self.zone).strftime("%Y-%m")
        data = self.store.data.setdefault("maintenance", {}).setdefault(month, [])
        data.append({"ts": now.isoformat(), "category": category, "usd": str(money(amount))})
        self.store.save()


def render_budget(view: Json) -> str:
    categories = []
    for name, item in sorted(view["categories"].items(), key=lambda pair: (-pair[1]["amount"], pair[0])):
        count = item["count"]
        suffix = f" ({count})"
        if name in {"model", "deep thinking"} or name.startswith("model, "):
            average = item["amount"] / count if count else Decimal(0)
            suffix = f" ({count} calls, avg {format_money(average)})"
        categories.append(f"{name} {format_money(item['amount'])}{suffix}")
    return (f"Budget — {view['month']} ({view['timezone']})\n"
            f"Total {format_money(view['total'])} · spent {format_money(view['spent'])} · remaining {format_money(view['remaining'])}\n"
            f"Spent: {' · '.join(categories) or 'none'}\n"
            f"Today: {format_money(view['today'])} spent · {view['days_left']} days left including today "
            f"→ about {format_money(view['per_day'])} per day\n"
            "The allowance covers only model calls (conversation and thinking) and drawing; actions on platforms cost you nothing.")

