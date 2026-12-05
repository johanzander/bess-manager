"""Per-period discharge block: periods the battery must not cover (#936).

A Planned Consumption Changes block declared ``grid_only`` is load the grid
carries -- an EV charging while a discharge inhibit holds the battery. The
optimizer still counts that load (fuse cap, forecast), but it must not plan any
battery discharge in those periods: the inhibit would refuse it at runtime, the
battery would keep energy the plan believed spent, and every re-plan would
repeat the mistake. Charging is untouched -- the inhibit does not stop it, and
the fuse cap already limits it against the declared load.
"""

import dataclasses
import json
from pathlib import Path

import pytest

from core.bess.action_selector import PeriodInputs, SelectionResult, select_action
from core.bess.dp_battery_algorithm import optimize_battery_schedule
from core.bess.tests.helpers import (
    _scenario_inputs,
    make_battery_settings,
    run_scenario_realized,
)

DT = 0.25
DATA_DIR = Path(__file__).parent / "data"


def _select(soe: float, *, blocked: bool | None) -> SelectionResult:
    """One expensive period with stored energy worth less than the import it
    would displace, so left alone the selector discharges to cover the load."""
    settings = make_battery_settings()
    return select_action(
        soe=soe,
        t=0,
        cost_basis=0.0,
        eval_V=lambda next_soe: 0.5 * next_soe,
        eval_value_slope=lambda _next_soe: 0.5,
        period_inputs=PeriodInputs(
            buy_price=[3.0],
            sell_price=[0.1],
            home_consumption=[0.5],
            solar_production=[0.0],
            dt=DT,
            discharge_blocked=None if blocked is None else [blocked],
        ),
        battery_settings=settings,
    )


def test_selector_plans_no_discharge_in_a_blocked_period() -> None:
    settings = make_battery_settings()
    soe = (settings.min_soe_kwh + settings.max_soe_kwh) / 2

    unblocked = _select(soe, blocked=None)
    assert (
        unblocked.chosen.power < 0
    ), "fixture no longer discriminates: the unblocked choice does not discharge"

    blocked = _select(soe, blocked=True)

    assert blocked.chosen.power >= 0
    assert all(c.power >= 0 for c in blocked.candidates)
    # Charging stays on the table: the inhibit does not stop it.
    assert any(c.power > 0 for c in blocked.candidates)


def test_an_unblocked_entry_leaves_the_selection_untouched() -> None:
    settings = make_battery_settings()
    soe = (settings.min_soe_kwh + settings.max_soe_kwh) / 2

    assert _select(soe, blocked=False) == _select(soe, blocked=None)


PERIODS = 8
BLOCK = (2, 3)
EVENING = (6, 7)

# The EV block is the most expensive slot of the day, so left alone the
# optimizer spends the battery there. The evening peak is the next best use.
# The battery holds exactly 4 kWh above its floor -- the block's whole load.
EV_SCENARIO = {
    "battery": {
        "max_soe_kwh": 10.0,
        "min_soe_kwh": 1.0,
        "max_charge_power_kw": 5.0,
        "max_discharge_power_kw": 8.0,
        "efficiency_charge": 1.0,
        "efficiency_discharge": 1.0,
        "cycle_cost_per_kwh": 0.0,
        "initial_soe": 5.0,
    },
    "buy_price": [1.0, 1.0, 3.0, 3.0, 1.0, 1.0, 2.0, 2.0],
    "sell_price": [0.1] * PERIODS,
    "home_consumption": [0.5, 0.5, 2.0, 2.0, 0.5, 0.5, 0.5, 0.5],
    "solar_production": [0.0] * PERIODS,
    "period_duration_hours": DT,
    "terminal_value_per_kwh": 1.0,
}


def _blocked_mask() -> list[bool]:
    return [t in BLOCK for t in range(PERIODS)]


def test_optimizer_keeps_the_battery_out_of_a_grid_only_block() -> None:
    blocked_scenario = {**EV_SCENARIO, "discharge_blocked_per_period": _blocked_mask()}

    unblocked, unblocked_realized = run_scenario_realized(EV_SCENARIO)
    blocked, blocked_realized = run_scenario_realized(blocked_scenario)

    assert any(
        unblocked.period_data[t].energy.battery_discharged > 0 for t in BLOCK
    ), "fixture no longer discriminates: the unblocked plan skips the block"

    for t in BLOCK:
        assert blocked.period_data[t].energy.battery_discharged == 0.0
        # The block's load is still there, and the grid carries it.
        assert blocked.period_data[t].energy.grid_imported == pytest.approx(2.0)

    # Left alone, the optimizer also charges ahead of the block to have energy
    # for it -- energy the inhibit would strand. Blocked, it does not.
    before_block = range(BLOCK[0])
    assert any(
        unblocked.period_data[t].energy.battery_charged > 0 for t in before_block
    ), "fixture no longer discriminates: the unblocked plan does not pre-charge"
    assert all(
        blocked.period_data[t].energy.battery_charged == 0.0 for t in before_block
    )
    # What the block could not use still serves the evening peak.
    assert all(blocked.period_data[t].energy.battery_discharged > 0 for t in EVENING)

    assert blocked_realized == pytest.approx(
        blocked.economic_summary.battery_solar_cost, abs=0.01
    ), "Plan is not faithfully executable (R != P)"
    assert unblocked_realized == pytest.approx(
        unblocked.economic_summary.battery_solar_cost, abs=0.01
    )


@pytest.mark.parametrize("pwl_splice", [True, False])
def test_a_blocked_period_never_authorizes_intra_period_discharge(
    pwl_splice: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The write path reads this verdict to lift the discharge ceiling (and
    release the VPP IDLE hold) mid-period. Open in a grid-only period, it would
    let the battery cover the EV after all -- the plan says hold, the hardware
    discharges. Covered on both accounting paths: the inline replay and the
    one rebuilt after a PWL window is spliced in."""
    if not pwl_splice:
        monkeypatch.setattr(
            "core.bess.tie_detection.detect_tie_windows",
            lambda *args, **kwargs: [],
        )
    blocked_scenario = {**EV_SCENARIO, "discharge_blocked_per_period": _blocked_mask()}

    unblocked, _ = run_scenario_realized(EV_SCENARIO)
    blocked, _ = run_scenario_realized(blocked_scenario)

    assert any(
        unblocked.period_data[t].decision.intra_period_discharge_allowed for t in BLOCK
    ), "fixture no longer discriminates: the verdict is closed without a block"
    for t in BLOCK:
        assert blocked.period_data[t].decision.intra_period_discharge_allowed is False


def test_optimizer_rejects_a_mask_of_the_wrong_length() -> None:
    inputs = _scenario_inputs(EV_SCENARIO)

    with pytest.raises(ValueError, match="discharge_blocked_per_period"):
        optimize_battery_schedule(
            **inputs, discharge_blocked_per_period=[False] * (PERIODS - 1)
        )


# One fixture that re-solves tie windows with the PWL DP, one with an inverter
# AC cap and the SOLAR_EXPORT bypass in play, one exporting solar surplus.
NO_BLOCK_FIXTURES = [
    "realworld_2026_04_22_202249",
    "synthetic_clear_sky_ac_clipping",
    "historical_2025_06_02_high_solar_export",
]


@pytest.mark.parametrize("name", NO_BLOCK_FIXTURES)
def test_an_all_false_mask_plans_exactly_what_no_mask_plans(name: str) -> None:
    with open(DATA_DIR / f"{name}.json") as f:
        inputs = _scenario_inputs(json.load(f))
    horizon = len(inputs["buy_price"])

    baseline = optimize_battery_schedule(**inputs)
    all_false = optimize_battery_schedule(
        **inputs, discharge_blocked_per_period=[False] * horizon
    )

    assert [dataclasses.asdict(p) for p in all_false.period_data] == [
        dataclasses.asdict(p) for p in baseline.period_data
    ]
    assert all_false.economic_summary is not None
    assert baseline.economic_summary is not None
    assert dataclasses.asdict(all_false.economic_summary) == dataclasses.asdict(
        baseline.economic_summary
    )
