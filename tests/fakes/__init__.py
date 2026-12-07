"""Public fixture entry point; implementations are also usable by the offline CLI."""

from __future__ import annotations

from vessel.fakes import FakeAdapter, FakeMemory, FakeProvider

__all__ = ["FakeAdapter", "FakeMemory", "FakeProvider"]

