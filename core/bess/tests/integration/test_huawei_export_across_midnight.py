"""Huawei forcible export across the 23:55 next-day run, driven through
BatterySystemManager (#939).

Real BatterySystemManager, ScheduleStore, HuaweiController and DP optimizer;
the clock is pinned and the inverter is an in-memory fake. Each optimization
result is rewritten to a fixed plan per quarter, so the test controls which
quarters export. Three 23:55 outcomes: tomorrow's TOU is written, its write is
skipped because the TOU periods match, or the write fails after the result was
stored. In each, the export decision at 23:57 must follow today's plan, and at
00:00 tomorrow's plan takes over. The TOU periods the battery holds are
recorded alongside, to show which plan each one follows.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime
from typing import Any, ClassVar
from unittest.mock import MagicMock, patch

import pytest

from core.bess import time_utils
from core.bess.battery_system_manager import BatterySystemManager
from core.bess.models import OptimizationResult
from core.bess.period_target import ApplyTrigger
from core.bess.price_manager import MockSource
from core.bess.tests.conftest import MockHomeAssistantController, MockSensorCollector
from core.bess.tests.helpers import pinned_datetime_class, store_plan_period

DAY1 = date(2026, 12, 1)
DAY2 = date(2026, 12, 2)
EXPORT_KWH = -1.25  # Plan 5 kW for one quarter

# TOU text the battery holds while a "-" (discharge) period covers today's
# 00:00 and 23:45 quarters; the empty list is written as the inert period.
TOU_00_AND_2345 = "00:00-00:14/1234567/-\n23:45-23:59/1234567/-"
TOU_00_ONLY = "00:00-00:14/1234567/-"


class FakeHuaweiHA(MockHomeAssistantController):
    """Home Assistant with a LUNA2000 behind it: TOU period list, forcible
    charge/discharge and its status sensor, and a discharge-inhibit sensor."""

    MAPPED: ClassVar[frozenset[str]] = frozenset({"huawei_forcible_status"})
    UNMAPPED: ClassVar[frozenset[str]] = frozenset(
        {
            "huawei_tou_periods",
            "huawei_working_mode",
            "huawei_excess_pv_mode",
            "battery_discharging_power_rate",
        }
    )

    def __init__(self) -> None:
        super().__init__()
        # The forcible service calls require the battery's device ID.
        self.huawei_device_id = "luna2000"
        self.tou_text: str | None = None
        self.tou_writes = 0
        self.fail_tou_write = False
        self.forcible_mode = "Stop"
        self.forcible_power_w = 0
        self.discharge_calls = 0
        self.stop_calls = 0
        self.inhibit = False
        self.fail_start = False
        self.fail_stop = False
        self.inhibit_reads = 0

    def is_sensor_configured(self, sensor_key: str) -> bool:
        if sensor_key in self.MAPPED:
            return True
        if sensor_key in self.UNMAPPED:
            return False
        return super().is_sensor_configured(sensor_key)

    def write_huawei_tou_periods(self, periods_text: str) -> None:
        if self.fail_tou_write:
            raise RuntimeError("set_tou_periods timed out")
        self.tou_text = periods_text
        self.tou_writes += 1

    def get_huawei_forcible_mode(self) -> str:
        return self.forcible_mode

    def huawei_forcible_discharge(self, power_w: int, duration_min: int) -> None:
        self.forcible_mode = "Discharge"
        self.forcible_power_w = power_w
        self.discharge_calls += 1
        if self.fail_start:
            raise TimeoutError("HA did not confirm start")

    def huawei_stop_forcible_charge(self) -> None:
        self.forcible_mode = "Stop"
        self.forcible_power_w = 0
        self.stop_calls += 1
        if self.fail_stop:
            raise TimeoutError("HA did not confirm stop")

    def get_discharge_inhibit_active(self) -> bool:
        self.inhibit_reads += 1
        return self.inhibit


def controller_intents(bsm: BatterySystemManager) -> list[str]:
    assert bsm._inverter_controller is not None
    return bsm._inverter_controller.strategic_intents


def plan(entries: dict[int, str]) -> list[str]:
    intents = ["IDLE"] * 96
    for period, intent in entries.items():
        intents[period] = intent
    return intents


@contextmanager
def clock(day: date, hour: int, minute: int) -> Iterator[None]:
    start = datetime(
        day.year, day.month, day.day, hour, minute, tzinfo=time_utils.TIMEZONE
    )
    with patch("core.bess.time_utils.datetime", pinned_datetime_class(start)):
        yield


def run_with_plans(
    bsm: BatterySystemManager,
    plans: dict[date, list[str]],
    current_period: int,
    prepare_next_day: bool = False,
) -> bool:
    """Run update_battery_schedule with every optimized quarter's intent and
    action rewritten to ``plans`` (IDLE / 0 elsewhere)."""
    original = BatterySystemManager._run_optimization

    def planned(
        self: BatterySystemManager, *args: Any, **kw: Any
    ) -> OptimizationResult:
        result: OptimizationResult | None = original(self, *args, **kw)
        assert result is not None
        for period_data in result.period_data:
            ts = period_data.timestamp
            assert ts is not None
            intents = plans.get(ts.date(), ["IDLE"] * 96)
            intent = intents[ts.hour * 4 + ts.minute // 15]
            period_data.decision.strategic_intent = intent
            period_data.decision.battery_action = (
                EXPORT_KWH if intent in ("BATTERY_EXPORT", "LOAD_SUPPORT") else 0.0
            )
        return result

    with patch.object(BatterySystemManager, "_run_optimization", planned):
        return bsm.update_battery_schedule(current_period, prepare_next_day)


@pytest.fixture
def system(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[BatterySystemManager, FakeHuaweiHA]:
    monkeypatch.setattr(
        "core.bess.sensor_collector.SensorCollector", MockSensorCollector
    )
    ha = FakeHuaweiHA()
    with clock(DAY1, 0, 0):
        bsm = BatterySystemManager(
            controller=ha,
            price_source=MockSource([1.0] * 96),
            addon_options={"inverter": {"platform": "huawei_solar_luna2000"}},
        )
        bsm._price_manager.refresh_cache()
    return bsm, ha


TODAY = plan({0: "BATTERY_EXPORT", 95: "BATTERY_EXPORT"})
# Tomorrow's 23:45 as LOAD_SUPPORT keeps the TOU periods identical to today's
# (both are "-" periods), so BatterySystemManager skips the 23:55 write.
TOMORROW = {
    "written": plan({0: "BATTERY_EXPORT"}),
    "skipped": plan({0: "BATTERY_EXPORT", 95: "LOAD_SUPPORT"}),
    "write_fails": plan({0: "BATTERY_EXPORT"}),
}
# What the battery's TOU list follows from 23:55 to midnight.
TOU_AT_2357 = {
    "written": TOU_00_ONLY,  # tomorrow's plan, already in force tonight
    "skipped": TOU_00_AND_2345,  # today's (identical to tomorrow's)
    "write_fails": TOU_00_AND_2345,  # today's; the write is retried
}
# And from 00:00, after the first quarterly run of the new day.
TOU_AT_0000 = {
    "written": TOU_00_ONLY,
    "skipped": TOU_00_AND_2345,  # still identical, still not rewritten
    "write_fails": TOU_00_ONLY,  # the failed 23:55 write, retried
}


@pytest.mark.parametrize("case", ["written", "skipped", "write_fails"])
def test_export_follows_todays_plan_after_the_2355_run(
    system: tuple[BatterySystemManager, FakeHuaweiHA], case: str
) -> None:
    bsm, ha = system
    plans = {DAY1: TODAY, DAY2: TOMORROW[case]}

    with clock(DAY1, 0, 0):
        assert run_with_plans(bsm, plans, current_period=0)
    with clock(DAY1, 23, 45):
        assert run_with_plans(bsm, plans, current_period=95)
    assert ha.tou_text == TOU_00_AND_2345
    assert ha.forcible_mode == "Discharge"

    ha.inhibit = True
    with clock(DAY1, 23, 50):
        assert bsm.reconcile_current_period(ApplyTrigger.MINUTE_TICK)
    assert ha.forcible_mode == "Stop"

    ha.fail_tou_write = case == "write_fails"
    writes_before = ha.tou_writes
    with clock(DAY1, 23, 55):
        assert run_with_plans(bsm, plans, current_period=95, prepare_next_day=True)
    ha.fail_tou_write = False
    assert ha.tou_writes == writes_before + (1 if case == "written" else 0)
    stored_2345 = bsm.schedule_store.get_period_data_at(
        time_utils.period_start(DAY1, 95)
    )
    assert stored_2345 is not None
    assert stored_2345.decision.strategic_intent == "BATTERY_EXPORT"
    controller_2345 = controller_intents(bsm)[95]
    assert controller_2345 == TOMORROW[case][95]

    ha.inhibit = False
    with clock(DAY1, 23, 57):
        assert bsm.reconcile_current_period(ApplyTrigger.MINUTE_TICK)
    assert ha.forcible_mode == "Discharge", "today's 23:45 export not resumed"
    assert ha.forcible_power_w > 0
    assert ha.tou_text == TOU_AT_2357[case]

    starts_before = ha.discharge_calls
    with clock(DAY2, 0, 0):
        bsm._price_manager.refresh_cache()
        assert run_with_plans(bsm, plans, current_period=0)
    assert controller_intents(bsm) == TOMORROW[case]
    assert ha.discharge_calls == starts_before + 1, "tomorrow's 00:00 export"
    assert ha.forcible_mode == "Discharge"
    assert ha.tou_text == TOU_AT_0000[case]


@pytest.mark.parametrize("inhibit_on_retry", [True, False])
def test_retry_reconciles_export_with_live_inhibit(
    system: tuple[BatterySystemManager, FakeHuaweiHA], inhibit_on_retry: bool
) -> None:
    bsm, ha = system
    bsm.set_scheduler(MagicMock())
    with clock(DAY1, 18, 0):
        store_plan_period(bsm, 72, "BATTERY_EXPORT", EXPORT_KWH)
        ha.fail_start = inhibit_on_retry
        assert (
            bsm.reconcile_current_period(ApplyTrigger.QUARTERLY) is not inhibit_on_retry
        )
    assert ha.forcible_mode == "Discharge"
    planned_power = ha.forcible_power_w
    assert planned_power > 0

    if not inhibit_on_retry:
        with clock(DAY1, 18, 1):
            ha.inhibit = True
            ha.fail_stop = True
            assert not bsm.reconcile_current_period(ApplyTrigger.MINUTE_TICK)
        assert ha.forcible_mode == "Stop"

    ha.inhibit = inhibit_on_retry
    ha.fail_start = ha.fail_stop = False
    reads_before = ha.inhibit_reads
    with clock(DAY1, 18, 4):
        bsm._run_period_retry()

    assert ha.inhibit_reads == reads_before + 1
    assert ha.forcible_mode == ("Stop" if inhibit_on_retry else "Discharge")
    assert ha.forcible_power_w == (0 if inhibit_on_retry else planned_power)
    assert ha.discharge_calls == (1 if inhibit_on_retry else 2)
