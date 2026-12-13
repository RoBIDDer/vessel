"""Logically append-only raw records, atomically replacing the full daily file."""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
from zoneinfo import ZoneInfo

from vessel.core.isolation import prefix_canon
from vessel.core.state import atomic_write
from vessel.memory.cache import CachedMemory
from vessel.types import Json, MemoryUnavailable, aware

class Ledger:
    def __init__(self, data_dir: Path, memory: CachedMemory, zone: ZoneInfo,
                 *, dry_run: bool = False) -> None:
        self.root = data_dir / "raw"
        self.memory = memory
        self.zone = zone
        self.dry_run = dry_run

    def append(self, bucket: str, record: Json) -> None:
        bucket = prefix_canon(bucket).removesuffix("/")
        stamp = aware(datetime.fromisoformat(record["ts"]))
        day = stamp.astimezone(self.zone).date().isoformat()
        if record.get("direction") not in {"in", "out"} or not record.get("id"):
            raise ValueError("Invalid ledger record")
        if self.dry_run:
            self.memory.dry_run_log.skip("ledger")
            return
        path = self.root / bucket / f"{day}.jsonl"
        old = path.read_text(encoding="utf-8") if path.exists() else ""
        records = [json.loads(line) for line in old.splitlines() if line]
        if not any(item["id"] == record["id"] for item in records):
            line = json.dumps(record, ensure_ascii=False, allow_nan=False)
            content = old + ("\n" if old and not old.endswith("\n") else "") + line + "\n"
            atomic_write(path, content)
            records.append(record)
        self.memory.write(f"{bucket}/raw/{day}.json", json.dumps(records, ensure_ascii=False, allow_nan=False))

    def append_many(self, bucket: str, batch: list[Json]) -> None:
        """Append a batch with one atomic local and memory write per local day."""
        bucket = prefix_canon(bucket).removesuffix("/")
        days: dict[str, list[Json]] = {}
        for record in batch:
            stamp = aware(datetime.fromisoformat(record["ts"]))
            if record.get("direction") not in {"in", "out"} or not record.get("id"):
                raise ValueError("Invalid ledger record")
            days.setdefault(stamp.astimezone(self.zone).date().isoformat(), []).append(record)
        if self.dry_run:
            self.memory.dry_run_log.skip("ledger")
            return
        for day, additions in days.items():
            path = self.root / bucket / f"{day}.jsonl"
            old = path.read_text(encoding="utf-8") if path.exists() else ""
            records = [json.loads(line) for line in old.splitlines() if line]
            identities = {record["id"] for record in records}
            lines = []
            for record in additions:
                if record["id"] not in identities:
                    lines.append(json.dumps(record, ensure_ascii=False, allow_nan=False))
                    records.append(record)
                    identities.add(record["id"])
            if lines:
                atomic_write(path, old + ("\n" if old and not old.endswith("\n") else "") + "\n".join(lines) + "\n")
            if not self.memory.write(f"{bucket}/raw/{day}.json", json.dumps(records, ensure_ascii=False, allow_nan=False)):
                raise MemoryUnavailable("Group archive write was not confirmed")

