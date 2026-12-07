"""Atomic private files and an advisory, process-wide data-directory lock."""

from __future__ import annotations

from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
from types import TracebackType
from typing import Any, Self

from vessel.core.dry_run import DryRunLog
from vessel.types import Json


def private_mode(path: Path) -> None:
    try:
        path.chmod(0o600)
    except OSError:
        if os.name != "nt":
            raise


def atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temp_path = Path(temporary)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        private_mode(temp_path)
        os.replace(temp_path, path)
        private_mode(path)
    finally:
        temp_path.unlink(missing_ok=True)


def write_json(path: Path, value: Any) -> None:
    atomic_write(path, json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n")


def initial_state() -> Json:
    return {
        "version": 1, "seen": {}, "pending": [], "cursors": {}, "poll_progress": {},
        "attempts": {}, "completed_actions": {}, "budget": {}, "backoff": {}, "settlements": {},
        "reminder_pending": [],
        "conversation_reports": [],
        "settlement_start": None,
        "session_rounds": {},
        "session_sent": {},
        "budget_history": {},
        "platform_notices": [],
        "adapter_data": {},
        "schedule": None, "schedule_pending": False,
        "last_alive": None, "stopped_at": None, "offline": [],
        "seen_version": None, "tool_baseline": {}, "updates_seen": [],
        "ov_sessions_ready": [],
        "dream": {"last_at": None, "pending": [], "tasks": {}, "usage": {}, "next_habit": 1},
    }


class StateStore:
    def __init__(self, data_dir: Path, *, dry_run: bool = False) -> None:
        self.path = data_dir / "state.json"
        self.dry_run = dry_run
        self.dry_run_log = DryRunLog()
        self.data = initial_state()
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(loaded, dict) or loaded.get("version") != 1:
                    raise ValueError
                self.data.update(deepcopy(loaded))
                if self.data["schedule_pending"]:
                    # A process died before its main session accepted the plan.
                    self.data.update(schedule=None, schedule_pending=False)
            except (ValueError, TypeError):
                raise ValueError("Invalid state file") from None

    def save(self) -> None:
        if self.dry_run:
            self.dry_run_log.skip("state")
            return
        write_json(self.path, self.data)


class DataLock:
    def __init__(self, data_dir: Path) -> None:
        self.path = data_dir / ".vessel.lock"
        self.fd: int | None = None

    def __enter__(self) -> Self:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if os.name == "nt":
                import msvcrt

                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            private_mode(self.path)
        except OSError:
            os.close(fd)
            raise RuntimeError("Data directory is already locked or unavailable") from None
        self.fd = fd
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 traceback: TracebackType | None) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

