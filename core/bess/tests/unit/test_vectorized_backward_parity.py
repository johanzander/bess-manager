"""Standing pins between the vectorized backward induction and the selector.

P1 (`docs/agents/optimizer-architecture.md`) lets the grid DP's backward
pass keep its own numpy evaluator for speed -- routing it through
`select_action` measured 256x slower (0.11 s -> ~29 s per solve on
`regression_2026_08_08_143843`) and would additionally change behavior,
since that pass deliberately estimates V over a coarser power lattice than
the replay chooses actions on. The price of that exemption is this file: a
vectorized evaluator that drifts from the selector's is #236 reproduced,
and drift is silent -- V is never compared against anything downstream.

Two things are pinned here, matching the two ways the passes can diverge:

1. The evaluators must agree bit-for-bit on the physics
   (`_state_transition_grid`/`_compute_reward_grid` vs the scalar
   `_state_transition`/`_compute_reward` the selector evaluates candidates
   with).
2. The backward pass must value every *candidate type* the selector can
   choose. The lattice itself legitimately differs; a candidate the
   selector can pick but V has never heard of does not -- that is exactly
   how a plan ends up ranked by a value function that does not know the
   plan exists.
"""

import numpy as np
import pytest

from core.bess.action_selector import PeriodInputs, _residual_cover_p, select_action
from core.bess.dp_battery_algorithm import (
    _compute_reward,
    _compute_reward_grid,
    _effective_ac_cap_kwh,
    _interpolate_value,
    _interpolate_value_grid,
    _run_dynamic_programming,
    _state_transition,
    _state_transition_grid,
)
from core.bess.dp_constants import POWER_STEP_KW, SOE_STEP_KWH
from core.bess.execution_model import DEFAULT_CAPABILITIES
from core.bess.pwl_window_dp import (
    _backward_discharge_levels,
    _pwl_candidate_values_at,
)
from core.bess.settings import BatterySettings
from core.bess.tests.helpers import make_battery_settings

DT = 0.25


@pytest.mark.parametrize("solar", [0.0, 0.4, 2.5])
@pytest.mark.parametrize("home", [0.05, 0.5])
@pytest.mark.parametrize("import_cap_kwh", [None, 0.6])
def test_vectorized_evaluator_matches_the_selectors_scalar_physics(
    solar, home, import_cap_kwh
):
    """Both passes must compute the same next_soe, reward, grid import and
    grid export for the same action -- exactly, not approximately. Import and
    export are what the import-cap and minimum-export masks read.

    The scalar functions are what `select_action` prices candidates with;
    the `_grid` twins are what the backward pass estimates V with. Any gap
    means the DP optimizes one plan and the replay executes another.
    """
    settings = make_battery_settings(inverter_max_ac_power_kw=5.0)
    charge_step_kw = DEFAULT_CAPABILITIES.charge_rate_step_kw(settings)
    soes = np.arange(settings.min_soe_kwh, settings.max_soe_kwh, 1.3)
    powers = np.array([-10.0, -3.0, -0.2, 0.0, 0.1, 4.0, 10.0])

    grid_next_soe = _state_transition_grid(
        soes.reshape(-1, 1),
        powers.reshape(1, -1),
        settings,
        DT,
        solar_production=solar,
        home_consumption=home,
        ac_cap_kwh=_effective_ac_cap_kwh(settings, DT),
        import_cap_kwh=import_cap_kwh,
        charge_step_kw=charge_step_kw,
    )
    grid_reward, grid_imported, grid_exported = _compute_reward_grid(
        powers.reshape(1, -1),
        soes.reshape(-1, 1),
        grid_next_soe,
        home_consumption=home,
        battery_settings=settings,
        dt=DT,
        current_buy_price=1.5,
        current_sell_price=0.4,
        solar_production=solar,
        import_cap_kwh=import_cap_kwh,
        charge_step_kw=charge_step_kw,
    )

    for i, soe in enumerate(soes):
        for j, power in enumerate(powers):
            scalar_next_soe = _state_transition(
                float(soe),
                float(power),
                settings,
                DT,
                solar_production=solar,
                home_consumption=home,
                ac_cap_kwh=_effective_ac_cap_kwh(settings, DT),
                import_cap_kwh=import_cap_kwh,
                charge_step_kw=charge_step_kw,
            )
            assert grid_next_soe[i, j] == scalar_next_soe, (
                f"next_soe drift at soe={soe}, power={power}: "
                f"{grid_next_soe[i, j]} != {scalar_next_soe}"
            )
            scalar_reward, _basis, scalar_flows = _compute_reward(
                power=float(power),
                soe=float(soe),
                next_soe=scalar_next_soe,
                period=0,
                home_consumption=home,
                battery_settings=settings,
                dt=DT,
                solar_production=solar,
                buy_price=[1.5],
                sell_price=[0.4],
                cost_basis=0.4,
                import_cap_kwh=import_cap_kwh,
                charge_step_kw=charge_step_kw,
            )
            assert grid_reward[i, j] == scalar_reward, (
                f"reward drift at soe={soe}, power={power}: "
                f"{grid_reward[i, j]} != {scalar_reward}"
            )
            assert grid_imported[i, j] == scalar_flows.grid_imported
            assert grid_exported[i, j] == scalar_flows.grid_exported


def test_grid_interpolation_matches_the_replays_scalar_interpolation() -> None:
    """The backward pass and the forward replay must read V identically.

    Two implementations of one lookup: if they drift, V is built from values the
    replay never sees. Below the floor they differ by design (the backward pass
    masks those states), so only states on the grid's range are compared.
    """
    settings = make_battery_settings(efficiency_discharge=0.95)
    n_states = round((settings.max_soe_kwh - settings.min_soe_kwh) / SOE_STEP_KWH) + 1
    V_row = np.random.default_rng(0).normal(size=n_states)
    soe = np.concatenate(
        [
            np.linspace(settings.min_soe_kwh, settings.max_soe_kwh, 997),
            settings.min_soe_kwh + SOE_STEP_KWH * np.arange(n_states),
        ]
    )
    soe = soe[soe >= settings.min_soe_kwh]

    grid = _interpolate_value_grid(V_row, soe, settings)

    assert grid.tolist() == [_interpolate_value(V_row, s, settings) for s in soe]


def _single_period_value(
    settings, home, solar, buy, sell, initial_soe, soe_of_interest
):
    """V[0] from a one-period backward induction, at one grid state.

    With `terminal_value_per_kwh = 0` the terminal row is all zeros, so
    V[0][i] is exactly `max(reward)` over the candidates the pass considers
    -- no continuation term, no grid snapping of the lookup. That makes the
    comparison against a scalar `_compute_reward` exact rather than
    tolerance-bounded.
    """
    V = _run_dynamic_programming(
        horizon=1,
        buy_price=[buy],
        sell_price=[sell],
        home_consumption=[home],
        battery_settings=settings,
        dt=DT,
        solar_production=[solar],
        initial_soe=initial_soe,
    )
    index = round((soe_of_interest - settings.min_soe_kwh) / SOE_STEP_KWH)
    return V[0, index]


def test_backward_pass_values_the_residual_cover_candidate():
    """#466's off-lattice residual-cover action must be priced by V too.

    The scenario is built so that covering the residual is the *uniquely*
    best action: net load (0.02 kWh over 15 min = 0.08 kW) sits below the
    smallest lattice discharge, and the sell price is negative, so every
    coarse-lattice discharge that overshoots it pays to export the
    overshoot. If the backward pass ever stops carrying the cover column,
    V collapses to IDLE's value -- importing the residual -- and this fails.
    """
    settings = make_battery_settings(cycle_cost_per_kwh=0.0)
    home, solar, buy, sell = 0.02, 0.0, 1.5, -0.5
    soe = settings.min_soe_kwh + 4 * SOE_STEP_KWH

    cover_p = _residual_cover_p(home, solar, DT, DEFAULT_CAPABILITIES, settings)
    assert cover_p is not None, "fixture no longer exercises the cover candidate"

    next_soe = _state_transition(
        soe,
        -cover_p,
        settings,
        DT,
        solar_production=solar,
        home_consumption=home,
    )
    cover_reward, _basis, _imported = _compute_reward(
        power=-cover_p,
        soe=soe,
        next_soe=next_soe,
        period=0,
        home_consumption=home,
        battery_settings=settings,
        dt=DT,
        solar_production=solar,
        buy_price=[buy],
        sell_price=[sell],
        cost_basis=0.0,
    )
    idle_reward, _basis, _imported = _compute_reward(
        power=0.0,
        soe=soe,
        next_soe=soe,
        period=0,
        home_consumption=home,
        battery_settings=settings,
        dt=DT,
        solar_production=solar,
        buy_price=[buy],
        sell_price=[sell],
        cost_basis=0.0,
    )
    assert cover_reward > idle_reward, "fixture no longer discriminates"

    assert (
        _single_period_value(settings, home, solar, buy, sell, soe, soe) == cover_reward
    )


def test_backward_pass_values_the_solar_export_bypass_candidate():
    """#313's SOE-held-flat bypass must be priced by V too.

    At min_soe no discharge is feasible, so the only way to beat IDLE's
    forced passive charge (which pays cycle cost and forgoes the export) is
    the bypass column. Dropping it leaves V at IDLE's value and this fails.
    """
    settings = make_battery_settings(cycle_cost_per_kwh=0.40)
    home, solar, buy, sell = 0.1, 1.5, 1.5, 0.9
    soe = settings.min_soe_kwh

    bypass_reward, _basis, _imported = _compute_reward(
        power=0.0,
        soe=soe,
        next_soe=soe,
        period=0,
        home_consumption=home,
        battery_settings=settings,
        dt=DT,
        solar_production=solar,
        buy_price=[buy],
        sell_price=[sell],
        cost_basis=0.0,
    )
    idle_next_soe = _state_transition(
        soe,
        0.0,
        settings,
        DT,
        solar_production=solar,
        home_consumption=home,
    )
    idle_reward, _basis, _imported = _compute_reward(
        power=0.0,
        soe=soe,
        next_soe=idle_next_soe,
        period=0,
        home_consumption=home,
        battery_settings=settings,
        dt=DT,
        solar_production=solar,
        buy_price=[buy],
        sell_price=[sell],
        cost_basis=0.0,
    )
    assert bypass_reward > idle_reward, "fixture no longer discriminates"

    assert (
        _single_period_value(settings, home, solar, buy, sell, soe, soe)
        == bypass_reward
    )


def _backward_pass_value(
    backward_pass: str,
    settings: BatterySettings,
    home: float,
    solar: float,
    buy: float,
    sell: float,
    soe: float,
    target: float | None,
    export_cap: float | None = None,
    discharge_blocked: bool = False,
) -> float:
    """One-period V at `soe` from the named backward pass, with a zero
    continuation row so the value is exactly the best reward it admits."""
    if backward_pass == "grid":
        V = _run_dynamic_programming(
            horizon=1,
            buy_price=[buy],
            sell_price=[sell],
            home_consumption=[home],
            battery_settings=settings,
            dt=DT,
            solar_production=[solar],
            initial_soe=soe,
            min_grid_export_kwh=None if target is None else [target],
            export_cap_kwh=None if export_cap is None else [export_cap],
            discharge_blocked=[discharge_blocked],
        )
        return float(V[0, round((soe - settings.min_soe_kwh) / SOE_STEP_KWH)])
    power_row = np.concatenate(
        (
            [0.0],
            _backward_discharge_levels(settings, DEFAULT_CAPABILITIES) * -1,
            [POWER_STEP_KW],
        )
    )
    flat_zero_row = (
        np.array([settings.min_soe_kwh, settings.max_soe_kwh]),
        np.array([0.0, 0.0]),
    )
    values = _pwl_candidate_values_at(
        np.array([soe]),
        0,
        flat_zero_row,
        power_row,
        ([buy], [sell], [home], [solar]),
        settings,
        DT,
        None,
        None,
        DEFAULT_CAPABILITIES,
        min_grid_export_kwh=target,
        export_cap_kwh=export_cap,
        discharge_blocked=discharge_blocked,
    )
    return float(values[0])


def _selector_value(
    settings: BatterySettings,
    home: float,
    solar: float,
    buy: float,
    sell: float,
    soe: float,
    target: float | None,
    export_cap: float | None = None,
    discharge_blocked: bool = False,
) -> float:
    """The selector's argmax value under the same zero continuation."""
    result = select_action(
        soe=soe,
        t=0,
        cost_basis=0.0,
        eval_V=lambda _next_soe: 0.0,
        eval_value_slope=lambda _next_soe: 0.0,
        period_inputs=PeriodInputs(
            buy_price=[buy],
            sell_price=[sell],
            home_consumption=[home],
            solar_production=[solar],
            dt=DT,
            min_grid_export_kwh=None if target is None else [target],
            export_cap_kwh=None if export_cap is None else [export_cap],
            discharge_blocked=[discharge_blocked],
        ),
        battery_settings=settings,
    )
    return result.candidates[result.argmax_index].value


# Exporting is paid for (negative sell price), so without a target no pass
# exports and each case below shows the target moving V.
EXPORT_TARGET_CASES = {
    # A mid battery covers the 0.4 kW deficit exactly; the target forces a
    # 1.4 kW discharge. Masks both the main grid and the residual-cover column.
    "battery_export": {"home": 0.1, "solar": 0.0, "soe_steps": 160, "moves": True},
    # At the floor no discharge exists, so only the SOLAR_EXPORT bypass meets
    # the target. The export ceiling must be measured over that column too.
    "solar_bypass_at_floor": {
        "home": 0.0,
        "solar": 0.4,
        "soe_steps": 0,
        "moves": True,
    },
    # Nothing can export: the target shrinks to zero and V is unchanged.
    "empty_battery": {"home": 0.1, "solar": 0.0, "soe_steps": 0, "moves": False},
    # 0.175 kWh above the floor affords at most 0.6 kW against a 0.4 kW
    # deficit. The only discharges that "export" overshoot it by less than
    # the counters resolve, so the selector has no real export and keeps
    # everything. The grid pass keeps those cells as a proxy for exact cover,
    # and must not let their phantom export set the requirement.
    "only_sub_resolution_export": {
        "home": 0.1,
        "solar": 0.0,
        "soe_steps": 7,
        "moves": False,
    },
}


@pytest.mark.parametrize("backward_pass", ["grid", "pwl"])
@pytest.mark.parametrize("case", EXPORT_TARGET_CASES)
def test_backward_passes_apply_the_selectors_minimum_export_mask(
    backward_pass: str, case: str
) -> None:
    """A backward pass that ignores the export target values a policy the
    replay cannot execute (P1): V would promise the unconstrained reward while
    the selector forces the export. Both passes must land on the selector's
    constrained value, and the "constrain, don't raise" floor must hold."""
    settings = make_battery_settings(cycle_cost_per_kwh=0.0)
    spec = EXPORT_TARGET_CASES[case]
    home, solar, buy, sell = spec["home"], spec["solar"], 1.5, -0.5
    soe = settings.min_soe_kwh + spec["soe_steps"] * SOE_STEP_KWH
    target = 0.25

    constrained = _selector_value(settings, home, solar, buy, sell, soe, target)
    unconstrained = _selector_value(settings, home, solar, buy, sell, soe, None)
    if spec["moves"]:
        assert constrained < unconstrained, "fixture no longer discriminates"
    else:
        assert constrained == unconstrained, "fixture can export after all"

    backward = _backward_pass_value(
        backward_pass, settings, home, solar, buy, sell, soe, target
    )
    assert backward == pytest.approx(constrained, abs=1e-9), (
        f"{backward_pass} backward pass valued this state at {backward} while "
        f"the selector's best export-meeting candidate is worth {constrained}"
    )


# Exporting pays (positive sell price), so uncapped every pass exports as hard
# as it can and each case below shows the fuse's export cap (#910) moving V.
# 0.5 kWh per 15-minute period is a 2 kW fuse limit.
EXPORT_CAP_KWH = 0.5
EXPORT_CAP_CASES: dict[str, dict[str, float]] = {
    # A mid battery would discharge at full rate; the cap holds it to ~2 kW.
    "battery_export": {"home": 0.1, "solar": 0.0, "at_max": 0.0},
    # A 1 kWh solar surplus below max: the SOLAR_EXPORT bypass exports all of
    # it, over the cap, so the cap must mask that column too.
    "solar_bypass_over_cap": {"home": 0.0, "solar": 4.0, "at_max": 0.0},
    # The same surplus into a full battery: even the least-export action is
    # over the cap, so the floor keeps it rather than emptying the row.
    "unmeetable_at_full": {"home": 0.0, "solar": 4.0, "at_max": 1.0},
}


@pytest.mark.parametrize("backward_pass", ["grid", "pwl"])
@pytest.mark.parametrize("case", EXPORT_CAP_CASES)
def test_backward_passes_apply_the_selectors_export_cap_mask(
    backward_pass: str, case: str
) -> None:
    """A backward pass that ignores the export cap values a discharge the
    replay will never plan (P1). Both passes must land on the selector's
    capped value, and the "constrain, don't raise" floor must hold."""
    settings = make_battery_settings(cycle_cost_per_kwh=0.0)
    spec = EXPORT_CAP_CASES[case]
    home, solar, buy, sell = spec["home"], spec["solar"], 1.5, 2.0
    soe = (
        settings.max_soe_kwh
        if spec["at_max"]
        else settings.min_soe_kwh + 160 * SOE_STEP_KWH
    )

    capped = _selector_value(
        settings, home, solar, buy, sell, soe, None, EXPORT_CAP_KWH
    )
    uncapped = _selector_value(settings, home, solar, buy, sell, soe, None)
    assert capped < uncapped, "fixture no longer discriminates"

    backward = _backward_pass_value(
        backward_pass, settings, home, solar, buy, sell, soe, None, EXPORT_CAP_KWH
    )
    assert backward == pytest.approx(capped, abs=1e-9), (
        f"{backward_pass} backward pass valued this state at {backward} while "
        f"the selector's best export-capped candidate is worth {capped}"
    )


# Exporting pays (positive sell price), so unblocked every pass discharges and
# each case below shows the discharge block (#936) moving V.
DISCHARGE_BLOCK_CASES: dict[str, dict[str, float]] = {
    # A mid battery against a 0.4 kW deficit: the main grid's discharges and
    # the residual-cover column must both go.
    "deficit": {"home": 0.1, "solar": 0.0},
    # A solar surplus below max: the SOLAR_EXPORT bypass is not a discharge
    # and must survive the block, as it does in the selector.
    "solar_surplus": {"home": 0.0, "solar": 0.4},
}


@pytest.mark.parametrize("backward_pass", ["grid", "pwl"])
@pytest.mark.parametrize("case", DISCHARGE_BLOCK_CASES)
def test_backward_passes_apply_the_selectors_discharge_block(
    backward_pass: str, case: str
) -> None:
    """A backward pass that ignores the block values a discharge the replay
    will never plan (P1). Both passes must land on the selector's blocked
    value."""
    settings = make_battery_settings(cycle_cost_per_kwh=0.0)
    spec = DISCHARGE_BLOCK_CASES[case]
    home, solar, buy, sell = spec["home"], spec["solar"], 1.5, 2.0
    soe = settings.min_soe_kwh + 160 * SOE_STEP_KWH

    blocked = _selector_value(
        settings, home, solar, buy, sell, soe, None, discharge_blocked=True
    )
    unblocked = _selector_value(settings, home, solar, buy, sell, soe, None)
    assert blocked < unblocked, "fixture no longer discriminates"

    backward = _backward_pass_value(
        backward_pass,
        settings,
        home,
        solar,
        buy,
        sell,
        soe,
        None,
        discharge_blocked=True,
    )
    assert backward == pytest.approx(blocked, abs=1e-9), (
        f"{backward_pass} backward pass valued this state at {backward} while "
        f"the selector's best non-discharging candidate is worth {blocked}"
    )
