"""A schedule update inside a quarter must not disturb the recorded energy."""

from unittest.mock import MagicMock, patch

import pytest

from core.bess.battery_system_manager import BatterySystemManager
from core.bess.price_manager import MockSource
from core.bess.sensor_collector import SensorCollector
from core.bess.tests.conftest import MockHomeAssistantController
from core.bess.tests.helpers import at_period
from core.bess.tests.unit.test_sensor_collector_gapfill import _make_ha_controller

PERIOD = 40


def test_update_inside_a_quarter_leaves_recorded_energy_right() -> None:
    """A quarter's energy is the counter change between its two boundaries. An
    update in between, such as the one a settings change triggers, must neither
    re-record the quarter before it nor take energy out of its own."""
    system = BatterySystemManager(
        controller=MockHomeAssistantController(),
        price_source=MockSource([1.0] * 100),
        addon_options={"inverter": {"platform": "growatt_server_min"}},
    )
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
            system.update_battery_schedule()
        assert imported(PERIOD - 1) == pytest.approx(1.0)

        ha.get_grid_import_lifetime.return_value = 301.6
        with at_period(PERIOD, minute=10):
            system.update_battery_schedule()
        ha.get_grid_import_lifetime.return_value = 301.9
        with at_period(PERIOD + 1, minute=0):
            system.update_battery_schedule()

    assert imported(PERIOD - 1) == pytest.approx(1.0)
    assert imported(PERIOD) == pytest.approx(0.9)
