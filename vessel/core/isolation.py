"""Validate memory paths, protect archives and fix private reply recipients."""

from __future__ import annotations

import logging
import re

from vessel.types import Scope, ToolCall

log = logging.getLogger(__name__)


def canon(path: str) -> str:
    if not isinstance(path, str) or not path or path != path.lower():
        raise ValueError("Memory paths must be nonempty and lowercase")
    if "\\" in path or ":" in path or "%" in path or path.startswith("/"):
        raise ValueError("Invalid memory path")
    parts = path.split("/")
    if any(not part or part.startswith(".") or not re.fullmatch(r"[a-z0-9_.-]+", part) for part in parts):
        raise ValueError("Invalid memory path segment")
    if parts[0] in {"public", "private"} and len(parts) >= 2:
        return path
    if len(parts) >= 3 and parts[0] in {"users", "groups"} and re.fullmatch(r"[a-z][a-z0-9_]*-[0-9]+", parts[1]):
        return path
    raise ValueError("Memory path has an unsupported bucket")


def prefix_canon(prefix: str) -> str:
    if not isinstance(prefix, str):
        raise ValueError("Invalid memory prefix")
    # A single trailing slash is the directory delimiter, not an empty segment.
    base = prefix[:-1] if prefix.endswith("/") else prefix
    if base in {"users", "groups"}:
        return base + "/"
    canon(base + "/_probe")
    return base + "/"


def authorize(path: str, scope: Scope, *, write: bool = False) -> str:
    path = canon(path)
    if write and ("raw" in path.split("/") or path == "public/soul.md"):
        raise PermissionError("Memory path is read-only")
    return path


def authorize_prefix(prefix: str, scope: Scope) -> str:
    return prefix_canon(prefix)


def fixed_recipient(call: ToolCall, scope: Scope) -> ToolCall:
    arguments = dict(call.arguments)
    if scope.kind in {"dm", "group"}:
        aliases = {"recipient", "recipient_id", "conversation_id", "user_id", "target", "target_id", "to"}
        if any(key in arguments for key in aliases):
            log.info("action=recipient_override_ignored")
        arguments = {key: value for key, value in arguments.items() if key not in aliases}
        arguments["conversation_id"] = scope.conversation_id
        if scope.kind == "dm":
            arguments["recipient_id"] = scope.user_id
    return ToolCall(call.id, call.name, arguments)

