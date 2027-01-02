"""A price that changes between the regular refresh and the quarter it applies
to reaches that quarter's plan, for sources whose prices change at short notice."""

from datetime import date
from unittest.mock import MagicMock, patch

import pytest

from core.bess.battery_system_manager import BatterySystemManager
from core.bess.octopus_energy_source import OctopusEnergySource
from core.bess.price_manager import MockSource
from core.bess.tests.conftest import MockHomeAssistantController, MockSensorCollector
from core.bess.tests.helpers import at_period
from core.bess.time_utils import get_period_count

NOON = 48
DEAR = 0.364
CHEAP = 0.065


class DispatchSource(MockSource):
    """Dear all day until a cheap 12:00-13:00 slot is announced."""

    def __init__(self, changes_at_short_notice: bool) -> None:
        super().__init__([DEAR] * 100)
        self.announced = False
        self.changes_at_short_notice = changes_at_short_notice

    @property
    def prices_are_final(self) -> bool:
        return True

    @property
    def prices_change_at_short_notice(self) -> bool:
        return self.changes_at_short_notice

    def get_prices_for_date(self, target_date: date) -> list:
        prices = [DEAR] * get_period_count(target_date)
        if self.announced:
            prices[NOON : NOON + 4] = [CHEAP] * 4
        return prices


def _noon_plan(source: DispatchSource) -> tuple[float, str]:
    """11:50 refresh, slot announced at 11:56, late refresh, 12:00 run."""
    controller = MockHomeAssistantController()
    controller.settings["battery_soc"] = 30
    system = BatterySystemManager(
        controller=controller,
        price_source=source,
        addon_options={"inverter": {"platform": "growatt_server_min"}},
    )
    with at_period(NOON - 1, minute=5):
        system.refresh_prices()
    source.announced = True
    with at_period(NOON - 1, minute=14):
        system.refresh_short_notice_prices()
    with at_period(NOON, minute=0):
        assert system.update_battery_schedule()
        plan = system.schedule_store.get_latest_schedule()
    assert plan is not None
    row = plan.optimization_result.period_data[0]
    assert row.economic is not None and row.decision is not None
    return row.economic.buy_price, row.decision.strategic_intent


@pytest.mark.slow
@patch("core.bess.battery_system_manager.SensorCollector", MockSensorCollector)
def test_slot_announced_minutes_before_it_starts_is_in_its_plan() -> None:
    price, intent = _noon_plan(DispatchSource(changes_at_short_notice=True))

    assert price == pytest.approx(CHEAP)
    assert intent == "GRID_CHARGING"


@pytest.mark.slow
@patch("core.bess.battery_system_manager.SensorCollector", MockSensorCollector)
def test_other_sources_are_not_read_an_extra_time() -> None:
    price, intent = _noon_plan(DispatchSource(changes_at_short_notice=False))

    assert price == pytest.approx(DEAR)
    assert intent != "GRID_CHARGING"


def test_octopus_prices_change_at_short_notice() -> None:
    source = OctopusEnergySource(MagicMock(), "a", "b", "c", "d")

    assert source.prices_change_at_short_notice is True
    assert MockSource([1.0]).prices_change_at_short_notice is False
