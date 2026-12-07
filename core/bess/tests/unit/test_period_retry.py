"""A retry is a reconcile (#952).

A failed period write is retried at +3 and +8 minutes after the first attempt,
and each retry derives the current period's target afresh -- it never replays
the command that failed. A retry whose period has ended is dropped. See
`docs/agents/architecture.md` → Hardware Control.

These run on a real manager with a pinned clock and a scheduler that only
records the jobs it is given; a test runs a job by calling it.
"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from core.bess import time_utils
from core.bess.battery_system_manager import BatterySystemManager
from core.bess.period_target import ApplyTrigger, PeriodTarget
from core.bess.price_manager import MockSource
from core.bess.tests.conftest import MockHomeAssistantController
from core.bess.tests.helpers import make_target, store_plan_period

PERIOD = 40  # 10:00


class FlakyController(MockHomeAssistantController):
    """A link that rejects writes while `reject` is set, with a settable
    discharge inhibit."""

    def __init__(self) -> None:
        super().__init__()
        self.reject = False
        self.inhibit = False

    def set_discharging_power_rate(self, rate: int) -> None:
        if self.reject:
            raise RuntimeError("500 Server Error")
        super().set_discharging_power_rate(rate)

    def get_discharge_inhibit_active(self) -> bool:
        return self.inhibit


@dataclass
class Clock:
    t: datetime

    def at(self, period: int, minute: int = 1) -> None:
        self.t = time_utils.period_index_to_timestamp(period) + timedelta(
            minutes=minute
        )


@pytest.fixture
def clock() -> Iterator[Clock]:
    """Pins the whole clock -- `time_utils.datetime`, not just `now()` -- so
    the period-index helpers see the day change at midnight too."""
    c = Clock(time_utils.period_index_to_timestamp(PERIOD) + timedelta(minutes=1))

    class _ClockDatetime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:  # type: ignore[override]
            return c.t.astimezone(tz) if tz else c.t.replace(tzinfo=None)

    with patch.object(time_utils, "datetime", _ClockDatetime):
        yield c


def _make_bsm(
    scheduler: bool = True,
) -> tuple[BatterySystemManager, FlakyController, MagicMock]:
    controller = FlakyController()
    bsm = BatterySystemManager(
        controller=controller,
        price_source=MockSource([1.0] * 96),
        addon_options={"inverter": {"platform": "growatt_server_min"}},
    )
    if scheduler:
        bsm.set_scheduler(MagicMock())
    assert bsm._inverter_controller is not None
    spy = MagicMock(wraps=bsm._inverter_controller.apply_period)
    bsm._inverter_controller.apply_period = spy  # type: ignore[method-assign]
    return bsm, controller, spy


def _jobs(bsm: BatterySystemManager) -> list[tuple[Callable[[], Any], datetime, str]]:
    scheduler: Any = bsm._scheduler
    return [
        (c.args[0], c.args[1].run_date, c.kwargs["id"])
        for c in scheduler.add_job.call_args_list
    ]


def _run_job(bsm: BatterySystemManager, n: int) -> None:
    _jobs(bsm)[n][0]()


def _period_apply_failures(bsm: BatterySystemManager) -> list[str]:
    return [
        f.operation
        for f in bsm._runtime_failure_tracker.get_active_failures()
        if f.category == "period_apply"
    ]


def _last_target(spy: MagicMock) -> PeriodTarget:
    target: PeriodTarget = spy.call_args[0][1]
    return target


def _fail_quarterly(
    bsm: BatterySystemManager, controller: FlakyController, period: int = PERIOD
) -> None:
    controller.reject = True
    bsm._apply_period_schedule(period)


class TestRetryTiming:
    def test_retries_timed_from_first_attempt(self, clock: Clock) -> None:
        """+3 and +8 minutes after the first attempt -- not +3 and then +8
        after the first retry, which put the second at +11 (#952)."""
        bsm, controller, _ = _make_bsm()
        store_plan_period(bsm, PERIOD, "LOAD_SUPPORT", -1.0)

        _fail_quarterly(bsm, controller)

        start = time_utils.period_index_to_timestamp(PERIOD)
        assert [(run, job_id) for _, run, job_id in _jobs(bsm)] == [
            (start + timedelta(minutes=4), f"period_retry_{start:%Y%m%d%H%M}_1"),
            (start + timedelta(minutes=9), f"period_retry_{start:%Y%m%d%H%M}_2"),
        ]

    def test_failure_schedules_retries_without_a_banner(self, clock: Clock) -> None:
        """#875: a banner while retries are pending reports a problem that
        usually resolves itself minutes later."""
        bsm, controller, _ = _make_bsm()
        store_plan_period(bsm, PERIOD, "LOAD_SUPPORT", -1.0)

        _fail_quarterly(bsm, controller)

        assert len(_jobs(bsm)) == 2
        assert _period_apply_failures(bsm) == []

    def test_success_schedules_no_retry(self, clock: Clock) -> None:
        bsm, _, _ = _make_bsm()
        store_plan_period(bsm, PERIOD, "LOAD_SUPPORT", -1.0)

        bsm._apply_period_schedule(PERIOD)

        assert _jobs(bsm) == []

    def test_failure_with_no_scheduler_is_reported(self, clock: Clock) -> None:
        """Startup can apply a period before the scheduler exists. With no
        retry coming, this attempt was the last one and must be visible."""
        bsm, controller, _ = _make_bsm(scheduler=False)
        store_plan_period(bsm, PERIOD, "LOAD_SUPPORT", -1.0)

        _fail_quarterly(bsm, controller)

        assert len(_period_apply_failures(bsm)) == 1


class TestRetryDerivesTheCurrentTarget:
    def test_retry_applies_replanned_target(self, clock: Clock) -> None:
        """A re-plan between the failure and the retry: the retry writes the
        new plan, not the command that failed."""
        bsm, controller, spy = _make_bsm()
        store_plan_period(bsm, PERIOD, "LOAD_SUPPORT", -1.0)
        _fail_quarterly(bsm, controller)

        store_plan_period(bsm, PERIOD, "IDLE", 0.0)
        controller.reject = False
        clock.at(PERIOD, 4)
        _run_job(bsm, 0)

        assert _last_target(spy).intent == "IDLE"

    def test_retry_rereads_inhibit_from_planned_rate(self, clock: Clock) -> None:
        """Failed while the inhibit held the rate at 0; the inhibit cleared
        before the retry, so the retry writes the plan's rate."""
        bsm, controller, spy = _make_bsm()
        store_plan_period(bsm, PERIOD, "LOAD_SUPPORT", -3.75)  # -15 kW -> 100%
        controller.inhibit = True
        _fail_quarterly(bsm, controller)
        assert _last_target(spy).discharge_rate == 0

        controller.inhibit = False
        controller.reject = False
        clock.at(PERIOD, 4)
        _run_job(bsm, 0)

        assert _last_target(spy).discharge_rate == 100
        assert controller.calls["discharge_rate"][-1] == 100


class TestRetryEndsWithItsPeriod:
    def test_retry_after_period_end_is_dropped_and_reported(self, clock: Clock) -> None:
        bsm, controller, spy = _make_bsm()
        store_plan_period(bsm, PERIOD, "LOAD_SUPPORT", -1.0)
        _fail_quarterly(bsm, controller)
        calls_before = spy.call_count

        clock.at(PERIOD + 1, 1)
        _run_job(bsm, 0)

        assert spy.call_count == calls_before
        failures = _period_apply_failures(bsm)
        assert len(failures) == 1
        assert failures[0].startswith(f"Period {PERIOD} ")
        assert bsm._pending_failure is None

    def test_dropped_retry_not_reported_if_later_write_succeeded(
        self, clock: Clock
    ) -> None:
        bsm, controller, spy = _make_bsm()
        store_plan_period(bsm, PERIOD, "LOAD_SUPPORT", -1.0)
        _fail_quarterly(bsm, controller)
        controller.reject = False
        clock.at(PERIOD, 2)
        bsm._apply_period_schedule(PERIOD)
        calls_before = spy.call_count

        clock.at(PERIOD + 1, 1)
        _run_job(bsm, 0)

        assert spy.call_count == calls_before
        assert _period_apply_failures(bsm) == []

    def test_retry_across_midnight_dropped(self, clock: Clock) -> None:
        """23:52's failure in today's last quarter; the retry fires at 00:00
        into tomorrow's first. It is dropped, and 23:45 is reported."""
        bsm, controller, spy = _make_bsm()
        clock.at(95, 7)
        store_plan_period(bsm, 95, "LOAD_SUPPORT", -1.0)
        _fail_quarterly(bsm, controller, period=95)
        calls_before = spy.call_count

        clock.t = time_utils.period_index_to_timestamp(95) + timedelta(minutes=15)
        _run_job(bsm, 0)

        assert spy.call_count == calls_before
        failures = _period_apply_failures(bsm)
        assert len(failures) == 1
        assert failures[0].startswith("Period 95 (23:45")

    def test_midnight_failure_still_retries_and_reports_yesterday(
        self, clock: Clock
    ) -> None:
        """23:45 is still pending when the 00:00 write fails too: 23:45 is
        reported, and 00:00 gets its own retries."""
        bsm, controller, _ = _make_bsm()
        clock.at(95, 7)
        store_plan_period(bsm, 95, "LOAD_SUPPORT", -1.0)
        _fail_quarterly(bsm, controller, period=95)

        clock.t = time_utils.period_index_to_timestamp(95) + timedelta(minutes=15)
        store_plan_period(bsm, 0, "LOAD_SUPPORT", -1.0)
        _fail_quarterly(bsm, controller, period=0)

        failures = _period_apply_failures(bsm)
        assert len(failures) == 1
        assert failures[0].startswith("Period 95 (23:45")
        assert len(_jobs(bsm)) == 4
        assert bsm._pending_failure is not None
        assert bsm._pending_failure.period_start == clock.t

    def test_later_period_success_ends_an_orphaned_failure(self, clock: Clock) -> None:
        """Both retry jobs were skipped (e.g. a suspended host). The next
        quarter's successful write ends the old failure, as a successful
        period clears the banner, instead of it surfacing hours later when
        some unrelated quarter fails."""
        bsm, controller, _ = _make_bsm()
        store_plan_period(bsm, PERIOD, "LOAD_SUPPORT", -1.0)
        store_plan_period(bsm, PERIOD + 1, "LOAD_SUPPORT", -1.0)
        _fail_quarterly(bsm, controller)
        old_ids = [job_id for _, _, job_id in _jobs(bsm)]

        controller.reject = False
        clock.at(PERIOD + 1, 0)
        bsm._apply_period_schedule(PERIOD + 1)

        assert bsm._pending_failure is None
        scheduler: Any = bsm._scheduler
        assert [c.args[0] for c in scheduler.remove_job.call_args_list] == old_ids
        assert _period_apply_failures(bsm) == []

    def test_new_period_failure_reports_the_unfinished_one(self, clock: Clock) -> None:
        """The next quarter fails before the old retries ran: the old period
        is over with no successful write, so it is reported, and its leftover
        jobs are removed so they cannot act on the new failure."""
        bsm, controller, _ = _make_bsm()
        store_plan_period(bsm, PERIOD, "LOAD_SUPPORT", -1.0)
        store_plan_period(bsm, PERIOD + 1, "LOAD_SUPPORT", -1.0)
        _fail_quarterly(bsm, controller)
        old_ids = [job_id for _, _, job_id in _jobs(bsm)]

        clock.at(PERIOD + 1, 0)
        _fail_quarterly(bsm, controller, period=PERIOD + 1)

        failures = _period_apply_failures(bsm)
        assert len(failures) == 1
        assert failures[0].startswith(f"Period {PERIOD} ")
        scheduler: Any = bsm._scheduler
        removed = [c.args[0] for c in scheduler.remove_job.call_args_list]
        assert removed == old_ids
        assert bsm._pending_failure is not None
        assert (
            bsm._pending_failure.period_start
            == time_utils.period_index_to_timestamp(PERIOD + 1)
        )


class TestRetryOutcome:
    def test_same_period_success_cancels_retries(self, clock: Clock) -> None:
        bsm, controller, _ = _make_bsm()
        store_plan_period(bsm, PERIOD, "LOAD_SUPPORT", -1.0)
        _fail_quarterly(bsm, controller)
        ids = [job_id for _, _, job_id in _jobs(bsm)]

        store_plan_period(bsm, PERIOD, "IDLE", 0.0)  # the target changes
        controller.reject = False
        clock.at(PERIOD, 2)
        assert bsm.reconcile_current_period(ApplyTrigger.MINUTE_TICK)

        scheduler: Any = bsm._scheduler
        assert [c.args[0] for c in scheduler.remove_job.call_args_list] == ids
        assert bsm._pending_failure is None

    def test_last_retry_failure_is_reported(self, clock: Clock) -> None:
        bsm, controller, _ = _make_bsm()
        store_plan_period(bsm, PERIOD, "LOAD_SUPPORT", -1.0)
        _fail_quarterly(bsm, controller)

        clock.at(PERIOD, 4)
        _run_job(bsm, 0)
        assert _period_apply_failures(bsm) == []  # one retry still to come
        clock.at(PERIOD, 9)
        _run_job(bsm, 1)

        failures = _period_apply_failures(bsm)
        assert len(failures) == 1
        assert "Failed to apply optimization after 3 attempts" in failures[0]
        assert bsm._pending_failure is None

    def _exhaust(self, bsm: BatterySystemManager, controller: FlakyController) -> None:
        store_plan_period(bsm, PERIOD, "LOAD_SUPPORT", -1.0)
        store_plan_period(bsm, PERIOD + 1, "LOAD_SUPPORT", -1.0)
        _fail_quarterly(bsm, controller)
        _run_job(bsm, 0)
        _run_job(bsm, 1)

    def test_exhausted_failure_cleared_by_next_successful_period(
        self, clock: Clock
    ) -> None:
        bsm, controller, _ = _make_bsm()
        self._exhaust(bsm, controller)
        assert len(_period_apply_failures(bsm)) == 1

        controller.reject = False
        clock.at(PERIOD + 1, 0)
        bsm._apply_period_schedule(PERIOD + 1)

        assert _period_apply_failures(bsm) == []

    def test_exhausted_failure_survives_a_newer_failure_still_retrying(
        self, clock: Clock
    ) -> None:
        """#875: a later period starting to fail used to wipe the record of a
        period that had really failed."""
        bsm, controller, _ = _make_bsm()
        self._exhaust(bsm, controller)

        clock.at(PERIOD + 1, 0)
        _fail_quarterly(bsm, controller, period=PERIOD + 1)

        failures = _period_apply_failures(bsm)
        assert len(failures) == 1
        assert "after 3 attempts" in failures[0]


def test_retry_times_are_real_minutes_on_the_fall_back_night(clock: Clock) -> None:
    """Autumn DST, second pass of 02:xx: wall-clock arithmetic on a zoned
    datetime would land +3 an hour in the past (skipped as a misfire) and leave
    the failure orphaned. The retries are 3 and 8 real minutes later."""
    second_pass = datetime(2026, 10, 25, 2, 52, tzinfo=time_utils.TIMEZONE, fold=1)
    clock.t = second_pass
    bsm, _, _ = _make_bsm()
    target = make_target(
        period_start=datetime(2026, 10, 25, 2, 45, tzinfo=time_utils.TIMEZONE, fold=1)
    )

    bsm._on_apply_failure(target, ApplyTrigger.QUARTERLY, "500")

    elapsed = [
        (run.astimezone(UTC) - second_pass.astimezone(UTC)).total_seconds()
        for _, run, _ in _jobs(bsm)
    ]
    assert elapsed == [180.0, 480.0]
