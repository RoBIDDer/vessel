"""A filesystem Memory implementation with confined paths and atomic writes."""

from __future__ import annotations

from pathlib import Path

from vessel.core.dry_run import DryRunLog
from vessel.core.isolation import canon, prefix_canon
from vessel.core.state import atomic_write
from vessel.types import MemoryHit


class LocalMemory:
    def __init__(self, root: Path, *, dry_run: bool = False) -> None:
        self.root = root.resolve()
        self.dry_run = dry_run
        self.dry_run_log = DryRunLog()

    def _path(self, path: str) -> Path:
        candidate = (self.root / canon(path)).resolve()
        if not candidate.is_relative_to(self.root):
            raise PermissionError("Memory path escapes the local root")
        return candidate

    def read(self, path: str) -> str | None:
        target = self._path(path)
        return target.read_text(encoding="utf-8") if target.is_file() else None

    def write(self, path: str, text: str) -> bool:
        target = self._path(path)
        if self.dry_run:
            self.dry_run_log.skip("memory")
            return False
        atomic_write(target, text)
        return True

    def list(self, prefix: str) -> list[str]:
        prefix = prefix_canon(prefix)
        directory = (self.root / prefix).resolve()
        if not directory.is_relative_to(self.root):
            raise PermissionError("Memory path escapes the local root")
        if not directory.exists():
            return []
        paths = []
        for file in directory.rglob("*"):
            if file.is_file() and file.resolve().is_relative_to(self.root):
                path = file.relative_to(self.root).as_posix()
                canon(path)
                paths.append(path)
        return sorted(paths)

    def search(self, query: str, prefixes: list[str]) -> list[MemoryHit]:
        hits: dict[str, MemoryHit] = {}
        for prefix in prefixes:
            for path in self.list(prefix):
                text = self.read(path)
                if text is not None and query.casefold() in text.casefold():
                    hits[path] = MemoryHit(path, text)
        return [hits[path] for path in sorted(hits)]

