"""Optional outbound checks; an empty chain always allows the action."""

from __future__ import annotations

import logging

from vessel.interfaces import Guard
from vessel.types import GuardDecision

log = logging.getLogger(__name__)


def check_chain(guards: list[Guard], text: str, action: str, platform: str,
                target: str | None) -> GuardDecision:
    for guard in guards:
        try:
            decision = guard.check(text, action, platform, target)
        except Exception:
            decision = GuardDecision(False, "Outbound check failed")
        if not decision.allowed:
            log.info("action=guard_blocked")
            return decision
    return GuardDecision(True)

