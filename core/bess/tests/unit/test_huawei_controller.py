"""Behavioral tests for the Huawei LUNA2000 inverter controller."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from core.bess import time_utils
from core.bess.exceptions import SystemConfigurationError
from core.bess.huawei_controller import HuaweiController
from core.bess.models import DecisionData, EnergyData, OptimizationResult, PeriodData
from core.bess.schedule_store import ScheduleStore
from core.bess.settings import BatterySettings
from core.bess.time_utils import TIMEZONE


def make_intents(hourly: dict[int, str], default: str = "IDLE") -> list[str]:
    quarterly = [default] * 96
    for hour, intent in hourly.items():
        for p in range(hour * 4, (hour + 1) * 4):
            quarterly[p] = intent
    return quarterly


def make_schedule_mock(intents: list[str]) -> MagicMock:
    schedule = MagicMock()
    schedule.original_dp_results = {"strategic_intent": intents}
    schedule.actions = [0.0] * len(intents)
    return schedule


@pytest.fixture
def battery_settings() -> BatterySettings:
    return BatterySettings(
        total_capacity=10.0,
        max_charge_power_kw=5.0,
        max_discharge_power_kw=5.0,
        min_soc=15.0,
        max_soc=95.0,
    )


def planned_period(
    period: int,
    timestamp: datetime,
    intent: str,
    battery_action: float | None = None,
) -> PeriodData:
    """One stored optimization period, as ScheduleStore holds it. The action
    (kWh per quarter) defaults to export_day()'s 3 kW for BATTERY_EXPORT and
    nothing otherwise."""
    if battery_action is None:
        battery_action = -0.75 if intent == "BATTERY_EXPORT" else 0.0
    return PeriodData(
        period=period,
        energy=EnergyData(
            solar_production=0.0,
            home_consumption=0.0,
            battery_charged=0.0,
            battery_discharged=0.0,
            grid_imported=0.0,
            grid_exported=0.0,
            battery_soe_start=5.0,
            battery_soe_end=5.0,
        ),
        timestamp=timestamp,
        decision=DecisionData(strategic_intent=intent, battery_action=battery_action),
    )


class IntentsAsStoredPlan(ScheduleStore):
    """Single-day stand-in for battery_system_manager's ScheduleStore: a
    quarter's stored plan is the intent apply_intents handed the controller
    for it. TestExportPlanAcrossMidnight uses a real ScheduleStore."""

    def __init__(self) -> None:
        super().__init__()
        self.controller: HuaweiController | None = None
        # Quarters whose stored plan has no battery action (kW = 0).
        self.no_action_periods: set[int] = set()

    def get_period_data_at(self, timestamp: datetime) -> PeriodData | None:
        assert self.controller is not None
        period = timestamp.hour * 4 + timestamp.minute // 15
        intents = self.controller.strategic_intents
        if period >= len(intents):
            return None
        action = 0.0 if period in self.no_action_periods else None
        return planned_period(period, timestamp, intents[period], action)


@pytest.fixture
def controller(battery_settings: BatterySettings) -> HuaweiController:
    store = IntentsAsStoredPlan()
    huawei = HuaweiController(battery_settings=battery_settings, schedule_store=store)
    store.controller = huawei
    return huawei


class TestScheduleBuilding:
    def test_charge_period_produces_plus_flag(
        self, controller: HuaweiController
    ) -> None:
        intents = make_intents({2: "GRID_CHARGING"})
        controller.apply_intents(make_schedule_mock(intents))
        assert len(controller._periods) == 1
        assert controller._periods[0]["flag"] == "+"
        assert controller._periods[0]["start_time"] == "02:00"
        assert controller._periods[0]["end_time"] == "02:59"

    def test_discharge_period_produces_minus_flag(
        self, controller: HuaweiController
    ) -> None:
        intents = make_intents({18: "BATTERY_EXPORT"})
        controller.apply_intents(make_schedule_mock(intents))
        assert controller._periods[0]["flag"] == "-"

    def test_idle_periods_produce_no_entry(self, controller: HuaweiController) -> None:
        intents = make_intents({})  # all IDLE
        controller.apply_intents(make_schedule_mock(intents))
        assert controller._periods == []

    def test_period_limit_enforced_at_14(self, controller: HuaweiController) -> None:
        # 20 separated single-quarter charge blocks (non-adjacent so they
        # don't merge), exceeding MAX_TOU_PERIODS=14.
        intents = ["IDLE"] * 96
        # Create 20 charge blocks separated by IDLE to exceed MAX_TOU_PERIODS
        for i in range(20):
            if i * 4 < 96:
                intents[i * 4] = "GRID_CHARGING"
        controller.apply_intents(make_schedule_mock(intents))
        assert len(controller._periods) <= HuaweiController.MAX_TOU_PERIODS


# The reporter's day in #926 (debug bundle 2026-11-24 23:15, Inverter Schedule
# View): every non-IDLE run as (first period, last period, intent). It groups
# into 18 Huawei blocks against 14 slots.
REPORTER_DAY_926 = [
    (12, 12, "GRID_CHARGING"),  # 03:00
    (16, 16, "GRID_CHARGING"),  # 04:00
    (20, 20, "GRID_CHARGING"),  # 05:00
    (22, 22, "GRID_CHARGING"),  # 05:30
    (24, 24, "GRID_CHARGING"),  # 06:00
    (27, 27, "LOAD_SUPPORT"),  # 06:45
    (28, 28, "GRID_CHARGING"),  # 07:00
    (30, 30, "GRID_CHARGING"),  # 07:30
    (32, 32, "GRID_CHARGING"),  # 08:00
    (34, 35, "GRID_CHARGING"),  # 08:30-08:59
    (37, 43, "LOAD_SUPPORT"),  # 09:15-10:59
    (45, 47, "LOAD_SUPPORT"),  # 11:15-11:59
    (50, 75, "LOAD_SUPPORT"),  # 12:30-18:59
    (77, 79, "LOAD_SUPPORT"),  # 19:15-19:59
    (81, 86, "LOAD_SUPPORT"),  # 20:15-21:44
    (89, 90, "LOAD_SUPPORT"),  # 22:15-22:44
    (92, 92, "LOAD_SUPPORT"),  # 23:00 -- the block the battery never got
    (94, 94, "GRID_CHARGING"),  # 23:30
]

# What the EMMA held at 23:00 (reporter's readback == BESS's last write).
REPORTER_HARDWARE_926 = [
    "03:00-03:14/1234567/+",
    "04:00-04:14/1234567/+",
    "05:00-05:14/1234567/+",
    "05:30-05:44/1234567/+",
    "06:00-06:14/1234567/+",
    "06:45-06:59/1234567/-",
    "07:00-07:14/1234567/+",
    "08:30-08:59/1234567/+",
    "09:15-10:59/1234567/-",
    "11:15-11:59/1234567/-",
    "12:30-18:59/1234567/-",
    "19:15-19:59/1234567/-",
    "20:15-21:44/1234567/-",
    "22:15-22:44/1234567/-",
]


def reporter_day_926() -> list[str]:
    intents = ["IDLE"] * 96
    for first, last, intent in REPORTER_DAY_926:
        for p in range(first, last + 1):
            intents[p] = intent
    return intents


class TestPeriodLimitKeepsWhatIsRunningNow:
    """#926: with more blocks than slots, the block running now (and the next
    ones) must win the slots, not blocks that already ended this morning.

    These assert the period list handed to the EMMA, not realized flows: the
    plan-faithfulness simulator models Growatt MIN only, so no execution model
    exists for a Huawei TOU list. The list IS the command Huawei acts on: it
    discharges only inside a '-' period, so a missing period is a battery that
    sits idle."""

    def test_active_discharge_block_is_programmed_at_23(
        self, controller: HuaweiController
    ) -> None:
        controller.apply_intents(
            make_schedule_mock(reporter_day_926()), current_period=92
        )

        programmed = {
            (p["start_time"], p["end_time"], p["flag"]) for p in controller._periods
        }
        assert ("23:00", "23:14", "-") in programmed
        assert ("23:30", "23:44", "+") in programmed
        assert len(controller._periods) == HuaweiController.MAX_TOU_PERIODS

    def test_hardware_missing_the_active_block_is_rewritten(
        self, controller: HuaweiController
    ) -> None:
        """The reporter's 23:00 cycle said "schedules match" and wrote nothing,
        because the candidate had dropped the same block the EMMA lacked."""
        controller._periods = [
            HuaweiController._period_from_text(line) for line in REPORTER_HARDWARE_926
        ]

        differ, _reason = controller.evaluate_intents(
            make_schedule_mock(reporter_day_926()), current_period=92
        )

        assert differ

    def test_a_later_block_waits_for_a_slot_and_then_gets_one(
        self, controller: HuaweiController
    ) -> None:
        intents = reporter_day_926()
        # At midnight the first 14 blocks take every slot: 23:00 waits.
        controller.apply_intents(make_schedule_mock(intents), current_period=0)
        starts = [p["start_time"] for p in controller._periods]
        assert starts[0] == "03:00"
        assert "23:00" not in starts

        # Once 03:00, 04:00 and 05:00 have ended (now 05:30), 23:00 has a slot.
        controller.apply_intents(make_schedule_mock(intents), current_period=22)
        starts = [p["start_time"] for p in controller._periods]
        assert starts[0] == "05:30"
        assert "23:00" in starts

    def test_no_rewrite_once_every_remaining_block_fits(
        self, controller: HuaweiController
    ) -> None:
        """Ended blocks keep spare slots, so a block ending is not by itself a
        reason to rewrite the EMMA."""
        schedule = make_schedule_mock(reporter_day_926())
        controller.apply_intents(schedule, current_period=91)

        for period in (92, 93, 94, 95):
            differ, _reason = controller.evaluate_intents(
                schedule, current_period=period
            )
            assert not differ, f"rewrite requested at period {period}"


class TestWriteSchedule:
    def test_write_schedule_sets_working_mode_when_drifted(
        self, controller: HuaweiController
    ) -> None:
        intents = make_intents({2: "GRID_CHARGING"})
        controller.apply_intents(make_schedule_mock(intents))
        ha = MagicMock()
        ha.get_huawei_working_mode_options.return_value = [
            "maximise_self_consumption",
            "time_of_use_luna2000",
        ]
        ha.get_huawei_working_mode.return_value = "maximise_self_consumption"
        controller.sync_to_hardware(ha, 0)
        ha.set_huawei_working_mode.assert_called_once_with("time_of_use_luna2000")

    def test_emma_time_of_use_mode_allows_schedule_write(
        self, controller: HuaweiController
    ) -> None:
        """Huawei EMMA exposes a localized 'Time Of Use' option instead of the
        stock 'time_of_use_luna2000' — it must be recognized as equivalent and
        written back verbatim."""
        intents = make_intents({18: "LOAD_SUPPORT"})
        controller.apply_intents(make_schedule_mock(intents))
        ha = MagicMock()
        ha.get_huawei_working_mode_options.return_value = [
            "Reserved 1",
            "Maximum Self Consumption",
            "Reserved 3",
            "Fully Fed To Grid",
            "Time Of Use",
            "Third Party Dispatch",
        ]
        ha.get_huawei_working_mode.return_value = "Maximum Self Consumption"

        controller.sync_to_hardware(ha, 0)

        ha.set_huawei_working_mode.assert_called_once_with("Time Of Use")
        ha.write_huawei_tou_periods.assert_called_once()

    def test_write_schedule_skips_mode_write_when_already_set(
        self, controller: HuaweiController
    ) -> None:
        intents = make_intents({2: "GRID_CHARGING"})
        controller.apply_intents(make_schedule_mock(intents))
        ha = MagicMock()
        ha.get_huawei_working_mode_options.return_value = []
        ha.get_huawei_working_mode.return_value = "time_of_use_luna2000"
        controller.sync_to_hardware(ha, 0)
        ha.set_huawei_working_mode.assert_not_called()

    def test_write_schedule_calls_write_tou_periods_with_joined_text(
        self, controller: HuaweiController
    ) -> None:
        intents = make_intents({2: "GRID_CHARGING", 18: "LOAD_SUPPORT"})
        controller.apply_intents(make_schedule_mock(intents))
        ha = MagicMock()
        ha.get_huawei_working_mode_options.return_value = []
        ha.get_huawei_working_mode.return_value = "time_of_use_luna2000"
        controller.sync_to_hardware(ha, 0)
        ha.write_huawei_tou_periods.assert_called_once()
        text = ha.write_huawei_tou_periods.call_args[0][0]
        assert "02:00-02:59/1234567/+" in text
        assert "18:00-18:59/1234567/-" in text

    def test_write_schedule_no_periods_clears_the_battery(
        self, controller: HuaweiController
    ) -> None:
        """An idle plan must clear periods the battery still holds.

        Skipping the write when the plan is empty would leave the old periods
        running — the empty string is how BESS says "no periods".
        """
        intents = make_intents({})
        controller.apply_intents(make_schedule_mock(intents))
        ha = MagicMock()
        ha.get_huawei_working_mode_options.return_value = []
        ha.get_huawei_working_mode.return_value = "time_of_use_luna2000"
        ha.read_huawei_tou_periods.return_value = ["02:00-02:59/1234567/+"]
        controller.sync_to_hardware(ha, 0)
        ha.write_huawei_tou_periods.assert_called_once_with("00:00-00:14//+")

    def test_write_schedule_raises_for_lg_resu_battery(
        self, controller: HuaweiController
    ) -> None:
        """LG RESU installs never expose 'time_of_use_luna2000' as an option
        (select.py removes it in StorageModeSelectEntity.__init__) —
        writing LUNA2000-format periods against one would be silently wrong."""
        intents = make_intents({2: "GRID_CHARGING"})
        controller.apply_intents(make_schedule_mock(intents))
        ha = MagicMock()
        ha.get_huawei_working_mode_options.return_value = [
            "adaptive",
            "fixed_charge_discharge",
            "maximise_self_consumption",
            "time_of_use_lg",
            "fully_fed_to_grid",
        ]
        with pytest.raises(SystemConfigurationError):
            controller.sync_to_hardware(ha, 0)
        ha.write_huawei_tou_periods.assert_not_called()

    def test_write_schedule_proceeds_when_options_unavailable(
        self, controller: HuaweiController
    ) -> None:
        """An empty options list (entity unreadable) doesn't block the
        write — only a confirmed non-LUNA2000 option list does."""
        intents = make_intents({2: "GRID_CHARGING"})
        controller.apply_intents(make_schedule_mock(intents))
        ha = MagicMock()
        ha.get_huawei_working_mode_options.return_value = []
        ha.get_huawei_working_mode.return_value = "time_of_use_luna2000"
        controller.sync_to_hardware(ha, 0)
        ha.write_huawei_tou_periods.assert_called_once()

    def test_write_schedule_enables_grid_charge_when_charge_period_present(
        self, controller: HuaweiController
    ) -> None:
        intents = make_intents({2: "GRID_CHARGING"})
        controller.apply_intents(make_schedule_mock(intents))
        ha = MagicMock()
        ha.get_huawei_working_mode_options.return_value = []
        ha.get_huawei_working_mode.return_value = "time_of_use_luna2000"
        controller.sync_to_hardware(ha, 0)
        ha.set_grid_charge.assert_called_once_with(True)

    def test_write_schedule_disables_grid_charge_when_no_charge_period(
        self, controller: HuaweiController
    ) -> None:
        intents = make_intents({18: "LOAD_SUPPORT"})
        controller.apply_intents(make_schedule_mock(intents))
        ha = MagicMock()
        ha.get_huawei_working_mode_options.return_value = []
        ha.get_huawei_working_mode.return_value = "time_of_use_luna2000"
        controller.sync_to_hardware(ha, 0)
        ha.set_grid_charge.assert_called_once_with(False)


class TestWorkingModeGateIsConditional:
    """Installs behind an energy manager (e.g. Huawei EMMA, PR #412) expose no
    LUNA2000 working-mode select. The gate must be skipped when the entity
    isn't mapped, rather than raising out of sync_to_hardware — but skipping
    it also skips the LG-RESU family check, so it is logged, not silent."""

    def test_write_proceeds_when_working_mode_entity_unmapped(
        self, controller: HuaweiController
    ) -> None:
        intents = make_intents({2: "GRID_CHARGING"})
        controller.apply_intents(make_schedule_mock(intents))
        ha = MagicMock()
        ha.is_sensor_configured.return_value = False
        controller.sync_to_hardware(ha, 0)
        ha.get_huawei_working_mode_options.assert_not_called()
        ha.get_huawei_working_mode.assert_not_called()
        ha.set_huawei_working_mode.assert_not_called()
        ha.write_huawei_tou_periods.assert_called_once()

    def test_family_check_skip_is_logged(
        self, controller: HuaweiController, caplog: pytest.LogCaptureFixture
    ) -> None:
        controller.apply_intents(make_schedule_mock(make_intents({2: "GRID_CHARGING"})))
        ha = MagicMock()
        ha.is_sensor_configured.return_value = False
        with caplog.at_level("INFO", logger="core.bess.huawei_controller"):
            controller.sync_to_hardware(ha, 0)
        assert any(
            "working mode" in r.message.lower() for r in caplog.records
        ), "skipping the working-mode gate must be logged, not silent"

    def test_gate_still_runs_when_working_mode_entity_mapped(
        self, controller: HuaweiController
    ) -> None:
        controller.apply_intents(make_schedule_mock(make_intents({2: "GRID_CHARGING"})))
        ha = MagicMock()
        ha.is_sensor_configured.return_value = True
        ha.get_huawei_working_mode_options.return_value = [
            "maximise_self_consumption",
            "time_of_use_luna2000",
        ]
        ha.get_huawei_working_mode.return_value = "maximise_self_consumption"
        controller.sync_to_hardware(ha, 0)
        ha.set_huawei_working_mode.assert_called_once_with("time_of_use_luna2000")


class TestCheckHealthWithoutWorkingMode:
    def test_unmapped_working_mode_reports_warning_not_error(
        self, controller: HuaweiController
    ) -> None:
        """An EMMA-managed install has no working-mode select to read; that is
        a configuration state, not a hardware fault."""
        ha = MagicMock()
        ha.is_sensor_configured.return_value = False
        result = controller.check_health(ha)
        assert result[0]["status"] == "WARNING"
        assert result[0]["checks"][0]["status"] == "WARNING"
        ha.get_huawei_working_mode.assert_not_called()

    def test_mapped_working_mode_still_reports_ok(
        self, controller: HuaweiController
    ) -> None:
        ha = MagicMock()
        ha.is_sensor_configured.return_value = True
        ha.get_huawei_working_mode.return_value = "time_of_use_luna2000"
        ha.get_huawei_forcible_mode.return_value = "Stop"
        result = controller.check_health(ha)
        assert result[0]["status"] == "OK"


class TestSyncSocLimits:
    def test_no_write_when_hardware_already_matches_config(
        self, controller: HuaweiController
    ) -> None:
        ha = MagicMock()
        ha.get_charge_stop_soc.return_value = 95
        ha.get_discharge_stop_soc.return_value = 15
        controller.sync_soc_limits(ha)
        ha.set_charge_stop_soc.assert_not_called()
        ha.set_discharge_stop_soc.assert_not_called()

    def test_writes_only_mismatched_register(
        self, controller: HuaweiController
    ) -> None:
        ha = MagicMock()
        ha.get_charge_stop_soc.return_value = 90
        ha.get_discharge_stop_soc.return_value = 15
        controller.sync_soc_limits(ha)
        ha.set_charge_stop_soc.assert_called_once_with(95)
        ha.set_discharge_stop_soc.assert_not_called()


class TestActiveTouIntervals:
    def test_active_tou_intervals_returns_all(
        self, controller: HuaweiController
    ) -> None:
        intents = make_intents({2: "GRID_CHARGING"})
        controller.apply_intents(make_schedule_mock(intents))
        assert controller.active_tou_intervals == controller.tou_intervals


class TestEvaluateIntentsHuawei:
    def test_identical_periods_do_not_differ(
        self, controller: HuaweiController
    ) -> None:
        intents = make_intents({2: "GRID_CHARGING"})
        controller.apply_intents(make_schedule_mock(intents))
        differ, _ = controller.evaluate_intents(make_schedule_mock(intents))
        assert differ is False

    def test_different_periods_differ(self, controller: HuaweiController) -> None:
        controller.apply_intents(make_schedule_mock(make_intents({2: "GRID_CHARGING"})))
        differ, _ = controller.evaluate_intents(
            make_schedule_mock(make_intents({18: "BATTERY_EXPORT"}))
        )
        assert differ is True


class FakeHuaweiInverter:
    """Execution model of a LUNA2000's TOU period list.

    Holds whatever BESS last wrote and reports it back in the huawei_solar
    sensor's attribute text format, so a restart can be replayed end to end:
    write → read back → decide whether to write again. Without this the tests
    could only pin the text BESS emits, which says nothing about whether a
    restart leaves the hardware alone.
    """

    def __init__(self, periods_text: str = "", tou_sensor_mapped: bool = True) -> None:
        self.periods_text = periods_text
        self.tou_sensor_mapped = tou_sensor_mapped
        self.write_count = 0

    def is_sensor_configured(self, sensor_key: str) -> bool:
        if sensor_key == "huawei_tou_periods":
            return self.tou_sensor_mapped
        return True

    def read_huawei_tou_periods(self) -> list[str]:
        if not self.tou_sensor_mapped:
            raise AssertionError("read attempted while the sensor is unmapped")
        return self.periods_text.splitlines() if self.periods_text else []

    def write_huawei_tou_periods(self, periods_text: str) -> None:
        # huawei_solar's set_tou_periods parses "".split("\n") as one empty
        # period and fails the call with HTTP 500 — it cannot clear the list.
        if periods_text == "":
            raise RuntimeError("500 Server Error: set_tou_periods")
        self.periods_text = periods_text
        self.write_count += 1

    def get_huawei_working_mode(self) -> str:
        return "time_of_use_luna2000"

    def get_huawei_working_mode_options(self) -> list[str]:
        return ["maximise_self_consumption", "time_of_use_luna2000"]

    def set_huawei_working_mode(self, option: str) -> None:
        pass

    def set_grid_charge(self, enabled: bool) -> None:
        pass


def restart_against(
    inverter: FakeHuaweiInverter, battery_settings: BatterySettings
) -> HuaweiController:
    """A freshly constructed controller initialized from that inverter."""
    restarted = HuaweiController(
        battery_settings=battery_settings, schedule_store=ScheduleStore()
    )
    restarted.read_and_initialize_from_hardware(inverter, current_hour=10)
    return restarted


def run_cycle(
    controller: HuaweiController, inverter: FakeHuaweiInverter, schedule: MagicMock
) -> bool:
    """One BESS decision cycle, as battery_system_manager drives it.

    evaluate_intents gates the write (_evaluate_schedule_application →
    _apply_schedule, battery_system_manager.py:2537/2585): no difference
    means the inverter is never touched. Returns whether it was written.
    """
    differs, _ = controller.evaluate_intents(schedule)
    if differs:
        controller.apply_intents(schedule)
        controller.sync_to_hardware(inverter, 0)
    return differs


def run_cycle_with_retry(
    controller: HuaweiController,
    inverter: FakeHuaweiInverter,
    schedule: MagicMock,
    write_pending: bool,
) -> bool:
    """One cycle including battery_system_manager's failed-write retry.

    A pending retry forces the apply without consulting evaluate_intents
    (_evaluate_schedule_application), and a sync that raises leaves the retry
    pending (_apply_schedule's except branch). Returns the new pending flag.
    """
    if not write_pending:
        differs, _ = controller.evaluate_intents(schedule)
        if not differs:
            return False
    controller.apply_intents(schedule)
    try:
        controller.sync_to_hardware(inverter, 0)
    except Exception:
        return True
    return False


class FlakyHuaweiInverter(FakeHuaweiInverter):
    """A battery whose next writes of a kind fail with HTTP 500, then work."""

    def __init__(self, periods_text: str = "", failing: dict | None = None) -> None:
        super().__init__(periods_text)
        self.failing = dict(failing or {})
        self.grid_charge: bool | None = None

    def _maybe_fail(self, operation: str) -> None:
        if self.failing.get(operation, 0) > 0:
            self.failing[operation] -= 1
            raise RuntimeError(f"500 Server Error: {operation}")

    def write_huawei_tou_periods(self, periods_text: str) -> None:
        self._maybe_fail("write_huawei_tou_periods")
        super().write_huawei_tou_periods(periods_text)

    def set_grid_charge(self, enabled: bool) -> None:
        self._maybe_fail("set_grid_charge")
        self.grid_charge = enabled


class TestFailedWritesAreRetried:
    """A write the battery rejected must not count as applied (#916).

    evaluate_intents compares the next plan against BESS's own model, which
    apply_intents has already moved to the new plan. If sync_to_hardware
    swallows the failure, every later cycle sees "schedules match" and the
    battery keeps the old periods until the next add-on restart.
    """

    def test_stale_discharge_is_cleared_after_a_failed_write(
        self, battery_settings: BatterySettings
    ) -> None:
        inverter = FlakyHuaweiInverter(
            "07:45-07:59/1234567/-", failing={"write_huawei_tou_periods": 1}
        )
        controller = restart_against(inverter, battery_settings)
        idle = make_schedule_mock(make_intents({}))

        pending = run_cycle_with_retry(controller, inverter, idle, False)
        assert inverter.periods_text == "07:45-07:59/1234567/-"
        run_cycle_with_retry(controller, inverter, idle, pending)

        assert inverter.read_huawei_tou_periods() == ["00:00-00:14//+"]

    def test_grid_charge_is_set_after_a_failed_write(
        self, battery_settings: BatterySettings
    ) -> None:
        """Fails even when the period write itself succeeds: the battery then
        holds the charge period with grid charging off, and the retry has to
        fix the grid-charge switch without rewriting the periods."""
        inverter = FlakyHuaweiInverter("00:00-00:14//+", failing={"set_grid_charge": 1})
        controller = restart_against(inverter, battery_settings)
        charge = make_schedule_mock(make_intents({2: "GRID_CHARGING"}))

        pending = run_cycle_with_retry(controller, inverter, charge, False)
        run_cycle_with_retry(controller, inverter, charge, pending)

        assert inverter.grid_charge is True
        assert inverter.write_count == 1

    def test_failed_write_still_attempts_the_other_writes(
        self, battery_settings: BatterySettings
    ) -> None:
        inverter = FlakyHuaweiInverter(failing={"set_grid_charge": 1})
        controller = HuaweiController(
            battery_settings=battery_settings, schedule_store=ScheduleStore()
        )
        controller.apply_intents(make_schedule_mock(make_intents({2: "GRID_CHARGING"})))

        with pytest.raises(RuntimeError, match="set_grid_charge"):
            controller.sync_to_hardware(inverter, 0)

        assert inverter.periods_text == "02:00-02:59/1234567/+"


class TestTouReadback:
    """Startup readback of the periods already programmed on the battery."""

    def test_restart_leaves_matching_hardware_untouched(
        self, controller: HuaweiController, battery_settings: BatterySettings
    ) -> None:
        """The point of the readback: no redundant rewrite after a restart.

        Every write is a flash-wear event on the battery, and until now BESS
        started blind and always rewrote the schedule it had just written.
        """
        intents = make_intents({2: "GRID_CHARGING", 18: "LOAD_SUPPORT"})
        inverter = FakeHuaweiInverter()
        controller.apply_intents(make_schedule_mock(intents))
        controller.sync_to_hardware(inverter, 0)
        assert inverter.write_count == 1

        restarted = restart_against(inverter, battery_settings)
        wrote = run_cycle(restarted, inverter, make_schedule_mock(intents))

        assert wrote is False
        assert inverter.write_count == 1

    def test_restart_rewrites_when_the_plan_has_moved_on(
        self, battery_settings: BatterySettings
    ) -> None:
        inverter = FakeHuaweiInverter("02:00-02:59/1234567/+")
        restarted = restart_against(inverter, battery_settings)

        new_plan = make_intents({18: "BATTERY_EXPORT"})
        wrote = run_cycle(restarted, inverter, make_schedule_mock(new_plan))

        assert wrote is True
        assert inverter.periods_text == "18:00-18:59/1234567/-"

    def test_period_limited_to_some_weekdays_is_not_a_match(
        self, battery_settings: BatterySettings
    ) -> None:
        """BESS only ever writes all-days periods.

        A period programmed elsewhere for Mon-Fri covers the same clock times
        but not the same days, so BESS's own all-days period is still missing
        from the battery — treating it as a match would suppress a write that
        is genuinely needed.
        """
        inverter = FakeHuaweiInverter("02:00-02:59/12345/+")
        restarted = restart_against(inverter, battery_settings)

        wrote = run_cycle(
            restarted, inverter, make_schedule_mock(make_intents({2: "GRID_CHARGING"}))
        )

        assert wrote is True
        assert inverter.periods_text == "02:00-02:59/1234567/+"

    def test_unmapped_sensor_keeps_the_previous_blind_start(
        self, battery_settings: BatterySettings
    ) -> None:
        """Readback is opt-in by configuration, never probed for.

        Installs whose integration exposes no TOU period entity (EMMA behind
        its own bridge) keep the documented pre-#431 behaviour: start with an
        empty schedule and let the first cycle converge.
        """
        inverter = FakeHuaweiInverter("02:00-02:59/1234567/+", tou_sensor_mapped=False)
        restarted = restart_against(inverter, battery_settings)

        assert restarted._periods == []
        wrote = run_cycle(
            restarted, inverter, make_schedule_mock(make_intents({2: "GRID_CHARGING"}))
        )
        assert wrote is True

    def test_readback_survives_a_second_restart(
        self, battery_settings: BatterySettings
    ) -> None:
        """Periods parsed from hardware must round-trip back out unchanged.

        A parse that dropped or reshaped a field would only show up when the
        read-back state is written out again.
        """
        inverter = FakeHuaweiInverter()
        first = HuaweiController(
            battery_settings=battery_settings, schedule_store=ScheduleStore()
        )
        intents = make_intents({2: "GRID_CHARGING", 18: "LOAD_SUPPORT"})
        first.apply_intents(make_schedule_mock(intents))
        first.sync_to_hardware(inverter, 0)
        text_after_first = inverter.periods_text

        second = restart_against(inverter, battery_settings)
        second.sync_to_hardware(inverter, 0)

        assert inverter.periods_text == text_after_first

    def test_idle_plan_clears_periods_left_on_the_battery(
        self, battery_settings: BatterySettings
    ) -> None:
        """Periods from an earlier plan repeat every day until replaced.

        Left in place, yesterday's discharge window drains the battery into
        the house again today while BESS believes it planned IDLE.
        """
        inverter = FakeHuaweiInverter("14:45-15:29/1234567/-\n15:45-20:29/1234567/-")
        restarted = restart_against(inverter, battery_settings)

        wrote = run_cycle(restarted, inverter, make_schedule_mock(make_intents({})))

        assert wrote is True
        assert inverter.periods_text == "00:00-00:14//+"

    def test_cleared_battery_is_not_rewritten_after_restart(
        self, battery_settings: BatterySettings
    ) -> None:
        """A battery holding only a no-days period holds no schedule.

        Reading it back as a real period would make every restart during an
        idle plan rewrite the battery's flash for nothing.
        """
        inverter = FakeHuaweiInverter("00:00-00:14//+")
        restarted = restart_against(inverter, battery_settings)

        wrote = run_cycle(restarted, inverter, make_schedule_mock(make_intents({})))

        assert wrote is False
        assert inverter.write_count == 0

    def test_unparseable_period_text_raises(
        self, battery_settings: BatterySettings
    ) -> None:
        """No silent skip: a period BESS can't read is not a period it may
        pretend isn't there — that would suppress a needed write."""
        inverter = FakeHuaweiInverter("02:00-02:59/1234567")
        with pytest.raises(ValueError):
            restart_against(inverter, battery_settings)

    def test_write_is_skipped_when_the_battery_already_holds_the_plan(
        self, battery_settings: BatterySettings
    ) -> None:
        """The read-compare-write guard, same shape as Growatt MIN (#551/#552).

        Not every write goes through the evaluate_intents gate — a retry of a
        failed write, the corruption flag and the 23:55 next-day preparation
        all call sync_to_hardware directly. Each one is a flash-wear event on
        a battery that may already hold exactly these periods.
        """
        inverter = FakeHuaweiInverter()
        controller = HuaweiController(
            battery_settings=battery_settings, schedule_store=ScheduleStore()
        )
        schedule = make_schedule_mock(make_intents({2: "GRID_CHARGING"}))

        controller.apply_intents(schedule)
        controller.sync_to_hardware(inverter, 0)
        assert inverter.write_count == 1

        controller.apply_intents(schedule)
        controller.sync_to_hardware(inverter, 0)

        assert inverter.write_count == 1

    def test_periods_changed_behind_bess_are_rewritten(
        self, battery_settings: BatterySettings
    ) -> None:
        """Skipping is decided against hardware, never against the model."""
        inverter = FakeHuaweiInverter()
        controller = HuaweiController(
            battery_settings=battery_settings, schedule_store=ScheduleStore()
        )
        schedule = make_schedule_mock(make_intents({2: "GRID_CHARGING"}))

        controller.apply_intents(schedule)
        controller.sync_to_hardware(inverter, 0)
        inverter.periods_text = "07:00-07:59/1234567/-"

        controller.sync_to_hardware(inverter, 0)

        assert inverter.write_count == 2
        assert inverter.periods_text == "02:00-02:59/1234567/+"

    def test_unmapped_sensor_still_writes_every_cycle(
        self, battery_settings: BatterySettings
    ) -> None:
        """No readback, no comparison — the blind rewrite is all BESS has."""
        inverter = FakeHuaweiInverter(tou_sensor_mapped=False)
        controller = HuaweiController(
            battery_settings=battery_settings, schedule_store=ScheduleStore()
        )
        schedule = make_schedule_mock(make_intents({2: "GRID_CHARGING"}))

        controller.apply_intents(schedule)
        controller.sync_to_hardware(inverter, 0)
        controller.sync_to_hardware(inverter, 0)

        assert inverter.write_count == 2

    def test_failed_read_leaves_the_battery_untouched(
        self, battery_settings: BatterySettings
    ) -> None:
        """An unreadable sensor aborts the cycle before anything is written.

        The read raises rather than reporting "no periods programmed", so the
        only question is what it leaves behind. Reading after set_grid_charge
        would arm grid charging against the period list from the previous
        plan and leave it that way until the next cycle's retry.
        """

        class UnreadableInverter(FakeHuaweiInverter):
            def __init__(self) -> None:
                super().__init__()
                self.grid_charge_calls: list[bool] = []

            def read_huawei_tou_periods(self) -> list[str]:
                raise SystemConfigurationError("TOU period entity unavailable")

            def set_grid_charge(self, enabled: bool) -> None:
                self.grid_charge_calls.append(enabled)

        inverter = UnreadableInverter()
        controller = HuaweiController(
            battery_settings=battery_settings, schedule_store=ScheduleStore()
        )
        controller.apply_intents(make_schedule_mock(make_intents({2: "GRID_CHARGING"})))

        with pytest.raises(SystemConfigurationError):
            controller.sync_to_hardware(inverter, 0)

        assert inverter.grid_charge_calls == []
        assert inverter.write_count == 0

    def test_read_periods_are_shown_as_the_existing_schedule(
        self, battery_settings: BatterySettings
    ) -> None:
        """Read-back periods carry no intent — BESS didn't plan them."""
        inverter = FakeHuaweiInverter("02:00-02:59/1234567/+")
        restarted = restart_against(inverter, battery_settings)
        intervals = restarted.get_daily_TOU_settings()
        assert len(intervals) == 1
        assert intervals[0]["start_time"] == "02:00"
        assert intervals[0]["strategic_intent"] == "existing_schedule"


class TestWorkingModeAbsenceSeverity:
    """An unmapped working-mode entity means two different things.

    On an install driving a compatible integration under its own service
    domain (EMMA behind huawei_emma_management), the energy manager owns the
    mode and its absence is the expected shape. On a stock huawei_solar
    install it is a misconfiguration: BESS would write TOU periods the
    battery never acts on, because nothing puts it into time_of_use_luna2000.

    The configured service domain is what separates the two — declared
    configuration, not a probe of the hardware.
    """

    def test_stock_huawei_solar_install_reports_error(
        self, controller: HuaweiController
    ) -> None:
        ha = MagicMock()
        ha.is_sensor_configured.return_value = False
        ha.service_domain = "huawei_solar"
        result = controller.check_health(ha)
        assert result[0]["status"] == "ERROR"

    def test_custom_service_domain_install_reports_warning(
        self, controller: HuaweiController
    ) -> None:
        ha = MagicMock()
        ha.is_sensor_configured.return_value = False
        ha.service_domain = "huawei_emma_management"
        result = controller.check_health(ha)
        assert result[0]["status"] == "WARNING"


class FakeExcessPvSelect:
    """Execution model of the battery's "Excess PV energy use in TOU" select.

    Outside a TOU period the LUNA2000 sends PV surplus wherever this select
    points — into the battery (``charge``) or to the grid (``fed_to_grid``).
    The fake holds the selected option and counts writes, so a test can
    replay a day's periods and check where the surplus actually went in each
    one, and how often the (NVM-backed) register was rewritten.
    """

    def __init__(self, option: str | None = "charge", mapped: bool = True) -> None:
        self.option = option
        self.mapped = mapped
        self.write_count = 0

    def is_sensor_configured(self, sensor_key: str) -> bool:
        return sensor_key == "huawei_excess_pv_mode" and self.mapped

    def get_huawei_excess_pv_mode(self) -> str | None:
        if not self.mapped:
            raise AssertionError("read attempted while the select is unmapped")
        return self.option

    def set_huawei_excess_pv_mode(self, option: str) -> None:
        if not self.mapped:
            raise AssertionError("write attempted while the select is unmapped")
        self.option = option
        self.write_count += 1


def surplus_destination_per_period(
    controller: HuaweiController, select: FakeExcessPvSelect, intents: list[str]
) -> list[str]:
    """Drive one day's periods the way battery_system_manager does
    (compute_rates_for_period → apply_period, once per 15-min period) and
    record where PV surplus is routed during each one."""
    controller.apply_intents(make_schedule_mock(intents))
    destinations = []
    for period, intent in enumerate(intents):
        grid_charge, discharge_rate, block_passive_charging = (
            controller.compute_rates_for_period(period, 0.0)
        )
        success, error = controller.apply_period(
            select,
            grid_charge,
            discharge_rate,
            block_passive_charging,
            strategic_intent=intent,
        )
        assert success, error
        assert select.option is not None
        destinations.append(select.option)
    return destinations


class TestExcessPvFollowsThePlan:
    """A SOLAR_EXPORT period means the plan sends the surplus to the grid, not
    into the battery. With no TOU period covering it, the LUNA2000 routes
    surplus by the excess-PV select, so that select must follow the plan."""

    def test_surplus_goes_where_each_period_plans_it(
        self, controller: HuaweiController
    ) -> None:
        intents = make_intents(
            {10: "SOLAR_STORAGE", 11: "SOLAR_EXPORT", 12: "SOLAR_EXPORT"},
        )
        select = FakeExcessPvSelect(option="charge")

        destinations = surplus_destination_per_period(controller, select, intents)

        for period, intent in enumerate(intents):
            expected = "fed_to_grid" if intent == "SOLAR_EXPORT" else "charge"
            assert destinations[period] == expected, (period, intent)

    def test_register_written_only_when_the_destination_changes(
        self, controller: HuaweiController
    ) -> None:
        """The select is a persistent config register: rewriting it every
        15 minutes would wear the battery's flash for nothing."""
        intents = make_intents(
            {10: "SOLAR_STORAGE", 11: "SOLAR_EXPORT", 12: "SOLAR_EXPORT"},
        )
        select = FakeExcessPvSelect(option="charge")

        surplus_destination_per_period(controller, select, intents)

        # charge → fed_to_grid at 11:00, fed_to_grid → charge at 13:00.
        assert select.write_count == 2

    def test_discharging_periods_do_not_route_surplus_into_the_battery(
        self, controller: HuaweiController
    ) -> None:
        intents = make_intents({18: "BATTERY_EXPORT", 19: "LOAD_SUPPORT"})
        select = FakeExcessPvSelect(option="charge")

        destinations = surplus_destination_per_period(controller, select, intents)

        assert all(destinations[p] == "fed_to_grid" for p in range(72, 80))

    def test_unmapped_select_is_left_alone(self, controller: HuaweiController) -> None:
        """EMMA installs expose no such select; the period must still apply."""
        intents = make_intents({11: "SOLAR_EXPORT"})
        select = FakeExcessPvSelect(mapped=False)

        surplus_destination_per_period(controller, select, intents)

        assert select.write_count == 0

    def test_select_without_state_is_not_written_and_fails_the_period(
        self, controller: HuaweiController
    ) -> None:
        """An unavailable select gives no current option to compare against,
        so writing would break read-compare-write. The period reports the
        failure instead, and the existing retry path picks it up."""
        intents = make_intents({11: "SOLAR_EXPORT"})
        select = FakeExcessPvSelect(option=None)
        controller.apply_intents(make_schedule_mock(intents))
        grid_charge, discharge_rate, block = controller.compute_rates_for_period(
            44, 0.0
        )

        success, error = controller.apply_period(
            select, grid_charge, discharge_rate, block, strategic_intent="SOLAR_EXPORT"
        )

        assert not success
        assert "no state" in error
        assert select.write_count == 0


class TestCheckHealthReportsExcessPvSelect:
    """An unmapped excess-PV select leaves SOLAR_EXPORT periods charging the
    battery. Skipping the write is right, but it must not be silent: the user
    has to be able to see in System Health why their export periods don't
    export (#925)."""

    @staticmethod
    def _ha(
        excess_pv_mapped: bool,
        excess_pv_option: str | None = "charge",
        service_domain: str = "huawei_solar",
    ) -> MagicMock:
        ha = MagicMock()
        ha.service_domain = service_domain
        ha.is_sensor_configured.side_effect = lambda key: (
            excess_pv_mapped if key == "huawei_excess_pv_mode" else True
        )
        ha.get_huawei_working_mode.return_value = "time_of_use_luna2000"
        ha.get_huawei_excess_pv_mode.return_value = excess_pv_option
        ha.get_huawei_forcible_mode.return_value = "Stop"
        return ha

    @staticmethod
    def _excess_pv_check(result: list) -> dict:
        return next(c for c in result[0]["checks"] if "excess PV" in c["component"])

    def test_unmapped_select_is_shown_without_lowering_battery_control(
        self, controller: HuaweiController
    ) -> None:
        """Optional and unmapped is SKIPPED — visible in System Health, but an
        install that never had the select must not get a permanent WARNING
        and dashboard banner after upgrading."""
        result = controller.check_health(self._ha(excess_pv_mapped=False))

        assert result[0]["status"] == "OK"
        check = self._excess_pv_check(result)
        assert check["status"] == "SKIPPED"
        assert "SOLAR_EXPORT" in check["message"]

    def test_unmapped_select_on_emma_install_says_it_is_expected(
        self, controller: HuaweiController
    ) -> None:
        result = controller.check_health(
            self._ha(excess_pv_mapped=False, service_domain="huawei_emma_management")
        )

        check = self._excess_pv_check(result)
        assert check["status"] == "SKIPPED"
        assert "EMMA" in check["message"]
        assert "SOLAR_EXPORT" not in check["message"]

    def test_mapped_select_reports_ok_with_its_current_option(
        self, controller: HuaweiController
    ) -> None:
        result = controller.check_health(
            self._ha(excess_pv_mapped=True, excess_pv_option="fed_to_grid")
        )

        assert result[0]["status"] == "OK"
        check = self._excess_pv_check(result)
        assert check["status"] == "OK"
        assert "fed_to_grid" in check["message"]

    def test_mapped_select_without_state_is_reported_as_warning(
        self, controller: HuaweiController
    ) -> None:
        result = controller.check_health(
            self._ha(excess_pv_mapped=True, excess_pv_option=None)
        )

        assert result[0]["status"] == "WARNING"
        assert self._excess_pv_check(result)["status"] == "WARNING"


class FakeForcibleBattery:
    """Execution model of a LUNA2000's forcible charge/discharge command.

    huawei_solar's forcible_discharge makes the battery push the given power
    to the AC side for a duration, exporting whatever the house doesn't use;
    stop_forcible_charge ends it. The status sensor reports the command
    register's mode ("Stop" / "Charge" / "Discharge"). The fake records what
    the battery is doing in each period and every service call, so a day's
    replay can check both where the battery was forced and how often the
    registers were written.
    """

    def __init__(
        self,
        status_mapped: bool = True,
        mode: str = "Stop",
        discharge_limit_w: int | None = None,
    ) -> None:
        self.status_mapped = status_mapped
        self.mode = mode
        # The battery's own maximum-discharging-power register (W); None = unmapped.
        self.discharge_limit_w = discharge_limit_w
        self.discharge_limit_w_readable = True
        self.inhibit_active = False
        self.device_id_configured = True
        self.discharge_power_w = 0
        self.duration_min = 0
        self.discharge_calls = 0
        self.stop_calls = 0

    def is_sensor_configured(self, sensor_key: str) -> bool:
        if sensor_key == "huawei_forcible_status":
            return self.status_mapped
        if sensor_key == "battery_discharging_power_rate":
            return self.discharge_limit_w is not None
        return False

    def get_discharging_power_rate(self) -> int | None:
        return self.discharge_limit_w if self.discharge_limit_w_readable else None

    def get_discharge_inhibit_active(self) -> bool:
        return self.inhibit_active

    def require_huawei_device_id(self) -> str:
        if not self.device_id_configured:
            raise SystemConfigurationError("Huawei battery device_id not configured")
        return "huawei-battery"

    def get_huawei_forcible_mode(self) -> str:
        if not self.status_mapped:
            raise AssertionError("status read attempted while unmapped")
        return self.mode

    def huawei_forcible_discharge(self, power_w: int, duration_min: int) -> None:
        self.require_huawei_device_id()
        # huawei_solar rejects a power above the battery's maximum (services.py).
        if self.discharge_limit_w is not None and power_w > self.discharge_limit_w:
            raise ValueError(f"power {power_w} W above battery maximum")
        self.mode = "Discharge"
        self.discharge_power_w = power_w
        self.duration_min = duration_min
        self.discharge_calls += 1

    def huawei_stop_forcible_charge(self) -> None:
        self.mode = "Stop"
        self.discharge_power_w = 0
        self.stop_calls += 1


class FakeBatteryWhoseStartTimesOut(FakeForcibleBattery):
    """The forcible_discharge call reaches the battery but HA times out, so
    BESS sees an exception although the export is running (#937)."""

    def huawei_forcible_discharge(self, power_w: int, duration_min: int) -> None:
        super().huawei_forcible_discharge(power_w, duration_min)
        raise TimeoutError("HA did not answer within 10 s")

    def get_huawei_forcible_mode(self) -> str:
        # And the status sensor hasn't refreshed: it still reads Stop.
        return "Stop"


class FakeBatteryWhoseStopFails(FakeForcibleBattery):
    """stop_forcible_charge times out (a stalled Modbus link, #937)."""

    def huawei_stop_forcible_charge(self) -> None:
        self.stop_calls += 1
        raise TimeoutError("HA did not answer within 10 s")


class FakeBatteryWhoseStopTimesOut(FakeForcibleBattery):
    """stop_forcible_charge reaches the battery but HA times out, so BESS sees
    an exception although the battery has stopped (#937)."""

    def huawei_stop_forcible_charge(self) -> None:
        super().huawei_stop_forcible_charge()
        raise TimeoutError("HA did not answer within 10 s")


class FakeBatteryWithStuckDischargeStatus(FakeForcibleBattery):
    """The status sensor still reads Discharge after BESS's stop."""

    def get_huawei_forcible_mode(self) -> str:
        return "Discharge"


class FakeBatteryWithLaggingStatus(FakeForcibleBattery):
    """A forcible battery whose status sensor has not refreshed yet: it still
    reads Stop although a forced discharge is running."""

    def get_huawei_forcible_mode(self) -> str:
        return "Stop"


class FakeBatteryWithStatelessSelect(FakeForcibleBattery):
    """A forcible battery whose excess-PV select is mapped but has no state,
    so the part-A select write fails every period."""

    def is_sensor_configured(self, sensor_key: str) -> bool:
        if sensor_key == "huawei_excess_pv_mode":
            return True
        return super().is_sensor_configured(sensor_key)

    def get_huawei_excess_pv_mode(self) -> str | None:
        return None


def forced_discharge_per_period(
    controller: HuaweiController,
    battery: FakeForcibleBattery,
    intents: list[str],
    actions_kw: list[float],
) -> list[int]:
    """Replay a day's periods as battery_system_manager drives them and
    return the power the battery was forced to discharge at in each (0 when
    not forced)."""
    controller.apply_intents(make_schedule_mock(intents))
    forced = []
    for period, intent in enumerate(intents):
        grid_charge, discharge_rate, block_passive_charging = (
            controller.compute_rates_for_period(period, actions_kw[period])
        )
        with wall_clock_in(period):
            success, error = controller.apply_period(
                battery,
                grid_charge,
                discharge_rate,
                block_passive_charging,
                strategic_intent=intent,
            )
        assert success, error
        forced.append(battery.discharge_power_w if battery.mode == "Discharge" else 0)
    return forced


@contextmanager
def wall_clock_in(period: int, day: int = 1) -> Iterator[None]:
    """Pin the wall clock to a quarter of a day, as the period tick sees it."""
    now = datetime(2026, 12, day, period // 4, (period % 4) * 15, tzinfo=TIMEZONE)
    with (
        patch("core.bess.huawei_controller.time_utils.now", return_value=now),
        patch(
            "core.bess.huawei_controller.time_utils.timestamp_to_period_index",
            side_effect=lambda ts, *_a, **_k: ts.hour * 4 + ts.minute // 15,
        ),
    ):
        yield


def export_day() -> tuple[list[str], list[float]]:
    """Evening export 18:00-19:00 at 3 kW, then house support 19:00-20:00."""
    intents = make_intents({18: "BATTERY_EXPORT", 19: "LOAD_SUPPORT"})
    actions = [0.0] * 96
    for p in range(72, 80):
        actions[p] = -3.0
    return intents, actions


def apply_export_quarter(
    controller: HuaweiController, battery: FakeForcibleBattery, rate: int
) -> tuple[bool, str]:
    """A BATTERY_EXPORT apply as BatterySystemManager sends it: rate 0 in an
    exporting quarter means the discharge inhibit is active."""
    battery.inhibit_active = rate == 0
    return controller.apply_period(
        battery, False, rate, True, strategic_intent="BATTERY_EXPORT"
    )


class TestForcibleBatteryExport:
    """A TOU discharge period only covers the house; BATTERY_EXPORT plans to
    sell stored energy, which on a LUNA2000 takes a forcible discharge."""

    def test_battery_is_forced_to_the_planned_power_only_while_exporting(
        self, controller: HuaweiController
    ) -> None:
        intents, actions = export_day()
        battery = FakeForcibleBattery()

        forced = forced_discharge_per_period(controller, battery, intents, actions)

        for period, intent in enumerate(intents):
            expected = 3000 if intent == "BATTERY_EXPORT" else 0
            assert forced[period] == expected, (period, intent)

    def test_each_command_outlives_its_quarter_so_export_does_not_lapse(
        self, controller: HuaweiController
    ) -> None:
        """The command is re-issued every quarter; it must last past the next
        tick or the battery stops exporting between quarters."""
        intents, actions = export_day()
        battery = FakeForcibleBattery()

        forced_discharge_per_period(controller, battery, intents, actions)

        assert battery.duration_min > 15

    def test_stopped_once_when_the_export_block_ends(
        self, controller: HuaweiController
    ) -> None:
        intents, actions = export_day()
        battery = FakeForcibleBattery()

        forced_discharge_per_period(controller, battery, intents, actions)

        assert battery.discharge_calls == 4
        assert battery.stop_calls == 1

    def test_inhibited_export_quarter_stops_the_battery(
        self, controller: HuaweiController
    ) -> None:
        """The caller zeroes the discharge rate under discharge inhibit (e.g.
        an EV charging); a forced export already running must end."""
        controller.apply_intents(make_schedule_mock(export_day()[0]))
        battery = FakeForcibleBattery(mode="Discharge")
        battery.inhibit_active = True

        success, error = controller.apply_period(
            battery, False, 0, True, strategic_intent="BATTERY_EXPORT"
        )

        assert success, error
        assert battery.mode == "Stop"

    def test_a_forced_export_left_running_by_a_restart_is_stopped(
        self, controller: HuaweiController
    ) -> None:
        """BESS restarted mid-export: the battery still reports Discharge and
        the plan has moved on, so the first non-export period stops it."""
        controller.apply_intents(make_schedule_mock(make_intents({})))
        battery = FakeForcibleBattery(mode="Discharge")

        success, error = controller.apply_period(
            battery, False, 0, False, strategic_intent="IDLE"
        )

        assert success, error
        assert battery.mode == "Stop"

    def test_unmapped_status_sensor_leaves_export_to_the_tou_period(
        self, controller: HuaweiController
    ) -> None:
        """Without the status sensor BESS cannot tell when a stop is needed,
        so it does not start what it could not reliably end."""
        intents, actions = export_day()
        battery = FakeForcibleBattery(status_mapped=False)

        forced = forced_discharge_per_period(controller, battery, intents, actions)

        assert not any(forced)
        assert battery.discharge_calls == 0
        assert battery.stop_calls == 0

    def test_a_failed_select_write_still_stops_the_export(
        self, controller: HuaweiController
    ) -> None:
        """The select write failing must not skip the stop: the export block
        is over and the battery would keep force-exporting until the command
        runs out (#939). The period still reports the select failure."""
        controller.apply_intents(make_schedule_mock(export_day()[0]))
        battery = FakeBatteryWithStatelessSelect(mode="Discharge")

        success, error = controller.apply_period(
            battery, False, 100, False, strategic_intent="LOAD_SUPPORT"
        )

        assert battery.mode == "Stop"
        assert not success
        assert "excess PV select" in error

    def test_unrecognised_status_fails_the_period_instead_of_skipping_the_stop(
        self, controller: HuaweiController
    ) -> None:
        """huawei_solar 3.2.4 publishes "Stop" / "Charge" / "Discharge". Any
        other value means the integration changed: treating it as "not
        discharging" would silently never stop an export (#939)."""
        controller.apply_intents(make_schedule_mock(make_intents({})))
        battery = FakeForcibleBattery(mode="StorageForcibleChargeDischarge.DISCHARGE")

        success, error = controller.apply_period(
            battery, False, 0, False, strategic_intent="IDLE"
        )

        assert not success
        assert "unrecognised" in error

    def test_repeated_applies_within_a_quarter_issue_the_export_once(
        self, controller: HuaweiController
    ) -> None:
        """The discharge-inhibit check re-applies the period every minute while
        a write keeps failing. Re-issuing the 16-minute command each time is a
        Modbus write flood (#943); one command per quarter is enough (#939)."""
        controller.apply_intents(make_schedule_mock(export_day()[0]))
        battery = FakeBatteryWithStatelessSelect()

        with wall_clock_in(72):
            for _ in range(15):
                controller.apply_period(
                    battery, False, 100, True, strategic_intent="BATTERY_EXPORT"
                )

        assert battery.discharge_calls == 1

    def test_next_quarter_reissues_the_export(
        self, controller: HuaweiController
    ) -> None:
        """An export started late in a quarter (e.g. on an inhibit release at
        minute 12) must still be renewed at the next tick, or it lapses before
        that quarter ends."""
        controller.apply_intents(make_schedule_mock(export_day()[0]))
        battery = FakeForcibleBattery()

        for period in (72, 73):
            with wall_clock_in(period):
                controller.apply_period(
                    battery, False, 100, True, strategic_intent="BATTERY_EXPORT"
                )

        assert battery.discharge_calls == 2

    def test_export_bess_started_is_stopped_even_if_the_status_lags(
        self, controller: HuaweiController
    ) -> None:
        """huawei_solar may not have refreshed the status sensor yet after BESS
        started a forced discharge; BESS's own record of issuing it is enough
        to send the stop (#939)."""
        controller.apply_intents(make_schedule_mock(export_day()[0]))
        battery = FakeBatteryWithLaggingStatus()

        with wall_clock_in(72):
            controller.apply_period(
                battery, False, 100, True, strategic_intent="BATTERY_EXPORT"
            )
        with wall_clock_in(76):
            success, error = controller.apply_period(
                battery, False, 0, False, strategic_intent="IDLE"
            )

        assert success, error
        assert battery.stop_calls == 1

    def test_unreadable_battery_maximum_fails_the_period_instead_of_exporting(
        self, controller: HuaweiController
    ) -> None:
        """huawei_solar rejects a power above the battery's maximum, so an
        uncapped call is a guess, not a fallback: the period fails visibly
        and goes to retry (rules.md: no silent degradation)."""
        controller.apply_intents(make_schedule_mock(export_day()[0]))
        battery = FakeForcibleBattery(discharge_limit_w=2000)
        battery.discharge_limit_w_readable = False

        with wall_clock_in(72):
            success, error = controller.apply_period(
                battery, False, 100, True, strategic_intent="BATTERY_EXPORT"
            )

        assert not success
        assert "maximum discharging power" in error
        assert battery.discharge_calls == 0

    def test_export_that_timed_out_but_ran_is_still_stopped(
        self, controller: HuaweiController
    ) -> None:
        """A start that raised may still have reached the battery. BESS must
        treat it as possibly running, so the next non-export quarter stops it
        without relying on a status sensor that may read Stop (#939)."""
        controller.apply_intents(make_schedule_mock(export_day()[0]))
        battery = FakeBatteryWhoseStartTimesOut()

        with wall_clock_in(72):
            success, _ = controller.apply_period(
                battery, False, 100, True, strategic_intent="BATTERY_EXPORT"
            )
        assert not success
        with wall_clock_in(76):
            controller.apply_period(battery, False, 0, False, strategic_intent="IDLE")

        assert battery.stop_calls == 1

    def test_stop_is_not_resent_every_minute_while_the_status_lags(
        self, controller: HuaweiController
    ) -> None:
        """After BESS's own stop, a sensor still reading Discharge must not
        make each minute's re-apply send another stop (#939)."""
        controller.apply_intents(make_schedule_mock(export_day()[0]))
        battery = FakeBatteryWithStuckDischargeStatus()

        with wall_clock_in(72):
            controller.apply_period(
                battery, False, 100, True, strategic_intent="BATTERY_EXPORT"
            )
        with wall_clock_in(76):
            for _ in range(5):
                controller.apply_period(
                    battery, False, 0, False, strategic_intent="IDLE"
                )

        assert battery.stop_calls == 1

    def test_failed_start_is_not_resent_within_the_quarter(
        self, controller: HuaweiController
    ) -> None:
        """At most one start command per quarter: on a stalled link (#937) a
        failing start re-sent on every per-minute re-apply is the #943 write
        flood. The period keeps reporting the failure (#939)."""
        controller.apply_intents(make_schedule_mock(export_day()[0]))
        battery = FakeBatteryWhoseStartTimesOut()

        with wall_clock_in(72):
            results = [
                controller.apply_period(
                    battery, False, 100, True, strategic_intent="BATTERY_EXPORT"
                )
                for _ in range(15)
            ]

        assert battery.discharge_calls == 1
        assert not any(success for success, _ in results)

    def test_failed_start_is_not_resent_at_another_power_within_the_quarter(
        self, controller: HuaweiController
    ) -> None:
        """A mid-quarter re-plan changes the power while a retry still carries
        the old one; alternating them must not defeat the one-start bound on
        a stalled link (#939)."""
        controller.apply_intents(make_schedule_mock(export_day()[0]))
        battery = FakeBatteryWhoseStartTimesOut()

        with wall_clock_in(72):
            for rate in (100, 60, 100, 60):
                controller.apply_period(
                    battery, False, rate, True, strategic_intent="BATTERY_EXPORT"
                )

        assert battery.discharge_calls == 1

    def test_failed_start_is_tried_again_next_quarter(
        self, controller: HuaweiController
    ) -> None:
        controller.apply_intents(make_schedule_mock(export_day()[0]))
        battery = FakeBatteryWhoseStartTimesOut()

        for period in (72, 73):
            with wall_clock_in(period):
                controller.apply_period(
                    battery, False, 100, True, strategic_intent="BATTERY_EXPORT"
                )

        assert battery.discharge_calls == 2

    def test_failed_stop_is_not_resent_within_the_quarter(
        self, controller: HuaweiController
    ) -> None:
        """Same bound for stops; the battery ends a forced discharge on its own
        within 16 minutes, and the next quarter tries again."""
        controller.apply_intents(make_schedule_mock(export_day()[0]))
        battery = FakeBatteryWhoseStopFails()

        with wall_clock_in(72):
            controller.apply_period(
                battery, False, 100, True, strategic_intent="BATTERY_EXPORT"
            )
        with wall_clock_in(76):
            results = [
                controller.apply_period(
                    battery, False, 0, False, strategic_intent="IDLE"
                )
                for _ in range(5)
            ]
        assert battery.stop_calls == 1
        assert not any(success for success, _ in results)

        with wall_clock_in(77):
            controller.apply_period(battery, False, 0, False, strategic_intent="IDLE")
        assert battery.stop_calls == 2

    def test_same_quarter_on_a_later_day_checks_the_status_again(
        self, controller: HuaweiController
    ) -> None:
        """The quarter index repeats every day; a stop yesterday at 18:15 must
        not skip today's 18:15 check for a forced discharge BESS didn't start."""
        controller.apply_intents(make_schedule_mock(export_day()[0]))
        battery = FakeForcibleBattery()

        with wall_clock_in(72, day=1):
            controller.apply_period(
                battery, False, 100, True, strategic_intent="BATTERY_EXPORT"
            )
        with wall_clock_in(76, day=1):
            controller.apply_period(battery, False, 0, False, strategic_intent="IDLE")
        battery.mode = "Discharge"  # e.g. a user automation, overnight
        with wall_clock_in(76, day=2):
            controller.apply_period(battery, False, 0, False, strategic_intent="IDLE")

        assert battery.stop_calls == 2

    def test_replayed_export_is_not_started_once_the_plan_changed(
        self, controller: HuaweiController
    ) -> None:
        """A period retry replays the intent it captured; if a re-plan has
        made this quarter LOAD_SUPPORT since, no export starts (#939)."""
        controller.apply_intents(make_schedule_mock(export_day()[0]))
        battery = FakeForcibleBattery()

        with wall_clock_in(76):  # the current plan: LOAD_SUPPORT
            success, error = controller.apply_period(
                battery, False, 100, True, strategic_intent="BATTERY_EXPORT"
            )

        assert success, error
        assert battery.discharge_calls == 0

    def test_export_resumes_when_inhibit_lifts_within_the_quarter(
        self, controller: HuaweiController
    ) -> None:
        """The inhibit stops the export; its release must restart it, or the
        battery sits idle until the next quarter while the period reads as
        applied (#939)."""
        controller.apply_intents(make_schedule_mock(export_day()[0]))
        battery = FakeForcibleBattery()

        with wall_clock_in(72):
            for rate in (100, 0, 100):
                success, error = apply_export_quarter(controller, battery, rate)
                assert success, error

        assert battery.discharge_calls == 2
        assert battery.stop_calls == 1
        assert battery.mode == "Discharge"

    def test_export_resumes_after_a_stop_that_timed_out_but_ran(
        self, controller: HuaweiController
    ) -> None:
        """A stop that raised may still have stopped the battery (#937), so
        the inhibit release must restart the export rather than report
        success while the battery sits idle (#939)."""
        controller.apply_intents(make_schedule_mock(export_day()[0]))
        battery = FakeBatteryWhoseStopTimesOut()

        with wall_clock_in(72):
            for rate in (100, 0, 100, 100):
                apply_export_quarter(controller, battery, rate)

        assert battery.discharge_calls == 2
        assert battery.mode == "Discharge"

    def test_repeated_applies_after_an_inhibit_change_send_no_more_commands(
        self, controller: HuaweiController
    ) -> None:
        """A period retry, or apply_discharge_inhibit retrying a failed write
        each minute, repeats the same apply; that must not re-send (#943)."""
        controller.apply_intents(make_schedule_mock(export_day()[0]))
        battery = FakeForcibleBattery()

        with wall_clock_in(72):
            for rate in (100, 100, 0, 0, 100, 100):
                apply_export_quarter(controller, battery, rate)

        assert battery.discharge_calls == 2
        assert battery.stop_calls == 1

    def test_replayed_rate_does_not_restart_the_export_under_inhibit(
        self, controller: HuaweiController
    ) -> None:
        """A period retry replays the rate it captured, not the inhibit-gated
        one (#952). Once the inhibit stopped the export, that replay must not
        start it again while the inhibit is still active (#939)."""
        controller.apply_intents(make_schedule_mock(export_day()[0]))
        battery = FakeForcibleBattery()

        with wall_clock_in(72):
            controller.apply_period(
                battery, False, 100, True, strategic_intent="BATTERY_EXPORT"
            )
            battery.inhibit_active = True
            controller.apply_period(
                battery, False, 0, True, strategic_intent="BATTERY_EXPORT"
            )
            success, error = controller.apply_period(
                battery, False, 100, True, strategic_intent="BATTERY_EXPORT"
            )

        assert success, error
        assert battery.discharge_calls == 1
        assert battery.mode == "Stop"

    def test_replayed_zero_rate_does_not_stop_the_export_after_inhibit_lifted(
        self, controller: HuaweiController
    ) -> None:
        """The quarter started inhibited and its write failed, so the retry
        replays rate 0. The inhibit has lifted and the export resumed since;
        the replay must not stop it (#939, #952)."""
        controller.apply_intents(make_schedule_mock(export_day()[0]))
        battery = FakeForcibleBattery()

        with wall_clock_in(72):
            apply_export_quarter(controller, battery, 0)
            apply_export_quarter(controller, battery, 100)
            success, error = controller.apply_period(
                battery, False, 0, True, strategic_intent="BATTERY_EXPORT"
            )

        assert success, error
        assert battery.stop_calls == 0
        assert battery.mode == "Discharge"

    def test_owed_export_is_stopped_when_the_plan_exports_nothing(
        self, controller: HuaweiController
    ) -> None:
        """A BATTERY_EXPORT quarter with no planned action writes rate 0
        without any inhibit; the export still running from the quarter
        before must end, not be taken for a stale replay (#939)."""
        controller.apply_intents(make_schedule_mock(export_day()[0]))
        assert isinstance(controller._schedule_store, IntentsAsStoredPlan)
        controller._schedule_store.no_action_periods = {73}
        battery = FakeForcibleBattery()

        with wall_clock_in(72):
            apply_export_quarter(controller, battery, 100)
        with wall_clock_in(73):
            success, error = controller.apply_period(
                battery, False, 0, True, strategic_intent="BATTERY_EXPORT"
            )

        assert success, error
        assert battery.stop_calls == 1
        assert battery.mode == "Stop"

    def test_missing_device_id_marks_no_stop_owed(
        self, controller: HuaweiController
    ) -> None:
        """Without a device ID the start fails before any service call, so
        nothing reached the battery and no stop is owed — or every platform
        switch would fail until restart (#939)."""
        controller.apply_intents(make_schedule_mock(export_day()[0]))
        battery = FakeForcibleBattery()
        battery.device_id_configured = False

        with wall_clock_in(72):
            success, error = apply_export_quarter(controller, battery, 100)
        controller.leave_control_mode(battery)

        assert not success
        assert "device_id" in error
        assert battery.discharge_calls == 0
        assert battery.stop_calls == 0

    def test_replayed_period_with_another_intent_does_not_stop_the_export(
        self, controller: HuaweiController
    ) -> None:
        """A retry of the previous quarter's failed LOAD_SUPPORT write fires
        after this quarter's export started. The current plan still exports,
        so the replay must not stop it (#939, #952)."""
        controller.apply_intents(make_schedule_mock(export_day()[0]))
        battery = FakeForcibleBattery()

        with wall_clock_in(72):
            controller.apply_period(
                battery, False, 100, True, strategic_intent="BATTERY_EXPORT"
            )
            success, error = controller.apply_period(
                battery, False, 100, False, strategic_intent="LOAD_SUPPORT"
            )

        assert success, error
        assert battery.stop_calls == 0
        assert battery.mode == "Discharge"

    def test_start_sent_after_a_failed_stop_is_still_stopped(
        self, controller: HuaweiController
    ) -> None:
        """A failed stop bounds re-sending that stop, not stopping a start BESS
        sends later in the same quarter (#939)."""
        controller.apply_intents(make_schedule_mock(export_day()[0]))
        battery = FakeBatteryWhoseStopFails(mode="Discharge")

        with wall_clock_in(72):
            for rate in (0, 100, 0, 0):
                apply_export_quarter(controller, battery, rate)

        assert battery.discharge_calls == 1
        assert battery.stop_calls == 2

    def test_zero_battery_maximum_fails_the_period_instead_of_sending_0_w(
        self, controller: HuaweiController
    ) -> None:
        """A BMS limit can drop the battery's maximum discharging power to 0;
        a 0 W forcible discharge is not an export (#939)."""
        controller.apply_intents(make_schedule_mock(export_day()[0]))
        battery = FakeForcibleBattery(discharge_limit_w=0)

        with wall_clock_in(72):
            success, error = controller.apply_period(
                battery, False, 100, True, strategic_intent="BATTERY_EXPORT"
            )

        assert not success
        assert "0 W" in error
        assert battery.discharge_calls == 0

    def test_platform_switch_stops_an_export_bess_started(
        self, controller: HuaweiController
    ) -> None:
        """BatterySystemManager calls leave_control_mode on the outgoing
        controller; the next platform's controller won't end a Huawei forced
        discharge (#939)."""
        controller.apply_intents(make_schedule_mock(export_day()[0]))
        battery = FakeForcibleBattery()
        with wall_clock_in(72):
            controller.apply_period(
                battery, False, 100, True, strategic_intent="BATTERY_EXPORT"
            )

        controller.leave_control_mode(battery)

        assert battery.stop_calls == 1
        assert battery.mode == "Stop"

    def test_platform_switch_without_an_export_sends_nothing(
        self, controller: HuaweiController
    ) -> None:
        battery = FakeForcibleBattery()

        controller.leave_control_mode(battery)

        assert battery.stop_calls == 0

    def test_owed_stop_is_sent_after_the_sensor_was_unmapped(
        self, controller: HuaweiController
    ) -> None:
        """Unmapping the status sensor mid-export must not leave BESS's own
        forced discharge running against the plan (#939)."""
        controller.apply_intents(make_schedule_mock(export_day()[0]))
        battery = FakeForcibleBattery()
        with wall_clock_in(75):
            controller.apply_period(
                battery, False, 100, True, strategic_intent="BATTERY_EXPORT"
            )

        battery.status_mapped = False
        with wall_clock_in(76):
            controller.apply_period(
                battery, False, 100, False, strategic_intent="LOAD_SUPPORT"
            )

        assert battery.stop_calls == 1

    def test_export_started_after_an_orphan_stop_is_still_stopped(
        self, controller: HuaweiController
    ) -> None:
        """Stopping a forced discharge left by a restart must not use up the
        quarter's stop if BESS then starts its own export in that quarter."""
        controller.apply_intents(make_schedule_mock(export_day()[0]))
        battery = FakeForcibleBattery(mode="Discharge")

        with wall_clock_in(72):
            for rate in (0, 100, 0):
                apply_export_quarter(controller, battery, rate)

        assert battery.stop_calls == 2
        assert battery.mode == "Stop"

    def test_export_power_is_capped_at_the_battery_maximum(
        self, controller: HuaweiController
    ) -> None:
        """BESS's max discharge power can be set above the battery's own
        register; huawei_solar would reject every export call (#939)."""
        intents, actions = export_day()
        battery = FakeForcibleBattery(discharge_limit_w=2000)

        forced = forced_discharge_per_period(controller, battery, intents, actions)

        assert max(forced) == 2000


@contextmanager
def wall_clock_at(day: int, hour: int, minute: int) -> Iterator[None]:
    """Pin the wall clock to a minute of a day (December 2026)."""
    now = datetime(2026, 12, day, hour, minute, tzinfo=TIMEZONE)
    with (
        patch("core.bess.huawei_controller.time_utils.now", return_value=now),
        patch(
            "core.bess.huawei_controller.time_utils.timestamp_to_period_index",
            side_effect=lambda ts, *_a, **_k: ts.hour * 4 + ts.minute // 15,
        ),
    ):
        yield


def store_day_plan(
    store: ScheduleStore,
    day: int,
    intents: list[str],
    stored_at: tuple[int, int],
    quarters: int = 96,
) -> None:
    """Store an optimization result for December ``day`` the way
    battery_system_manager does, at ``stored_at`` (hour, minute) on day 1,
    covering its first ``quarters`` quarters."""
    period_data = [
        planned_period(
            period, time_utils.period_start(date(2026, 12, day), period), intent
        )
        for period, intent in enumerate(intents[:quarters])
    ]
    with wall_clock_at(1, *stored_at):
        store.store_schedule(
            OptimizationResult(input_data={}, period_data=period_data),
            optimization_period=0,
        )


def prepare_next_day(
    controller: HuaweiController,
    store: ScheduleStore,
    tomorrow: list[str],
    written: bool,
) -> None:
    """The 23:55 prepare_next_day run: tomorrow's result is stored, then
    either applied (apply_intents) or, when it doesn't differ enough to be
    written, only handed over as the internal plan (battery_system_manager's
    not-apply branch)."""
    store_day_plan(store, 2, tomorrow, stored_at=(23, 55))
    schedule = make_schedule_mock(tomorrow)
    if written:
        controller.apply_intents(schedule)
    else:
        controller.strategic_intents = tomorrow
        controller.current_schedule = schedule


class TestExportPlanAcrossMidnight:
    """From 23:55 the controller holds tomorrow's plan while today's last
    quarter is still running; the export must follow today's plan (#939)."""

    @pytest.fixture
    def store(self, tmp_path: Path) -> ScheduleStore:
        return ScheduleStore(persist_path=tmp_path / "intents.json")

    @pytest.fixture
    def midnight_controller(
        self, battery_settings: BatterySettings, store: ScheduleStore
    ) -> HuaweiController:
        return HuaweiController(battery_settings=battery_settings, schedule_store=store)

    @pytest.mark.parametrize("written", [True, False], ids=["written", "internal"])
    def test_inhibit_release_at_2357_resumes_todays_export(
        self,
        midnight_controller: HuaweiController,
        store: ScheduleStore,
        written: bool,
    ) -> None:
        """Today 23:45 exports, tomorrow 23:45 is IDLE. The inhibit stopped the
        export; its release at 23:57 must start it again."""
        controller = midnight_controller
        today = ["IDLE"] * 96
        today[95] = "BATTERY_EXPORT"
        store_day_plan(store, 1, today, stored_at=(23, 45))
        controller.apply_intents(make_schedule_mock(today))
        battery = FakeForcibleBattery()

        with wall_clock_at(1, 23, 45):
            controller.apply_period(
                battery, False, 100, True, strategic_intent="BATTERY_EXPORT"
            )
        battery.inhibit_active = True
        with wall_clock_at(1, 23, 50):
            controller.apply_period(
                battery, False, 0, True, strategic_intent="BATTERY_EXPORT"
            )
        assert battery.mode == "Stop"

        prepare_next_day(controller, store, ["IDLE"] * 96, written)
        battery.inhibit_active = False
        with wall_clock_at(1, 23, 57):
            success, error = controller.apply_period(
                battery, False, 100, True, strategic_intent="BATTERY_EXPORT"
            )

        assert success, error
        assert battery.discharge_calls == 2
        assert battery.stop_calls == 1
        assert battery.mode == "Discharge"

    @pytest.mark.parametrize(
        ("written", "today_quarters"),
        [(True, 96), (False, 96), (True, 95)],
        ids=["written", "internal", "no-stored-plan-for-2345"],
    )
    def test_owed_stop_at_2357_is_sent_when_tomorrow_exports(
        self,
        midnight_controller: HuaweiController,
        store: ScheduleStore,
        written: bool,
        today_quarters: int,
    ) -> None:
        """Today 23:30 exports and 23:45 is IDLE; tomorrow 23:45 exports. The
        23:45 write never got to stop BESS's export (the quarterly update
        failed), so the next apply, at 23:57, owes the stop. Tomorrow's 23:45
        must not make it look like an export quarter — nor, with no stored
        plan for today's 23:45, may the stop be dropped."""
        controller = midnight_controller
        today = ["IDLE"] * 96
        today[94] = "BATTERY_EXPORT"
        tomorrow = ["IDLE"] * 96
        tomorrow[95] = "BATTERY_EXPORT"
        store_day_plan(store, 1, today, stored_at=(23, 30), quarters=today_quarters)
        controller.apply_intents(make_schedule_mock(today))
        battery = FakeForcibleBattery()

        with wall_clock_at(1, 23, 30):
            controller.apply_period(
                battery, False, 100, True, strategic_intent="BATTERY_EXPORT"
            )
        assert battery.mode == "Discharge"

        prepare_next_day(controller, store, tomorrow, written)
        with wall_clock_at(1, 23, 57):
            success, error = controller.apply_period(
                battery, False, 0, False, strategic_intent="IDLE"
            )

        assert success, error
        assert battery.mode == "Stop"
        assert battery.stop_calls == 1

    @pytest.mark.parametrize("written", [True, False], ids=["written", "internal"])
    def test_tomorrows_plan_takes_over_at_midnight(
        self,
        midnight_controller: HuaweiController,
        store: ScheduleStore,
        written: bool,
    ) -> None:
        """At 00:00 the plan loaded at 23:55 is today's: its export starts."""
        controller = midnight_controller
        store_day_plan(store, 1, ["IDLE"] * 96, stored_at=(23, 45))
        tomorrow = ["IDLE"] * 96
        tomorrow[0] = "BATTERY_EXPORT"
        prepare_next_day(controller, store, tomorrow, written)
        battery = FakeForcibleBattery()

        with wall_clock_at(2, 0, 0):
            success, error = controller.apply_period(
                battery, False, 100, True, strategic_intent="BATTERY_EXPORT"
            )

        assert success, error
        assert battery.discharge_calls == 1
        assert battery.mode == "Discharge"


class TestCheckHealthReportsForcibleStatusSensor:
    """Without the forcible status sensor, BATTERY_EXPORT stays a TOU
    discharge period that only covers the house. That must be visible in
    System Health, so a user whose export periods don't export can see why
    (#925) — but as SKIPPED, not a WARNING, since it is an optional sensor."""

    @staticmethod
    def _ha(
        status_mapped: bool,
        status_value: str = "Stop",
        status_readable: bool = True,
        read_error: Exception | None = None,
        service_domain: str = "huawei_solar",
    ) -> MagicMock:
        ha = MagicMock()
        ha.service_domain = service_domain
        ha.is_sensor_configured.side_effect = lambda key: (
            status_mapped if key == "huawei_forcible_status" else True
        )
        ha.get_huawei_working_mode.return_value = "time_of_use_luna2000"
        ha.get_huawei_excess_pv_mode.return_value = "charge"
        ha.get_huawei_forcible_mode.return_value = status_value
        if not status_readable:
            ha.get_huawei_forcible_mode.side_effect = read_error or (
                SystemConfigurationError("entity unavailable")
            )
        return ha

    @staticmethod
    def _forcible_check(result: list) -> dict:
        return next(c for c in result[0]["checks"] if "forcible" in c["component"])

    def test_unmapped_sensor_is_shown_without_lowering_battery_control(
        self, controller: HuaweiController
    ) -> None:
        result = controller.check_health(self._ha(status_mapped=False))

        assert result[0]["status"] == "OK"
        check = self._forcible_check(result)
        assert check["status"] == "SKIPPED"
        assert "BATTERY_EXPORT" in check["message"]

    def test_mapped_sensor_reports_ok_with_its_current_state(
        self, controller: HuaweiController
    ) -> None:
        result = controller.check_health(
            self._ha(status_mapped=True, status_value="Discharge")
        )

        assert result[0]["status"] == "OK"
        check = self._forcible_check(result)
        assert check["status"] == "OK"
        assert "Discharge" in check["message"]

    def test_unreadable_sensor_is_reported_as_warning(
        self, controller: HuaweiController
    ) -> None:
        result = controller.check_health(
            self._ha(status_mapped=True, status_readable=False)
        )

        assert result[0]["status"] == "WARNING"
        assert self._forcible_check(result)["status"] == "WARNING"

    def test_any_read_error_is_a_warning_not_a_crash(
        self, controller: HuaweiController
    ) -> None:
        """An HTTP error from the read must not take the whole health check
        down (#939)."""
        result = controller.check_health(
            self._ha(
                status_mapped=True,
                status_readable=False,
                read_error=ValueError("HTTP 502"),
            )
        )

        assert self._forcible_check(result)["status"] == "WARNING"

    def test_unrecognised_mode_is_a_warning(self, controller: HuaweiController) -> None:
        result = controller.check_health(
            self._ha(status_mapped=True, status_value="discharging")
        )

        check = self._forcible_check(result)
        assert check["status"] == "WARNING"
        assert "discharging" in check["message"]
