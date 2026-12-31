"""A period's derated charge limit must bind the energy the plan stores.

The limit used to reach only the feasibility masks, which test the 0.1 kW probe that
stands in for every charge. The charge itself then ran at `max_charge_power_kw`, so on
a cold night the plan expected 5 kW from a battery taking 2, sold energy it needed and
idled through half the cheap window.
"""

from dataclasses import replace
from typing import Any

import numpy as np
import pytest

from core.bess.dp_battery_algorithm import (
    _create_idle_schedule,
    _run_dynamic_programming,
    optimize_battery_schedule,
)
from core.bess.dp_constants import POWER_STEP_KW
from core.bess.dp_schedule import DPSchedule
from core.bess.execution_model import DEFAULT_CAPABILITIES
from core.bess.growatt_min_controller import GrowattMinController
from core.bess.models import OptimizationResult, PeriodData
from core.bess.period_target import planned_rates
from core.bess.pwl_window_dp import (
    _pwl_candidate_values_at,
    resolve_pwl_window,
    run_pwl_window_backward_induction,
)
from core.bess.settings import BatterySettings
from core.bess.simulation.inverter_simulator import derive_control_command, simulate
from core.bess.tests.helpers import _scenario_inputs
from core.bess.tests.unit.test_scenarios import load_test_scenario

DT = 0.25
CAP_KW = 2.0
CHEAP, DAY = 0.07, 0.36


def _settings() -> BatterySettings:
    return BatterySettings(
        total_capacity=10.0,
        min_soc=10.0,
        max_soc=100.0,
        max_charge_power_kw=5.0,
        max_discharge_power_kw=5.0,
        cycle_cost_per_kwh=0.02,
        efficiency_charge=0.97,
        efficiency_discharge=0.95,
    )


def _cold_night(
    cap_kw: float | None,
    solar: float = 0.0,
    import_cap_kwh: float | None = None,
) -> OptimizationResult:
    """24 cheap quarters, then a day the full battery is needed for."""
    periods = 24 + 48
    return optimize_battery_schedule(
        buy_price=[CHEAP] * 24 + [DAY] * 48,
        sell_price=[0.05] * periods,
        home_consumption=[0.1] * 24 + [0.3] * 48,
        solar_production=[solar] * 24 + [0.0] * 48,
        battery_settings=_settings(),
        initial_soe=1.5,
        currency="GBP",
        max_charge_power_per_period=None if cap_kw is None else [cap_kw] * periods,
        session_import_cap_kwh_per_period=(
            None if import_cap_kwh is None else [import_cap_kwh] * periods
        ),
    )


@pytest.mark.parametrize("solar", [0.0, 0.3, 1.0])
def test_no_period_stores_more_than_the_limit(solar: float) -> None:
    result = _cold_night(CAP_KW, solar)

    charging = [p for p in result.period_data if p.energy.battery_charged > 0]
    assert len(charging) > 10
    for p in charging:
        stored = p.energy.battery_soe_end - p.energy.battery_soe_start
        assert p.energy.battery_charged <= CAP_KW * DT + 1e-9
        assert stored == pytest.approx(p.energy.battery_charged * 0.97)
        assert p.energy.grid_imported + p.energy.solar_production == pytest.approx(
            p.energy.home_consumption
            + p.energy.battery_charged
            + p.energy.grid_exported
        )


def test_plan_uses_the_whole_window_when_the_battery_charges_slowly() -> None:
    """2 kW for 24 quarters is enough to fill it; at a supposed 5 kW, 7 are."""
    result = _cold_night(CAP_KW)
    charging = [
        p for p in result.period_data if p.decision.strategic_intent == "GRID_CHARGING"
    ]

    assert len(charging) >= 17
    assert result.period_data[23].energy.battery_soe_end == pytest.approx(10.0, abs=0.1)


def test_idle_baseline_absorbs_solar_no_faster_than_the_limit() -> None:
    idle = _create_idle_schedule(
        horizon=4,
        buy_price=[DAY] * 4,
        sell_price=[0.05] * 4,
        home_consumption=[0.1] * 4,
        solar_production=[1.1] * 4,
        initial_soe=2.0,
        battery_settings=_settings(),
        dt=DT,
        currency="GBP",
        max_charge_power_per_period=[CAP_KW] * 4,
    )
    for p in idle.period_data:
        assert p.energy.battery_charged == pytest.approx(CAP_KW * DT)
        assert p.energy.grid_exported == pytest.approx(1.0 - CAP_KW * DT)


@pytest.mark.parametrize("solar", [0.0, 0.3, 1.0])
def test_every_solver_treats_a_limit_as_a_slower_battery(solar: float) -> None:
    """The limited plan must be the plan of a battery whose own rate is the limit,
    in the grid pass and in the exact window solver alike."""
    settings = _settings()
    slower = replace(settings, max_charge_power_kw=CAP_KW)
    horizon = 4
    series: dict[str, Any] = {
        "buy_price": [CHEAP, CHEAP, DAY, DAY],
        "sell_price": [0.05] * horizon,
        "home_consumption": [0.1] * horizon,
        "solar_production": [solar] * horizon,
    }

    limited_v = _run_dynamic_programming(
        horizon=horizon,
        battery_settings=settings,
        dt=DT,
        max_charge_power_per_period=[CAP_KW] * horizon,
        **series,
    )
    slower_v = _run_dynamic_programming(
        horizon=horizon, battery_settings=slower, dt=DT, **series
    )
    np.testing.assert_array_equal(limited_v, slower_v)

    soes = np.linspace(1.0, 10.0, 37)
    v_next = (np.array([1.0, 10.0]), np.array([0.0, 2.0]))
    inputs = tuple(np.array(v) for v in series.values())
    powers = np.array([0.0, POWER_STEP_KW])
    np.testing.assert_array_equal(
        _pwl_candidate_values_at(soes, 0, v_next, powers, inputs, settings, DT, CAP_KW),
        _pwl_candidate_values_at(soes, 0, v_next, powers, inputs, slower, DT, None),
    )


def test_exact_window_solve_respects_the_limit() -> None:
    settings = _settings()
    limit = [CAP_KW] * 4
    window: dict[str, Any] = {
        "window_horizon": 4,
        "buy_price": [CHEAP, CHEAP, DAY, DAY],
        "sell_price": [0.05] * 4,
        "home_consumption": [0.1] * 4,
        "solar_production": [0.0] * 4,
        "battery_settings": settings,
        "dt": DT,
        "max_charge_power_per_period": limit,
        "capabilities": DEFAULT_CAPABILITIES,
    }
    # Exactly the two cheap quarters at the limit, then a hold.
    target = 3.0 + 2 * CAP_KW * DT * settings.efficiency_charge
    v = run_pwl_window_backward_induction(end_soe_target=target, **window)
    resolution = resolve_pwl_window(v, start_soe=3.0, cost_basis=0.1, **window)

    charged = [flows.battery_charged for _action, _soe, flows in resolution]
    assert charged == pytest.approx([CAP_KW * DT, CAP_KW * DT, 0.0, 0.0])
    assert resolution[-1][1] == pytest.approx(target)


def test_limit_at_or_above_nominal_changes_nothing() -> None:
    assert [p.energy for p in _cold_night(8.0).period_data] == [
        p.energy for p in _cold_night(None).period_data
    ]


def _grid_charging(result: OptimizationResult) -> list[tuple[int, PeriodData]]:
    return [
        (t, p)
        for t, p in enumerate(result.period_data)
        if p.decision.strategic_intent == "GRID_CHARGING"
    ]


def test_inverter_is_still_asked_for_full_power() -> None:
    """The limit is an estimate of what the battery accepts. Commanding it would
    turn a pessimistic curve into slower charging."""
    result = _cold_night(CAP_KW)
    inverter = GrowattMinController(_settings())
    # The last quarter only tops up, with or without the limit.
    _, first = _grid_charging(result)[0]

    rates = planned_rates(first, inverter)

    assert rates.battery_action_kw == pytest.approx(CAP_KW)
    assert rates.charge_rate == 100


def test_full_power_command_still_respects_the_import_cap() -> None:
    """Nothing physical enforces the fuse, so its cap stays in the command."""
    result = _cold_night(CAP_KW, import_cap_kwh=0.85)
    _, first = _grid_charging(result)[0]

    rates = planned_rates(first, GrowattMinController(_settings()))

    assert first.energy.battery_charged == pytest.approx(CAP_KW * DT)
    # 0.85 kWh less 0.1 kWh of load is 3 kW, 60% of 5 kW.
    assert rates.charge_rate == 60


def test_schedule_view_shows_the_rate_that_is_written() -> None:
    result = _cold_night(CAP_KW)
    period_data = result.period_data
    actions = [p.decision.battery_action or 0.0 for p in period_data]
    intents = [p.decision.strategic_intent for p in period_data]
    inverter = GrowattMinController(_settings())
    inverter.strategic_intents = intents
    inverter.current_schedule = DPSchedule(
        actions=actions,
        state_of_energy=[p.energy.battery_soe_end for p in period_data],
        prices=[CHEAP] * len(actions),
        original_dp_results={"strategic_intent": intents, "period_data": period_data},
    )
    t, first = _grid_charging(result)[0]

    from_schedule = inverter.get_detailed_period_groups()
    from_api = inverter.get_detailed_period_groups(
        intents=intents,
        actions=actions,
        charge_commands=[p.decision.commanded_action_kwh for p in period_data],
    )

    written = planned_rates(first, inverter).charge_rate
    for groups in (from_schedule, from_api):
        group = next(g for g in groups if g["start_period"] <= t <= g["end_period"])
        assert group["charge_rate"] == written == 100
    assert inverter._planned_charge_command_kwh(t, actions[t]) == pytest.approx(5 * DT)


@pytest.mark.parametrize(
    "scenario",
    ["historical_2025_01_12_evening_peak_no_solar", "synthetic_seasonal_winter"],
)
def test_slow_battery_achieves_the_planned_cost(scenario: str) -> None:
    """Executed on a battery that accepts no more than the limit, the plan must
    cost what it said. Planned at full power, it runs out of cheap periods."""
    inputs = _scenario_inputs(load_test_scenario(scenario))
    settings, dt = inputs["battery_settings"], inputs["period_duration_hours"]
    horizon = len(inputs["buy_price"])
    limit_kw = settings.max_charge_power_kw * 0.4

    result = optimize_battery_schedule(
        **inputs, max_charge_power_per_period=[limit_kw] * horizon
    )
    commands = [
        derive_control_command(
            p.decision.strategic_intent,
            (p.decision.battery_action or 0.0) / dt,
            settings,
            intra_period_discharge_allowed=p.decision.intra_period_discharge_allowed,
            planned_grid_imported_kwh=p.energy.grid_imported,
        )
        for p in result.period_data
    ]
    realized = simulate(
        commands,
        inputs["solar_production"],
        inputs["home_consumption"],
        inputs["buy_price"],
        inputs["sell_price"],
        inputs["initial_soe"],
        replace(settings, max_charge_power_kw=limit_kw),
        dt,
    )

    assert result.economic_summary is not None
    assert "GRID_CHARGING" in [p.decision.strategic_intent for p in result.period_data]
    assert realized.realized_cost == pytest.approx(
        result.economic_summary.battery_solar_cost, abs=0.01
    )
