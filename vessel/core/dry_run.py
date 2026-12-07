"""Format action previews and log skipped resources without persistent state."""

from __future__ import annotations

import json
import logging

log = logging.getLogger(__name__)


def preview(value: object, limit: int = 280) -> str:
    """Encode a JSON value with recursively shortened strings, without mutation."""
    def truncate(item: object) -> object:
        if isinstance(item, str):
            return item[:limit] + "…" if len(item) > limit else item
        if isinstance(item, dict):
            return {key: truncate(nested) for key, nested in item.items()}
        if isinstance(item, list):
            return [truncate(nested) for nested in item]
        return item

    return json.dumps(truncate(value), ensure_ascii=False, sort_keys=True)


class DryRunLog:
    def __init__(self) -> None:
        self.resources: set[str] = set()

    def reset(self) -> None:
        self.resources.clear()

    def skip(self, resource: str) -> None:
        if resource not in self.resources:
            self.resources.add(resource)
            log.info("action=dry_run_skip resource=%s", resource)
