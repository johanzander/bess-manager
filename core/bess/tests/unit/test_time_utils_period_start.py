"""The current period's start and length, the time key for plan lookups (#952).

A per-period hardware write identifies its period by start instant, never by
a quarter index into an array that is replaced at the day boundary.
"""

from contextlib import AbstractContextManager
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import patch

from core.bess import time_utils
from core.bess.tests.helpers import pinned_datetime_class


def _pin(start: datetime) -> AbstractContextManager[Any]:
    return patch.object(time_utils, "datetime", new=pinned_datetime_class(start))


def test_current_period_start_floors_to_quarter() -> None:
    day = date(2026, 6, 10)
    with _pin(datetime(2026, 6, 10, 14, 37, 12, tzinfo=time_utils.TIMEZONE)):
        assert time_utils.current_period_start() == time_utils.period_start(day, 58)


def test_period_hours_is_quarter() -> None:
    assert time_utils.PERIOD_HOURS == 0.25


def test_current_period_start_in_repeated_hour() -> None:
    # Fall-back day in Europe/Stockholm: 02:20 on the second pass is
    # 01:20 UTC, 3 h 20 min after local midnight (22:00 UTC the day before),
    # so it is the 14th elapsed quarter (index 13), not wall-clock quarter 9.
    second_pass = datetime(2026, 10, 25, 1, 20, tzinfo=UTC).astimezone(
        time_utils.TIMEZONE
    )
    assert second_pass.utcoffset() == timedelta(hours=1)
    # pinned_datetime_class only fixes "today"; its now() adds a timedelta,
    # which resets `fold` and so lands on the FIRST pass. time_utils.now()
    # is patched with the exact second-pass instant instead.
    noon = datetime(2026, 10, 25, 12, 0, tzinfo=time_utils.TIMEZONE)
    with _pin(noon), patch.object(time_utils, "now", return_value=second_pass):
        start = time_utils.current_period_start()
    assert start == time_utils.period_start(date(2026, 10, 25), 13)
    assert start.astimezone(UTC) == datetime(2026, 10, 25, 1, 15, tzinfo=UTC)
