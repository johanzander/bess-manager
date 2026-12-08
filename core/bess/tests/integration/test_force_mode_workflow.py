"""Force mode through a real schedule update: optimizer -> override -> inverter.

Asserts the command that lands on the (mock) inverter, because the update cycle
has no execution model of its own; the forced modes' physical outcomes are
asserted in core/bess/tests/unit/test_force_mode.py.
"""

import threading
from typing import Any

from core.bess.battery_system_manager import BatterySystemManager
from core.bess.force_mode import FORCE_MODE_REBUILD_FAILURE
from core.bess.period_target import ApplyTrigger
from core.bess.tests.conftest import MockHomeAssistantController
from core.bess.tests.helpers import at_period

CURRENT_PERIOD = 32  # 08:00


def _intents_from_now(system: BatterySystemManager) -> list[str]:
    inverter_controller = system._inverter_controller
    assert inverter_controller is not None
    return inverter_controller.strategic_intents[CURRENT_PERIOD:96]


def test_forced_export_reaches_the_inverter_and_clearing_restores_the_plan(
    quarterly_battery_system: BatterySystemManager,
    mock_controller: MockHomeAssistantController,
) -> None:
    system = quarterly_battery_system
    assert system.update_battery_schedule(current_period=CURRENT_PERIOD)
    planned = _intents_from_now(system)
    assert set(planned) != {"BATTERY_EXPORT"}

    system.set_force_mode("BATTERY_EXPORT")
    assert system.update_battery_schedule(current_period=CURRENT_PERIOD)

    assert set(_intents_from_now(system)) == {"BATTERY_EXPORT"}
    assert mock_controller.calls["discharge_rate"][-1] == 100
    assert any(
        segment["batt_mode"] == "grid_first" and segment["enabled"]
        for segment in mock_controller.calls["tou_segments"]
    )
    # The dashboard's plan stays the optimizer's own.
    latest = system.schedule_store.get_latest_schedule()
    assert latest is not None
    plan_intents = {
        p.decision.strategic_intent for p in latest.optimization_result.period_data
    }
    assert plan_intents != {"BATTERY_EXPORT"}

    system.set_force_mode(None)
    assert system.update_battery_schedule(current_period=CURRENT_PERIOD)

    assert _intents_from_now(system) == planned


def test_next_day_preparation_forces_tomorrow_from_its_first_period(
    quarterly_battery_system: BatterySystemManager,
) -> None:
    system = quarterly_battery_system
    system.set_force_mode("SOLAR_STORAGE")

    assert system.update_battery_schedule(current_period=0, prepare_next_day=True)

    assert system._inverter_controller is not None
    assert set(system._inverter_controller.strategic_intents) == {"SOLAR_STORAGE"}


def test_clear_during_a_running_cycle_is_not_overwritten_by_it(
    quarterly_battery_system: BatterySystemManager,
) -> None:
    """A user's clear must win over a scheduled cycle already running forced.

    The scheduled cycle reads the force mode before it optimizes; a clear and
    its replan landing mid-cycle must not be followed by that cycle writing
    the forced schedule back over the plan.
    """
    system = quarterly_battery_system
    assert system.update_battery_schedule(current_period=CURRENT_PERIOD)
    planned = _intents_from_now(system)
    system.set_force_mode("BATTERY_EXPORT")

    replan_done = threading.Event()

    def clear_and_replan() -> None:
        system.set_force_mode(None)
        system.update_battery_schedule(current_period=CURRENT_PERIOD)
        replan_done.set()

    real_get_price_data = system._get_price_data
    replan = threading.Thread(target=clear_and_replan)

    def get_price_data_with_a_clear_landing(*args: Any, **kwargs: Any) -> Any:
        if not replan.is_alive() and not replan_done.is_set():
            replan.start()
            # Give the replan the chance to run to completion mid-cycle.
            replan_done.wait(timeout=1.0)
        return real_get_price_data(*args, **kwargs)

    system._get_price_data = get_price_data_with_a_clear_landing  # type: ignore[method-assign]
    assert system.update_battery_schedule(current_period=CURRENT_PERIOD)
    replan.join(timeout=30)
    assert not replan.is_alive()

    assert system.force_mode is None
    assert _intents_from_now(system) == planned


def test_a_health_recheck_does_not_wait_for_a_running_build(
    quarterly_battery_system: BatterySystemManager,
) -> None:
    """With no schedule yet, a health recheck retries the initial build. An
    update already running is that build, and the recheck is called on the
    API's event loop (setup complete, "Recheck now"): waiting for the update
    would hang every request until it finishes."""
    system = quarterly_battery_system
    assert system._current_schedule is None

    def every_sensor_healthy() -> dict[str, Any]:
        # The mock HA lacks sensors the real check needs; its verdict is not
        # what this test is about.
        system._critical_sensor_failures = []
        return {}

    system._run_health_check = every_sensor_healthy  # type: ignore[method-assign]
    build_started = threading.Event()
    finish_build = threading.Event()
    real_get_price_data = system._get_price_data

    def slow_get_price_data(*args: Any, **kwargs: Any) -> Any:
        build_started.set()
        finish_build.wait(timeout=30)
        return real_get_price_data(*args, **kwargs)

    system._get_price_data = slow_get_price_data  # type: ignore[method-assign]
    build = threading.Thread(
        target=system.update_battery_schedule,
        kwargs={"current_period": CURRENT_PERIOD},
    )
    build.start()
    assert build_started.wait(timeout=5)

    recheck = threading.Thread(target=system.refresh_health_check)
    recheck.start()
    recheck.join(timeout=5)
    recheck_returned = not recheck.is_alive()
    finish_build.set()
    build.join(timeout=30)
    recheck.join(timeout=30)

    assert recheck_returned


def test_a_successful_update_clears_an_earlier_force_mode_rebuild_failure(
    quarterly_battery_system: BatterySystemManager,
) -> None:
    """A failed rebuild after a force-mode change means the inverter kept the
    old command; once any later update commands the schedule, that is no longer
    true, so the banner must go. A dropped-mode notice must stay."""
    system = quarterly_battery_system
    _record_rebuild_failure(system)
    system._runtime_failure_tracker.record_failure(
        category="force_mode",
        operation="Force mode LOAD_SUPPORT cleared",
        error=RuntimeError("not supported"),
    )

    assert system.update_battery_schedule(current_period=CURRENT_PERIOD)

    assert {f.category for f in system.get_runtime_failures()} == {"force_mode"}


def test_next_day_preparation_keeps_a_force_mode_rebuild_failure(
    quarterly_battery_system: BatterySystemManager,
) -> None:
    """The 23:55 run commands nothing for the current period, so the old
    command is still on the inverter until midnight."""
    system = quarterly_battery_system
    _record_rebuild_failure(system)

    assert system.update_battery_schedule(current_period=0, prepare_next_day=True)

    assert _rebuild_failure_shown(system)


def test_a_failed_period_write_keeps_a_force_mode_rebuild_failure(
    quarterly_battery_system: BatterySystemManager,
    mock_controller: MockHomeAssistantController,
) -> None:
    system = quarterly_battery_system
    _record_rebuild_failure(system)

    def unreachable(rate: int) -> None:
        raise ConnectionError("inverter unreachable")

    mock_controller.set_discharging_power_rate = unreachable  # type: ignore[method-assign]
    assert system.update_battery_schedule(current_period=CURRENT_PERIOD)

    assert _rebuild_failure_shown(system)


def test_a_minute_tick_write_keeps_a_force_mode_rebuild_failure(
    quarterly_battery_system: BatterySystemManager,
    mock_controller: MockHomeAssistantController,
) -> None:
    """A tick rewrites only the period; on a TOU platform the segments a
    failed rebuild left behind are still the old ones."""
    system = quarterly_battery_system
    with at_period(CURRENT_PERIOD):
        assert system.update_battery_schedule(current_period=CURRENT_PERIOD)
        _record_rebuild_failure(system)
        mock_controller.get_discharge_inhibit_active = lambda: True  # type: ignore[method-assign]

        system.reconcile_current_period(ApplyTrigger.MINUTE_TICK)

    assert mock_controller.calls["discharge_rate"][-1] == 0
    assert _rebuild_failure_shown(system)


def _record_rebuild_failure(system: BatterySystemManager) -> None:
    system._runtime_failure_tracker.record_failure(
        category=FORCE_MODE_REBUILD_FAILURE,
        operation="Rebuild schedule after force mode change",
        error=RuntimeError("the schedule update did not complete"),
    )


def _rebuild_failure_shown(system: BatterySystemManager) -> bool:
    return any(
        f.category == FORCE_MODE_REBUILD_FAILURE for f in system.get_runtime_failures()
    )
