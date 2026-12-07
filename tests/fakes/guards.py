"""An example check used only in acceptance tests."""

from __future__ import annotations

from vessel.types import GuardDecision


class ExampleGuard:
    def check(self, text: str, action: str, platform: str, target: str | None) -> GuardDecision:
        if "blocked-example" in text:
            return GuardDecision(False, "Example guard rejected this text")
        return GuardDecision(True)

