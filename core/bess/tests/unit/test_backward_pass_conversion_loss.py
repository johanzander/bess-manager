"""The backward pass must charge every action its conversion loss.

Delivering one 0.025 kWh step takes 0.025/eta = 1.05 SoE cells out of the battery.
Looking the next state up on the nearest grid point rounded that to 1, so any
discharge of up to nine steps was free of loss. Spread over enough periods the
battery looked lossless: stored energy priced at buy/eta, above every price in the
horizon, and the plan imported at the day rate to save energy for nothing.
"""

import pytest

from core.bess.dp_battery_algorithm import optimize_battery_schedule
from core.bess.models import OptimizationResult, PeriodData
from core.bess.settings import BatterySettings
from core.bess.tests.helpers import run_scenario_realized
from core.bess.tests.unit.test_scenarios import load_test_scenario

DAY_RATE = 0.364417

# Close to the floor V has one partly usable step left, and the shadow price there
# is still biased (see `_value_of_delivering_below` on the bottom cell).
CLEAR_OF_FLOOR_KWH = 0.5


def _battery_short_flat_day(efficiency_discharge: float) -> OptimizationResult:
    settings = BatterySettings(
        total_capacity=10.0,
        min_soc=10.0,
        max_soc=100.0,
        max_charge_power_kw=5.0,
        max_discharge_power_kw=5.0,
        cycle_cost_per_kwh=0.02,
        efficiency_charge=0.97,
        efficiency_discharge=efficiency_discharge,
    )
    periods = 41
    return optimize_battery_schedule(
        buy_price=[DAY_RATE] * periods,
        sell_price=[0.07] * periods,
        home_consumption=[0.3] * periods,
        solar_production=[0.0] * periods,
        battery_settings=settings,
        initial_soe=7.2,
        currency="GBP",
    )


def _clear_of_floor(result: OptimizationResult, min_soe_kwh: float) -> list[PeriodData]:
    return [
        pd
        for pd in result.period_data
        if pd.energy.battery_soe_start > min_soe_kwh + CLEAR_OF_FLOOR_KWH
    ]


@pytest.mark.parametrize("efficiency_discharge", [0.95, 0.9])
def test_stored_energy_is_never_worth_more_than_the_best_price(
    efficiency_discharge: float,
) -> None:
    """A delivered kWh replaces one bought or sold kWh, so no price above the
    dearest one in the horizon can be right."""
    periods = _clear_of_floor(_battery_short_flat_day(efficiency_discharge), 1.0)

    assert len(periods) > 10
    for pd in periods:
        assert pd.decision.shadow_price == pytest.approx(DAY_RATE, rel=1e-3)


@pytest.mark.parametrize("efficiency_discharge", [0.95, 0.9])
def test_flat_rate_covers_the_house_until_the_battery_is_empty(
    efficiency_discharge: float,
) -> None:
    """With nothing to save for, importing while the battery has charge only adds
    risk: if load comes in low, the energy is left over at the cheap refill."""
    periods = _clear_of_floor(_battery_short_flat_day(efficiency_discharge), 1.0)

    # Which period takes the last partial step is an exact tie, hence a total.
    assert len(periods) > 10
    assert sum(pd.energy.grid_imported for pd in periods) < 0.1


def test_real_flat_rate_day_covers_the_house_from_the_battery() -> None:
    """The recorded winter day this was found on."""
    result, realized_cost = run_scenario_realized(
        load_test_scenario("regression_2026_12_29_flat_day_rate")
    )
    periods = _clear_of_floor(result, 1.0)

    assert len(periods) > 10
    assert sum(pd.energy.grid_imported for pd in periods) == pytest.approx(
        0.0, abs=0.02
    )
    load_support = [
        pd for pd in periods if pd.decision.strategic_intent == "LOAD_SUPPORT"
    ]
    closed = [
        pd for pd in load_support if not pd.decision.intra_period_discharge_allowed
    ]
    assert not closed, f"{len(closed)} of {len(load_support)} gates closed"

    # The inverter commands derived from the plan achieve the plan's cost.
    assert realized_cost == pytest.approx(
        result.economic_summary.battery_solar_cost, abs=0.01
    )
