"""One locked reconcile of the current period, from the time-keyed plan (#952).

`docs/agents/architecture.md` → Hardware Control. These tests assert what the
inverter received, through MockHomeAssistantController, on a real manager.
"""

from core.bess.battery_system_manager import BatterySystemManager
from core.bess.period_target import ApplyTrigger
from core.bess.price_manager import MockSource
from core.bess.tests.conftest import MockHomeAssistantController
from core.bess.tests.helpers import store_plan_period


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
    bsm, controller = _make_bsm()

    for _ in range(3):
        bsm.reconcile_current_period(ApplyTrigger.MINUTE_TICK)

    assert controller.calls["discharge_rate"] == []
    assert _period_apply_failures(bsm) == 1
