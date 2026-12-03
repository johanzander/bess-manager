"""Tests for period-level hardware write retry logic."""

from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from core.bess.battery_system_manager import BatterySystemManager
from core.bess.execution_model import LOAD_SUPPORT_CEILING
from core.bess.runtime_failure_tracker import RuntimeFailureTracker
from core.bess.settings import BatterySettings
from core.bess.time_utils import TIMEZONE


def _make_bsm_with_mocks():
    """Create a minimal BSM with mocked dependencies for retry testing."""
    bsm = BatterySystemManager.__new__(BatterySystemManager)
    bsm._inverter_controller = MagicMock()
    # PlatformCapabilities validates this declaration; a bare MagicMock is not one.
    bsm._inverter_controller.load_support_delivery = LOAD_SUPPORT_CEILING
    bsm._controller = MagicMock()
    # A real SoC, not a bare MagicMock: the write path reads it to decide
    # whether the battery is on its reserve floor (#592). Well above the
    # default min_soc, so these retry tests keep exercising the ordinary
    # (not-at-floor) case they were written for.
    bsm._controller.get_battery_soc.return_value = 50.0
    bsm._runtime_failure_tracker = MagicMock()
    bsm._scheduler = MagicMock()
    bsm._last_applied_discharge_rate = 0
    bsm._last_period_write_ok_at = None
    bsm.battery_settings = BatterySettings()
    # The write path reads the DP's discharge verdict for the period (#786).
    # No stored period means no verdict, which is the hold -- the case these
    # retry tests were written for.
    bsm.schedule_store = MagicMock()
    bsm.schedule_store.get_period_data_at.return_value = None
    return bsm


_WALL_CLOCK_PERIOD = {"period": 68}


@pytest.fixture(autouse=True)
def wall_clock_period() -> Iterator[dict[str, int]]:
    """The period the wall clock is in when a retry fires. A retry only
    replays its own period, so tests pin the clock to the period they retry
    unless they move it on deliberately."""
    _WALL_CLOCK_PERIOD["period"] = 68
    with patch(
        "core.bess.battery_system_manager.time_utils.timestamp_to_period_index",
        side_effect=lambda *_args, **_kwargs: _WALL_CLOCK_PERIOD["period"],
    ):
        yield _WALL_CLOCK_PERIOD


class TestSchedulePeriodRetry:
    """Test _schedule_period_retry scheduling and callback behaviour."""

    def test_schedules_job_on_first_attempt(self):
        bsm = _make_bsm_with_mocks()
        bsm._schedule_period_retry(68, True, 50)

        bsm._scheduler.add_job.assert_called_once()
        _args, kwargs = bsm._scheduler.add_job.call_args
        assert kwargs["misfire_grace_time"] == 60

    def test_skipped_when_no_scheduler(self):
        bsm = _make_bsm_with_mocks()
        bsm._scheduler = None
        # Should not raise
        bsm._schedule_period_retry(68, True, 50)

    def test_retry_callback_success_dismisses_banner(self):
        bsm = _make_bsm_with_mocks()
        bsm._inverter_controller.apply_period.return_value = (True, "")
        bsm._controller.get_discharge_inhibit_active.return_value = False

        bsm._schedule_period_retry(68, True, 50)
        # Extract and call the retry callback
        callback = bsm._scheduler.add_job.call_args[0][0]
        callback()

        bsm._runtime_failure_tracker.dismiss_by_category.assert_called_with(
            "period_apply"
        )
        # No new failure recorded on success
        bsm._runtime_failure_tracker.record_failure.assert_not_called()
        assert bsm._last_applied_discharge_rate == 50

    def test_retry_callback_replays_frozen_charge_rate(self) -> None:
        """#754: charge_rate must be captured at the original period, same
        as grid_charge/discharge_rate, and replayed unchanged on retry --
        never re-derived from wall-clock time when the retry actually
        fires (which could be a different period, planned at a different
        rate)."""
        bsm = _make_bsm_with_mocks()
        bsm._inverter_controller.apply_period.return_value = (True, "")

        bsm._schedule_period_retry(68, True, 50, charge_rate=32)
        callback = bsm._scheduler.add_job.call_args[0][0]
        callback()

        # charge_rate is positional index 6: (controller, grid_charge,
        # discharge_rate, block_passive_charging, strategic_intent,
        # at_reserve_floor, charge_rate, discharge_authorized).
        assert bsm._inverter_controller.apply_period.call_args[0][6] == 32

    def test_retry_callback_replays_frozen_discharge_authorized(self) -> None:
        """#786: the DP's verdict is captured at the original period and
        replayed unchanged on retry, for the same reason as charge_rate -- by
        the time the retry fires the wall clock may be in a period whose
        verdict differs."""
        bsm = _make_bsm_with_mocks()
        bsm._inverter_controller.apply_period.return_value = (True, "")
        bsm._controller.get_discharge_inhibit_active.return_value = False

        bsm._schedule_period_retry(68, True, 50, discharge_authorized=True)
        callback = bsm._scheduler.add_job.call_args[0][0]
        callback()

        assert bsm._inverter_controller.apply_period.call_args[0][7] is True

    def test_retry_callback_rereads_the_discharge_inhibit(self) -> None:
        """The captured value is the plan's; the inhibit is live state, so an
        inhibit that started after the first attempt withdraws the release."""
        bsm = _make_bsm_with_mocks()
        bsm._inverter_controller.apply_period.return_value = (True, "")
        bsm._controller.get_discharge_inhibit_active.return_value = True

        bsm._schedule_period_retry(68, True, 50, discharge_authorized=True)
        callback = bsm._scheduler.add_job.call_args[0][0]
        callback()

        assert bsm._inverter_controller.apply_period.call_args[0][7] is False

    def test_retry_callback_zeroes_the_discharge_rate_under_an_active_inhibit(
        self,
    ) -> None:
        """The inhibit is live state, and the first attempt's rate predates
        it. Replaying that rate would restart the discharge the inhibit
        handler has just stopped — on Huawei, a 16-minute forced export
        while the EV charges (#939)."""
        bsm = _make_bsm_with_mocks()
        bsm._inverter_controller.apply_period.return_value = (True, "")
        bsm._controller.get_discharge_inhibit_active.return_value = True

        bsm._schedule_period_retry(68, False, 60, strategic_intent="BATTERY_EXPORT")
        bsm._scheduler.add_job.call_args[0][0]()

        assert bsm._inverter_controller.apply_period.call_args[0][2] == 0
        assert bsm._last_applied_discharge_rate == 0

    def test_dropped_retry_still_reports_the_failure(
        self, wall_clock_period: dict[str, int]
    ) -> None:
        """A retry exists only because a write failed. Dropping it at the end
        of the period must not drop the failure: the period_apply banner
        (#875) appears only once retries end (#939)."""
        bsm = _make_bsm_with_mocks()

        bsm._schedule_period_retry(68, False, 60, strategic_intent="BATTERY_EXPORT")
        wall_clock_period["period"] = 69
        bsm._scheduler.add_job.call_args[0][0]()

        bsm._runtime_failure_tracker.record_failure.assert_called_once()

    def test_dropped_retry_reports_the_original_error(
        self, wall_clock_period: dict[str, int]
    ) -> None:
        bsm = _make_bsm_with_mocks()

        bsm._schedule_period_retry(
            68, False, 60, last_error="forcible_discharge rejected: power too high"
        )
        wall_clock_period["period"] = 69
        bsm._scheduler.add_job.call_args[0][0]()

        reported = bsm._runtime_failure_tracker.record_failure.call_args
        assert "power too high" in str(reported)

    def test_dropped_retry_is_not_reported_after_a_later_period_applied(
        self, wall_clock_period: dict[str, int]
    ) -> None:
        """The next period's own write succeeded and cleared the banner; the
        hardware follows the plan again, so the old failure is history (#939)."""
        bsm = _make_bsm_with_mocks()
        start = datetime(2026, 1, 1, 17, 7, tzinfo=TIMEZONE)
        with patch(
            "core.bess.battery_system_manager.time_utils.now", return_value=start
        ):
            bsm._schedule_period_retry(68, False, 60, last_error="timeout")
        bsm._last_period_write_ok_at = start + timedelta(minutes=8)

        wall_clock_period["period"] = 69
        bsm._scheduler.add_job.call_args[0][0]()

        bsm._runtime_failure_tracker.record_failure.assert_not_called()

    def test_end_of_period_check_reads_the_same_clock_as_the_retry_time(
        self,
    ) -> None:
        """The retry is scheduled on time_utils.now(); judging "has its period
        ended" on datetime.now() instead makes an in-process replay that
        patches time_utils.now drop every retry (#939)."""
        bsm = _make_bsm_with_mocks()
        bsm._inverter_controller.apply_period.return_value = (True, "")
        bsm._controller.get_discharge_inhibit_active.return_value = False
        replay_now = datetime(2026, 1, 1, 17, 3, tzinfo=TIMEZONE)

        with (
            patch(
                "core.bess.battery_system_manager.time_utils.now",
                return_value=replay_now,
            ),
            patch(
                "core.bess.battery_system_manager.time_utils.timestamp_to_period_index",
                side_effect=lambda ts, *_a, **_k: 68 if ts == replay_now else 99,
            ),
        ):
            bsm._schedule_period_retry(68, False, 60)
            bsm._scheduler.add_job.call_args[0][0]()

        bsm._inverter_controller.apply_period.assert_called_once()

    def test_second_retry_keeps_its_time_when_the_first_retry_blocks(
        self,
    ) -> None:
        """A first retry blocked on service timeouts must not push the second
        past +8 min from the original write (#939)."""
        bsm = _make_bsm_with_mocks()
        bsm._inverter_controller.apply_period.return_value = (False, "timeout")
        bsm._controller.get_discharge_inhibit_active.return_value = False
        start = datetime(2026, 1, 1, 17, 0, tzinfo=TIMEZONE)

        with patch(
            "core.bess.battery_system_manager.time_utils.now", return_value=start
        ):
            bsm._schedule_period_retry(68, False, 60)
        with patch(
            "core.bess.battery_system_manager.time_utils.now",
            return_value=start + timedelta(minutes=5),
        ):
            bsm._scheduler.add_job.call_args[0][0]()
        second = bsm._scheduler.add_job.call_args[0][1].run_date

        assert second - start == timedelta(minutes=8)

    def test_second_retry_fires_eight_minutes_after_the_original_write(
        self,
    ) -> None:
        """The delays are from the original write (+3, +8). Measuring the
        second from the first retry put it at +11 — past the end of most
        periods, where it is now dropped (#939)."""
        bsm = _make_bsm_with_mocks()
        bsm._inverter_controller.apply_period.return_value = (False, "timeout")
        bsm._controller.get_discharge_inhibit_active.return_value = False
        start = datetime(2026, 1, 1, 17, 0, tzinfo=TIMEZONE)

        with patch(
            "core.bess.battery_system_manager.time_utils.now", return_value=start
        ):
            bsm._schedule_period_retry(68, False, 60)
        first = bsm._scheduler.add_job.call_args[0][1].run_date
        with patch(
            "core.bess.battery_system_manager.time_utils.now", return_value=first
        ):
            bsm._scheduler.add_job.call_args[0][0]()
        second = bsm._scheduler.add_job.call_args[0][1].run_date

        assert first - start == timedelta(minutes=3)
        assert second - start == timedelta(minutes=8)

    def test_retry_for_a_period_that_has_ended_is_dropped(
        self, wall_clock_period: dict[str, int]
    ) -> None:
        """Once the next period has begun, its own write has set the
        hardware. Replaying the old period's controls would overwrite it —
        e.g. restart an export the next period just stopped (#939)."""
        bsm = _make_bsm_with_mocks()
        bsm._inverter_controller.apply_period.return_value = (True, "")
        bsm._controller.get_discharge_inhibit_active.return_value = False

        bsm._schedule_period_retry(68, False, 60, strategic_intent="BATTERY_EXPORT")
        wall_clock_period["period"] = 69
        bsm._scheduler.add_job.call_args[0][0]()

        bsm._inverter_controller.apply_period.assert_not_called()
        assert bsm._scheduler.add_job.call_count == 1

    def test_retry_callback_failure_schedules_second_retry(self):
        bsm = _make_bsm_with_mocks()
        bsm._inverter_controller.apply_period.return_value = (
            False,
            "timeout",
        )

        bsm._schedule_period_retry(68, True, 50, attempt=1)
        # First retry callback
        callback_1 = bsm._scheduler.add_job.call_args_list[0][0][0]
        callback_1()

        # Should have scheduled a second job (attempt=2)
        assert bsm._scheduler.add_job.call_count == 2
        # #875: a retry is still pending, so nothing is reported yet
        bsm._runtime_failure_tracker.record_failure.assert_not_called()

    def test_final_retry_failure_records_permanent_banner(self):
        bsm = _make_bsm_with_mocks()
        bsm._inverter_controller.apply_period.return_value = (
            False,
            "timeout",
        )

        bsm._schedule_period_retry(68, True, 50, attempt=2)
        callback = bsm._scheduler.add_job.call_args[0][0]
        callback()

        # No further retry scheduled
        assert bsm._scheduler.add_job.call_count == 1
        failure_call = bsm._runtime_failure_tracker.record_failure.call_args
        assert "after 3 attempts" in failure_call[1]["operation"]

    def test_does_not_set_discharge_rate_on_failure(self):
        bsm = _make_bsm_with_mocks()
        bsm._inverter_controller.apply_period.return_value = (
            False,
            "timeout",
        )
        bsm._last_applied_discharge_rate = 0

        bsm._schedule_period_retry(68, True, 50, attempt=2)
        callback = bsm._scheduler.add_job.call_args[0][0]
        callback()

        assert bsm._last_applied_discharge_rate == 0

    def test_attempt_beyond_max_is_noop(self):
        bsm = _make_bsm_with_mocks()
        bsm._schedule_period_retry(68, True, 50, attempt=3)
        bsm._scheduler.add_job.assert_not_called()


class TestApplyPeriodScheduleRetry:
    """Test _apply_period_schedule failure → retry integration."""

    def _prepare_period(self, bsm: Any, result: tuple[bool, str]) -> None:
        bsm._inverter_controller.apply_period.return_value = result
        bsm._inverter_controller.strategic_intents = ["DISCHARGE"] * 96
        bsm._inverter_controller.current_schedule = None
        bsm._inverter_controller.compute_rates_for_period.return_value = (
            False,
            80,
            False,
        )
        bsm._desired_discharge_rate = 0
        bsm.adjust_charging_power = MagicMock()
        bsm._controller.get_discharge_inhibit_active.return_value = False

    def test_retries_count_from_when_a_blocking_write_started(self) -> None:
        """A first write that blocks on timeouts must not push its retries
        later: +3/+8 are from when the write began (#939)."""
        bsm = _make_bsm_with_mocks()
        self._prepare_period(bsm, (False, "timeout"))
        start = datetime(2026, 1, 1, 17, 0, tzinfo=TIMEZONE)
        clock = {"now": start}

        def blocking_write(*_args: Any, **_kwargs: Any) -> tuple[bool, str]:
            clock["now"] = start + timedelta(minutes=2)
            return False, "timeout"

        bsm._inverter_controller.apply_period.side_effect = blocking_write
        with patch(
            "core.bess.battery_system_manager.time_utils.now",
            side_effect=lambda: clock["now"],
        ):
            bsm._apply_period_schedule(68)

        first = bsm._scheduler.add_job.call_args[0][1].run_date
        assert first - start == timedelta(minutes=3)

    def test_failure_triggers_retry_without_a_banner(self) -> None:
        """#875: a banner while retries are pending reports a problem that
        usually resolves itself minutes later."""
        bsm = _make_bsm_with_mocks()
        self._prepare_period(bsm, (False, "HA supervisor timeout"))

        bsm._apply_period_schedule(68)

        bsm._runtime_failure_tracker.record_failure.assert_not_called()

        # Retry job scheduled
        bsm._scheduler.add_job.assert_called_once()

        # Discharge rate NOT updated on failure
        assert bsm._last_applied_discharge_rate == 0

    def test_success_sets_discharge_rate(self):
        bsm = _make_bsm_with_mocks()
        bsm._inverter_controller.apply_period.return_value = (True, "")
        bsm._inverter_controller.strategic_intents = ["DISCHARGE"] * 96
        bsm._inverter_controller.current_schedule = None
        bsm._inverter_controller.compute_rates_for_period.return_value = (
            False,
            80,
            False,
        )
        bsm._desired_discharge_rate = 0
        bsm.adjust_charging_power = MagicMock()
        bsm._controller.get_discharge_inhibit_active.return_value = False

        bsm._apply_period_schedule(68)

        assert bsm._last_applied_discharge_rate == 80
        bsm._scheduler.add_job.assert_not_called()

    def test_failure_with_no_scheduler_is_reported(self) -> None:
        """Startup can apply a period before the scheduler exists. With no
        retry coming, this attempt was the last one and must be visible."""
        bsm = _make_bsm_with_mocks()
        bsm._runtime_failure_tracker = RuntimeFailureTracker()
        bsm._scheduler = None
        self._prepare_period(bsm, (False, "HA supervisor timeout"))

        bsm._apply_period_schedule(68)

        failures = bsm._runtime_failure_tracker.get_active_failures()
        assert len(failures) == 1
        assert failures[0].error_message == "HA supervisor timeout"

    def _exhaust_retries(self, bsm: Any) -> None:
        bsm._inverter_controller.apply_period.return_value = (False, "timeout")
        bsm._schedule_period_retry(68, True, 50, attempt=2)
        bsm._scheduler.add_job.call_args[0][0]()

    def test_exhausted_failure_clears_on_next_successful_period(self) -> None:
        bsm = _make_bsm_with_mocks()
        bsm._runtime_failure_tracker = RuntimeFailureTracker()
        self._exhaust_retries(bsm)
        assert len(bsm._runtime_failure_tracker.get_active_failures()) == 1

        self._prepare_period(bsm, (True, ""))
        bsm._apply_period_schedule(69)

        assert bsm._runtime_failure_tracker.get_active_failures() == []

    def test_exhausted_failure_survives_a_new_failure_that_is_still_retrying(
        self,
    ) -> None:
        """#875: a later period starting to fail used to wipe the record of a
        period that had really failed."""
        bsm = _make_bsm_with_mocks()
        bsm._runtime_failure_tracker = RuntimeFailureTracker()
        self._exhaust_retries(bsm)

        self._prepare_period(bsm, (False, "timeout"))
        _WALL_CLOCK_PERIOD["period"] = 69
        bsm._apply_period_schedule(69)
        bsm._scheduler.add_job.call_args[0][0]()

        failures = bsm._runtime_failure_tracker.get_active_failures()
        assert len(failures) == 1
        assert "after 3 attempts" in failures[0].operation
