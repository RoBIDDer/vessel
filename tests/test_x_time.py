"""X query timestamps use UTC whole seconds without advancing the boundary."""

from __future__ import annotations

from datetime import datetime, timedelta
import re

import pytest

from vessel.adapters.x.time import query_time


@pytest.mark.parametrize("source,expected", [
    ("2026-12-06T23:35:59.183637+00:00", "2026-12-06T23:35:59Z"),
    ("2026-12-06T23:35:59.999999Z", "2026-12-06T23:35:59Z"),
    ("2026-12-06T23:35:59Z", "2026-12-06T23:35:59Z"),
    ("2026-12-07T07:35:59.183637+08:00", "2026-12-06T23:35:59Z"),
    ("2026-12-06T18:05:59.183637-05:30", "2026-12-06T23:35:59Z"),
    ("1969-12-31T23:59:59.999999+00:00", "1969-12-31T23:59:59Z"),
])
@pytest.mark.parametrize("as_datetime", [False, True])
def test_query_time_floors_aware_datetime_and_saved_iso(source: str, expected: str, as_datetime: bool) -> None:
    original = datetime.fromisoformat(source)
    result = query_time(original if as_datetime else source)
    assert result == expected
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", result)
    assert timedelta(0) <= original - datetime.fromisoformat(result) < timedelta(seconds=1)


@pytest.mark.parametrize("as_datetime", [False, True])
def test_query_time_requires_timezone(as_datetime: bool) -> None:
    source = "2026-12-06T23:35:59.183637"
    with pytest.raises(ValueError, match="timezone-aware"):
        query_time(datetime.fromisoformat(source) if as_datetime else source)
