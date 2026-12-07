"""A durable cache: content and dirty markers commit in the same replacement."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from vessel.core.dry_run import DryRunLog, preview
from vessel.core.isolation import canon, prefix_canon
from vessel.core.state import write_json
from vessel.interfaces import Memory
from vessel.types import MemoryHit, MemoryUnavailable

log = logging.getLogger(__name__)


class CachedMemory:
    def __init__(self, backend: Memory, data_dir: Path, *, dry_run: bool = False) -> None:
        self.backend = backend
        self.path = data_dir / "memory-cache.json"
        self.dry_run = dry_run
        self.dry_run_log = DryRunLog()
        self.contents: dict[str, str] = {}
        self.dirty: list[str] = []
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                self.contents = data["contents"]
                self.dirty = data["dirty"]
                if not isinstance(self.contents, dict) or not isinstance(self.dirty, list):
                    raise ValueError
                for path, text in self.contents.items():
                    canon(path)
                    if not isinstance(text, str):
                        raise ValueError
                if any(path not in self.contents for path in self.dirty):
                    raise ValueError
                # Older caches retained confirmed content; keep only pending writes.
                retained = {path: self.contents[path] for path in self.dirty}
                if retained != self.contents:
                    self.contents = retained
                    self._save()
            except (KeyError, TypeError, ValueError):
                raise ValueError("Invalid memory cache") from None

    def _save(self) -> None:
        if not self.dry_run:
            write_json(self.path, {"contents": self.contents, "dirty": self.dirty})

    def read(self, path: str) -> str | None:
        path = canon(path)
        if path in self.dirty:
            return self.contents[path]
        try:
            return self.backend.read(path)
        except Exception:
            log.info("action=memory_read_failed")
            raise MemoryUnavailable("Memory is temporarily unavailable") from None

    def write(self, path: str, text: str) -> bool:
        path = canon(path)
        if self.dry_run:
            self.dry_run_log.skip("memory")
            log.info("action=dry_run_would tool=memory_write path=%s chars=%d text=%s",
                     path, len(text), preview(text))
            return False
        self.contents[path] = text
        if path not in self.dirty:
            self.dirty.append(path)
        self._save()
        return True

    def _confirm(self, path: str) -> None:
        pending = list(self.dirty)
        text = self.contents[path]
        self.dirty.remove(path)
        del self.contents[path]
        try:
            self._save()
        except Exception:
            self.dirty = pending
            self.contents[path] = text
            raise

    def flush(self) -> None:
        if self.dry_run:
            if self.dirty:
                self.dry_run_log.skip("dirty_retry")
            return
        if not self.dirty:
            return
        pending = len(self.dirty)
        for path in tuple(self.dirty):
            try:
                if self.backend.read(path) == self.contents[path]:
                    self._confirm(path)
                elif (self.backend.write(path, self.contents[path]) is True
                      and self.backend.read(path) == self.contents[path]):
                    self._confirm(path)
                else:
                    log.info("action=memory_write_unconfirmed")
            except Exception:
                log.info("action=memory_write_unconfirmed")
        log.info("action=memory_flushed confirmed=%d remaining=%d", pending - len(self.dirty), len(self.dirty))

    def retry_dirty(self) -> None:
        self.flush()

    def list(self, prefix: str) -> list[str]:
        prefix = prefix_canon(prefix)
        try:
            remote = self.backend.list(prefix)
        except Exception:
            raise MemoryUnavailable("Memory is temporarily unavailable") from None
        # Untrusted backend results are constrained again before model exposure.
        paths = set()
        for path in [*remote, *self.contents]:
            try:
                if canon(path).startswith(prefix):
                    paths.add(path)
            except (ValueError, TypeError):
                continue
        return sorted(paths)

    def search(self, query: str, prefixes: list[str]) -> list[MemoryHit]:
        prefixes = [prefix_canon(prefix) for prefix in prefixes]
        try:
            remote = self.backend.search(query, prefixes)
        except Exception:
            raise MemoryUnavailable("Memory is temporarily unavailable") from None
        matches: dict[str, MemoryHit] = {}
        for hit in remote:
            try:
                path = canon(hit.path)
            except (ValueError, TypeError):
                log.info("action=memory_hit_filtered")
                continue
            if not any(path.startswith(prefix) for prefix in prefixes):
                continue
            matches[path] = hit
        for path, text in self.contents.items():
            if any(path.startswith(prefix) for prefix in prefixes):
                if query.casefold() in text.casefold():
                    matches[path] = MemoryHit(path, text)
                else:
                    matches.pop(path, None)
        return [MemoryHit(hit.path, hit.text[:500]) for hit in list(matches.values())[:8]]

