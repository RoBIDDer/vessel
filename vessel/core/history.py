"""Seven-day, bucket-confined recent context with per-day remote fallback."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import json
import logging

from vessel.config import InstanceConfig
from vessel.core.prompt import platform_quoted, quote_body, quoted, who
from vessel.core.incoming import media_text
from vessel.interfaces import Memory
from vessel.ledger import Ledger
from vessel.types import Json, Scope, aware

log = logging.getLogger(__name__)


def recent_history(ledger: Ledger, memory: Memory, scope: Scope, events: list[Json], now: datetime,
                   config: InstanceConfig) -> list[str]:
    bucket = "public" if scope.kind == "main" else f"users/{scope.platform}-{scope.user_id}"
    excluded = {(event["platform"], event["event_id"]) for event in events}
    records: list[tuple[datetime, str]] = []
    seen: set[str] = set()
    cutoff = aware(now) - timedelta(days=7)
    earliest: str | None = None
    for path in ledger.root.rglob("*.jsonl"):
        try:
            day = date.fromisoformat(path.stem).isoformat()
        except ValueError:
            continue
        if path.stem == day and path.is_file():
            earliest = min(earliest, day) if earliest is not None else day
    for days in range(8):
        day = (now.astimezone(ledger.zone) - timedelta(days=days)).date().isoformat()
        path = ledger.root / bucket / f"{day}.jsonl"
        try:
            if path.exists():
                content = path.read_text(encoding="utf-8")
                entries = []
                for line in content.splitlines():
                    try:
                        entries.append(json.loads(line))
                    except ValueError:
                        continue
            elif earliest is None or day < earliest:
                content = memory.read(f"{bucket}/raw/{day}.json")
                entries = json.loads(content) if content is not None else []
            else:
                continue
            if not isinstance(entries, list):
                continue
        except Exception:
            log.info("action=history_fallback_failed")
            continue
        for record in entries:
            try:
                if not isinstance(record, dict) or not isinstance(record["id"], str) or record["id"] in seen:
                    continue
                stamp = aware(datetime.fromisoformat(record["ts"]))
                if not cutoff <= stamp <= now:
                    continue
                payload = record["payload"]
                platform = record["platform"]
                if scope.kind == "dm" and platform != scope.platform:
                    continue
                if record["direction"] == "in" and scope.kind == "dm":
                    if (payload.get("is_group") or payload.get("kind") != "dm" or
                        payload["conversation_id"] != scope.conversation_id or payload["author_id"] != scope.user_id or
                        (platform, payload["event_id"]) in excluded):
                        continue
                    text = quoted(who(platform, payload["author_id"], config), stamp.isoformat(), payload["event_id"],
                                  media_text(payload["text"], payload.get("raw", {})))
                elif record["direction"] == "out":
                    call = payload["call"]
                    args = call["arguments"]
                    if scope.kind == "dm" and args.get("conversation_id") != scope.conversation_id:
                        continue
                    if scope.kind == "main" and ("conversation_id" in args or call["name"].endswith("_dm_reply")):
                        continue
                    target = f" · target {args['target_id']}" if "target_id" in args else ""
                    status = "failed" if payload.get("error", False) else "success"
                    if "delivered" in payload and payload["delivered"] is None:
                        status = "may or may not have been sent"
                    if payload.get("delivered") is False:
                        status = f"not sent (HTTP {payload.get('status')})"
                    text = f"{stamp.isoformat()} · you ({call['name']}){target} · {status}\n{quote_body(args.get('text', ''))}"
                    if payload.get("delivered") is False:
                        text += "\n" + platform_quoted(platform, stamp.isoformat(), payload.get("status"), payload.get("platform_says", "")[:500])
                else:
                    continue
                seen.add(record["id"])
                records.append((stamp, text))
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
    records.sort(key=lambda item: item[0])
    return [text for _, text in records[-10:]]
