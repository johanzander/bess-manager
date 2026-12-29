"""ScheduleStore keeps only the schedules that can still be looked up (#981).

One schedule is stored per optimization (~97 a day) for as long as the add-on
runs. Keeping them all made every lookup, and so every dashboard request,
slower for each day of uptime.
"""

from collections.abc import Iterator
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from core.bess import time_utils
from core.bess.models import (
    DecisionData,
    EconomicData,
    EnergyData,
    OptimizationResult,
    PeriodData,
)
from core.bess.schedule_store import ScheduleStore
from core.bess.tests.helpers import pinned_datetime_class

DAY_ONE = date(2026, 12, 1)
QUARTER = timedelta(minutes=15)


@pytest.fixture
def store(tmp_path: Path) -> ScheduleStore:
    return ScheduleStore(persist_path=tmp_path / "intents.json")


def _set_clock(monkeypatch: pytest.MonkeyPatch, now: datetime) -> None:
    monkeypatch.setattr(time_utils, "datetime", pinned_datetime_class(now))


def _at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime(
        day.year, day.month, day.day, hour, minute, tzinfo=time_utils.TIMEZONE
    )


def _plan(start: datetime, end: datetime, savings: float) -> OptimizationResult:
    periods: list[PeriodData] = []
    ts = start
    while ts < end:
        periods.append(
            PeriodData(
                period=len(periods),
                energy=EnergyData(
                    solar_production=0.0,
                    home_consumption=0.0,
                    battery_charged=0.0,
                    battery_discharged=0.0,
                    grid_imported=0.0,
                    grid_exported=0.0,
                    battery_soe_start=10.0,
                    battery_soe_end=10.0,
                ),
                timestamp=ts,
                economic=EconomicData(hourly_savings=savings),
                decision=DecisionData(),
            )
        )
        ts += QUARTER
    return OptimizationResult(input_data={}, period_data=periods)


def _run_day(store: ScheduleStore, monkeypatch: pytest.MonkeyPatch, day: date) -> None:
    """Hourly re-plans to the end of the day, then the 23:55 next-day run."""
    midnight = _at(day + timedelta(days=1), 0)
    for hour in range(24):
        now = _at(day, hour)
        _set_clock(monkeypatch, now)
        store.store_schedule(_plan(now, midnight, savings=1.0), hour * 4)
    _set_clock(monkeypatch, _at(day, 23, 55))
    store.store_schedule(_plan(midnight, midnight + timedelta(days=1), savings=2.0), 0)


def test_store_does_not_grow_with_uptime(
    store: ScheduleStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run_day(store, monkeypatch, DAY_ONE)
    after_one_day = store.get_schedule_count()

    for offset in range(1, 6):
        _run_day(store, monkeypatch, DAY_ONE + timedelta(days=offset))

    # At most one extra: the previous evening's next-day run covers today.
    assert store.get_schedule_count() <= after_one_day + 1


def test_next_day_run_still_covers_the_new_day_after_midnight(
    store: ScheduleStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first re-plan of a day starts at the current quarter, so the quarters
    before it exist only in yesterday's 23:55 run."""
    _run_day(store, monkeypatch, DAY_ONE)
    today = DAY_ONE + timedelta(days=1)
    now = _at(today, 0, 30)
    _set_clock(monkeypatch, now)
    store.store_schedule(_plan(now, _at(today, 0) + timedelta(days=1), 3.0), 2)

    before_replan = store.get_period_data_at(_at(today, 0, 15))
    from_replan = store.get_period_data_at(_at(today, 0, 30))

    assert before_replan is not None and from_replan is not None
    assert before_replan.economic.hourly_savings == 2.0
    assert from_replan.economic.hourly_savings == 3.0


def test_all_of_todays_schedules_are_kept(
    store: ScheduleStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Power Down sessions compare against the plan in force when they started."""
    _run_day(store, monkeypatch, DAY_ONE)
    _run_day(store, monkeypatch, DAY_ONE + timedelta(days=1))

    assert len(store.get_all_schedules_today()) == 25


class _CountingList(list):
    scans = 0

    def __iter__(self) -> Iterator:
        type(self).scans += 1
        return super().__iter__()


def test_lookup_does_not_scan_stored_schedules(
    store: ScheduleStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before tomorrow's prices are published, the dashboard misses 96 times per
    request; a miss must not cost a pass over every stored plan."""
    _set_clock(monkeypatch, _at(DAY_ONE, 8))
    tomorrow = _at(DAY_ONE + timedelta(days=1), 0)
    for _ in range(5):
        result = _plan(_at(DAY_ONE, 8), tomorrow, 1.0)
        result.period_data = _CountingList(result.period_data)
        store.store_schedule(result, 32)
    _CountingList.scans = 0

    for i in range(96):
        assert store.get_period_data_at(tomorrow + i * QUARTER) is None

    assert _CountingList.scans == 0
