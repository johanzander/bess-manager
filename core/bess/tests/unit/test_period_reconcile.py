"""One locked reconcile of the current period, from the time-keyed plan (#952).

`docs/agents/architecture.md` → Hardware Control. These tests assert what the
inverter received, through MockHomeAssistantController, on a real manager.
"""

import threading
import time
from typing import Any
from unittest.mock import MagicMock

from core.bess.battery_system_manager import BatterySystemManager
from core.bess.period_target import ApplyTrigger
from core.bess.price_manager import MockSource
from core.bess.tests.conftest import MockHomeAssistantController
from core.bess.tests.helpers import at_period, store_plan_period


def _make_bsm() -> tuple[BatterySystemManager, MockHomeAssistantController]:
    controller = MockHomeAssistantController()
    bsm = BatterySystemManager(
        controller=controller,
        price_source=MockSource([1.0] * 96),
        addon_options={"inverter": {"platform": "growatt_server_min"}},
    )
    return bsm, controller


def _period_apply_failures(bsm: BatterySystemManager) -> int:
    return sum(
        1
        for f in bsm._runtime_failure_tracker.get_active_failures()
        if f.category == "period_apply"
    )


def test_day_boundary_reads_todays_plan() -> None:
    """At 23:55 tomorrow's plan replaces the controller's arrays; today's last
    quarter must still be written from today's plan."""
    bsm, controller = _make_bsm()
    store_plan_period(bsm, 95, "BATTERY_EXPORT", -1.0)
    assert bsm._inverter_controller is not None
    bsm._inverter_controller.strategic_intents = ["IDLE"] * 96  # tomorrow's

    bsm._apply_period_schedule(95)

    assert controller.calls["discharge_rate"][-1] > 0


def test_no_plan_writes_nothing_and_reports() -> None:
    bsm, controller = _make_bsm()

    bsm._apply_period_schedule(20)

    assert controller.calls["discharge_rate"] == []
    assert controller.calls["grid_charge"] == []
    assert _period_apply_failures(bsm) == 1


def test_empty_store_restart_does_not_spam() -> None:
    """Startup applies the period with no plan stored: one banner, and the
    ticks that follow add none."""
    bsm, controller = _make_bsm()

    with at_period(20):
        bsm._apply_period_schedule(20)
        for _ in range(3):
            bsm.reconcile_current_period(ApplyTrigger.MINUTE_TICK)

    assert controller.calls["discharge_rate"] == []
    assert _period_apply_failures(bsm) == 1


def test_tick_before_the_first_write_reports_nothing() -> None:
    """A slow startup optimization: the tick runs before any plan or write
    exists. Writing a period first is the quarterly cycle's job, so the tick
    raises no banner."""
    bsm, _ = _make_bsm()

    with at_period(20):
        bsm.reconcile_current_period(ApplyTrigger.MINUTE_TICK)

    assert _period_apply_failures(bsm) == 0


# ── The minute tick (replaces apply_discharge_inhibit) ───────────────────────

PERIOD = 40  # 10:00


def _spy_apply(bsm: BatterySystemManager, stub: Any = None) -> MagicMock:
    assert bsm._inverter_controller is not None
    spy = MagicMock(wraps=bsm._inverter_controller.apply_period)
    if stub is not None:
        spy = MagicMock(side_effect=stub)
    bsm._inverter_controller.apply_period = spy  # type: ignore[method-assign]
    return spy


def test_steady_state_tick_writes_nothing() -> None:
    """§3 anti-goal: an unchanged target is not re-sent every minute (#741)."""
    bsm, _ = _make_bsm()
    store_plan_period(bsm, PERIOD, "LOAD_SUPPORT", -1.0)
    spy = _spy_apply(bsm)
    with at_period(PERIOD):
        bsm._apply_period_schedule(PERIOD)
        for _ in range(5):
            bsm.reconcile_current_period(ApplyTrigger.MINUTE_TICK)

    assert spy.call_count == 1


def test_tick_writes_once_per_inhibit_change() -> None:
    bsm, controller = _make_bsm()
    store_plan_period(bsm, PERIOD, "LOAD_SUPPORT", -3.75)
    inhibit = [False]
    controller.get_discharge_inhibit_active = lambda: inhibit[0]  # type: ignore[method-assign]
    spy = _spy_apply(bsm)
    with at_period(PERIOD):
        bsm._apply_period_schedule(PERIOD)
        for state in (True, True, False, False, True, True):
            inhibit[0] = state
            bsm.reconcile_current_period(ApplyTrigger.MINUTE_TICK)

    assert spy.call_count == 1 + 3


def test_tick_does_not_retry_unchanged_failed_target() -> None:
    """Only the timed jobs retry; a tick that sees the same target as the
    failed attempt writes nothing."""
    bsm, _ = _make_bsm()
    bsm.set_scheduler(MagicMock())
    store_plan_period(bsm, PERIOD, "LOAD_SUPPORT", -1.0)
    spy = _spy_apply(bsm, stub=lambda controller, target: (False, "500"))
    with at_period(PERIOD):
        bsm._apply_period_schedule(PERIOD)
        for _ in range(4):
            bsm.reconcile_current_period(ApplyTrigger.MINUTE_TICK)

    assert spy.call_count == 1


def test_tick_skips_when_lock_held() -> None:
    """A tick never queues behind a slow write: the writer holding the lock
    is applying the current state anyway."""
    bsm, _ = _make_bsm()
    store_plan_period(bsm, PERIOD, "LOAD_SUPPORT", -1.0)
    spy = _spy_apply(bsm)
    with at_period(PERIOD):
        bsm._control_lock.acquire()
        try:
            assert bsm.reconcile_current_period(ApplyTrigger.MINUTE_TICK) is True
        finally:
            bsm._control_lock.release()

    assert spy.call_count == 0


def test_concurrent_triggers_serialise() -> None:
    """APScheduler runs jobs on a 20-thread pool: a quarterly apply and a
    retry can start together. Their writes must not interleave."""
    bsm, _ = _make_bsm()
    bsm.set_scheduler(MagicMock())
    store_plan_period(bsm, PERIOD, "LOAD_SUPPORT", -1.0)
    active = [0]
    overlap = [0]

    def slow_failing_write(controller: Any, target: Any) -> tuple[bool, str]:
        active[0] += 1
        overlap[0] = max(overlap[0], active[0])
        time.sleep(0.05)
        active[0] -= 1
        return False, "link down"  # keeps the retry pending, so both write

    spy = _spy_apply(bsm, stub=slow_failing_write)
    with at_period(PERIOD):
        bsm._apply_period_schedule(PERIOD)  # the failure the retry is for
        threads = [
            threading.Thread(target=bsm._apply_period_schedule, args=(PERIOD,)),
            threading.Thread(
                target=bsm.reconcile_current_period, args=(ApplyTrigger.RETRY,)
            ),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    assert spy.call_count == 3
    assert overlap[0] == 1


def test_charging_power_reads_todays_plan_at_boundary() -> None:
    """23:50: the arrays already hold tomorrow's IDLE plan; the charge rate
    still comes from today's GRID_CHARGING row."""
    bsm, controller = _make_bsm()
    store_plan_period(bsm, 95, "GRID_CHARGING", 1.0)  # 4 kW
    inverter = bsm._inverter_controller
    assert inverter is not None
    inverter.strategic_intents = ["IDLE"] * 96  # tomorrow's
    expected = inverter.compute_charge_rate(
        "GRID_CHARGING", inverter.INTENT_TO_CONTROL["GRID_CHARGING"], 4.0
    )
    idle = inverter.compute_charge_rate("IDLE", inverter.INTENT_TO_CONTROL["IDLE"], 0.0)
    assert expected != idle  # the test discriminates

    with at_period(95, 5):
        bsm.adjust_charging_power()

    assert controller.calls["charge_rate"][-1] == expected


def test_tick_on_unconfigured_install_is_a_noop() -> None:
    """Fresh install, no inverter platform yet: the minute job still runs and
    must neither write nor raise."""
    controller = MockHomeAssistantController()
    bsm = BatterySystemManager(
        controller=controller,
        price_source=MockSource([1.0] * 96),
        addon_options={},
    )
    assert not bsm.is_configured

    assert bsm.reconcile_current_period(ApplyTrigger.MINUTE_TICK) is True

    assert controller.calls["discharge_rate"] == []


def test_tick_leaves_a_new_quarter_to_the_quarterly_cycle() -> None:
    """At :00 the tick would otherwise write the new quarter from the plan in
    force before the re-plan, alongside the quarterly cycle's own write -- a
    second write every quarter, racing the TOU/VPP writes."""
    bsm, _ = _make_bsm()
    store_plan_period(bsm, PERIOD, "LOAD_SUPPORT", -1.0)
    store_plan_period(bsm, PERIOD + 1, "LOAD_SUPPORT", -2.0)
    spy = _spy_apply(bsm)
    with at_period(PERIOD):
        bsm._apply_period_schedule(PERIOD)
    with at_period(PERIOD + 1, minute=0):
        bsm.reconcile_current_period(ApplyTrigger.MINUTE_TICK)

    assert spy.call_count == 1
