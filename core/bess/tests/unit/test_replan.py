"""Replanning on demand: fresh inputs, and never two schedule updates at once."""

import threading
import time
from datetime import date
from unittest.mock import MagicMock, patch

import pytest

from core.bess import time_utils
from core.bess.battery_system_manager import BatterySystemManager
from core.bess.price_manager import MockSource
from core.bess.sensor_collector import SensorCollector
from core.bess.tests.conftest import MockHomeAssistantController, MockSensorCollector
from core.bess.tests.helpers import at_period
from core.bess.tests.unit.test_sensor_collector_gapfill import _make_ha_controller
from core.bess.time_utils import get_period_count

PERIOD = 40


class RepricedSource(MockSource):
    """A flat price that a test can change, as a market correction would."""

    def __init__(self, price: float) -> None:
        super().__init__([price] * 100)
        self.price = price

    def get_prices_for_date(self, target_date: date) -> list:
        return [self.price] * get_period_count(target_date)


def _make_system(source: MockSource) -> BatterySystemManager:
    controller = MockHomeAssistantController()
    controller.settings["battery_soc"] = 50
    return BatterySystemManager(
        controller=controller,
        price_source=source,
        addon_options={"inverter": {"platform": "growatt_server_min"}},
    )


@pytest.mark.slow
@patch("core.bess.battery_system_manager.SensorCollector", MockSensorCollector)
def test_replan_plans_on_prices_changed_since_the_last_refresh() -> None:
    source = RepricedSource(1.0)
    system = _make_system(source)
    with at_period(PERIOD):
        system.refresh_prices()
        stale_price = system._price_manager.get_cached_today_prices()[-1]["buyPrice"]
        source.price = 3.0
        assert system.replan()

    assert system._current_schedule is not None
    assert system._current_schedule.prices[-1] > stale_price


def test_replan_reports_failure_when_no_plan_can_be_built() -> None:
    system = _make_system(MockSource([1.0] * 100))

    with (
        at_period(PERIOD),
        patch.object(system._price_manager, "get_cached_today_prices", return_value=[]),
    ):
        assert system.replan() is False


def test_replan_waits_for_a_running_update_then_plans_the_period_it_is_now() -> None:
    """The quarterly job and a click run on different threads. The click must
    not interleave with the job, nor plan the quarter it was made in once the
    wait has crossed into the next one."""
    system = _make_system(MockSource([1.0] * 100))
    clock = [time_utils.period_index_to_timestamp(PERIOD)]
    running = [0]
    most_running = [0]
    planned: list[int] = []
    job_started = threading.Event()
    let_job_finish = threading.Event()

    def slow_update(current_period: int, prepare_next_day: bool) -> bool:
        running[0] += 1
        most_running[0] = max(most_running[0], running[0])
        planned.append(current_period)
        if not job_started.is_set():
            job_started.set()
            let_job_finish.wait(timeout=5)
        running[0] -= 1
        return True

    with (
        patch.object(time_utils, "now", side_effect=lambda: clock[0]),
        patch.object(system, "_update_battery_schedule", side_effect=slow_update),
    ):
        job = threading.Thread(target=system.update_battery_schedule, args=(PERIOD,))
        job.start()
        assert job_started.wait(timeout=5)
        click = threading.Thread(target=system.replan)
        click.start()
        time.sleep(0.1)  # long enough for an unserialised replan to interleave
        clock[0] = time_utils.period_index_to_timestamp(PERIOD + 1)
        let_job_finish.set()
        job.join(timeout=5)
        click.join(timeout=5)

    assert most_running[0] == 1
    assert planned == [PERIOD, PERIOD + 1]


def test_replan_inside_a_quarter_leaves_recorded_energy_right() -> None:
    """A quarter's energy is the counter change between its two boundaries. A
    replan in between must neither re-record the quarter before it nor take
    energy out of the one it falls in."""
    system = _make_system(MockSource([1.0] * 100))
    ha = _make_ha_controller()
    ha.get_battery_charged_lifetime.return_value = 100.0
    ha.get_battery_discharged_lifetime.return_value = 50.0
    ha.get_solar_production_lifetime.return_value = 200.0
    ha.get_grid_export_lifetime.return_value = 10.0
    ha.get_battery_soc.return_value = 45.0
    system.sensor_collector = SensorCollector(ha, system.battery_settings)

    def imported(period: int) -> float:
        recorded = system.historical_store.get_period(period)
        assert recorded is not None
        return recorded.energy.grid_imported

    # Only the bookkeeping before the optimization is under test, on an update
    # that is not the first since startup.
    with (
        patch.object(system, "_current_schedule", MagicMock()),
        patch.object(system, "_run_optimization", return_value=None),
    ):
        ha.get_grid_import_lifetime.return_value = 300.0
        with at_period(PERIOD - 1, minute=0):
            system.sensor_collector.warm_readings_cache()
        ha.get_grid_import_lifetime.return_value = 301.0
        with at_period(PERIOD, minute=0):
            system.refresh_prices()
            system.update_battery_schedule(PERIOD)
        assert imported(PERIOD - 1) == pytest.approx(1.0)

        ha.get_grid_import_lifetime.return_value = 301.6
        with at_period(PERIOD, minute=10):
            system.replan()
        ha.get_grid_import_lifetime.return_value = 301.9
        with at_period(PERIOD + 1, minute=0):
            system.update_battery_schedule(PERIOD + 1)

    assert imported(PERIOD - 1) == pytest.approx(1.0)
    assert imported(PERIOD) == pytest.approx(0.9)
