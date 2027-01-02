"""Best start time for a load (issue #978), judged against the real optimizer."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from core.bess.best_start import MIN_LEAD, find_best_start
from core.bess.dp_battery_algorithm import optimize_battery_schedule
from core.bess.execution_model import DEFAULT_CAPABILITIES
from core.bess.settings import HomeSettings
from core.bess.tests.helpers import _scenario_inputs

TZ = ZoneInfo("Europe/Stockholm")
QUARTER = timedelta(minutes=15)
DATA = Path(__file__).parent / "data"


def _inputs(fixture: str) -> dict:
    """A recorded plan's inputs, with every argument production passes."""
    with open(DATA / f"{fixture}.json") as f:
        inputs = _scenario_inputs(json.load(f))
    return {
        "terminal_curve": None,
        "currency": "SEK",
        "max_charge_power_per_period": None,
        "capabilities": DEFAULT_CAPABILITIES,
        "export_curtailment_active": False,
        "home_settings": HomeSettings(),
        "peak_shaving_import_cap_per_period": None,
        "min_grid_export_kwh_per_period": None,
        "session_import_cap_kwh_per_period": None,
        "discharge_blocked_per_period": None,
        **inputs,
    }


def _plan_cost(inputs: dict) -> float:
    """What the optimizer's own plan costs, net of the energy left at the end."""
    result = optimize_battery_schedule(**inputs)
    cost: float = sum(p.economic.hourly_cost for p in result.period_data)
    if inputs["terminal_curve"] is not None:
        left = result.period_data[-1].energy.battery_soe_end
        cost -= inputs["terminal_curve"].value(
            left - inputs["battery_settings"].min_soe_kwh
        )
    return cost


def _with_load(inputs: dict, first: int, count: int, energy_kwh: float) -> dict:
    consumption = list(inputs["home_consumption"])
    for period in range(first, first + count):
        consumption[period] += energy_kwh / count
    return {**inputs, "home_consumption": consumption}


START = datetime(2026, 8, 6, 11, 0, tzinfo=TZ)


def _ask(inputs: dict, **overrides: object) -> dict | None:
    arguments: dict = {
        "horizon_start": START,
        "now": START - MIN_LEAD,
        "energy_kwh": 20.0,
        "duration": timedelta(hours=4),
        **overrides,
    }
    return find_best_start(inputs, **arguments)


@pytest.mark.parametrize(
    "fixture", ["regression_2026_08_06_466", "regression_2026_07_25_090230"]
)
def test_answer_matches_what_the_optimizer_says_each_start_costs(fixture: str) -> None:
    inputs = _inputs(fixture)
    answer = _ask(inputs)
    assert answer is not None

    without_load = _plan_cost(inputs)
    added = {
        first: _plan_cost(_with_load(inputs, first, 16, 20.0)) - without_load
        for first in range(0, len(inputs["buy_price"]) - 16 + 1, 4)
    }

    chosen = int((datetime.fromisoformat(answer["start"]) - START) / QUARTER)
    chosen_cost = _plan_cost(_with_load(inputs, chosen, 16, 20.0)) - without_load
    assert answer["added_cost"] == pytest.approx(chosen_cost, abs=0.05)
    assert answer["added_cost_if_started_now"] == pytest.approx(added[0], abs=0.05)
    assert chosen_cost <= min(added.values()) + 0.05
    # The comparison means something only if the starts differ by far more
    # than the tolerance.
    assert max(added.values()) > min(added.values()) + 1.0


def test_sun_beats_a_slightly_cheaper_price_window() -> None:
    """Issue #978's point: the cheapest price is not always the cheapest start."""
    inputs = _inputs("regression_2026_08_06_466")
    prices = inputs["buy_price"]
    cheapest_window = min(
        range(0, len(prices) - 16 + 1, 4), key=lambda i: sum(prices[i : i + 16])
    )
    answer = _ask(inputs)
    assert answer is not None
    without_load = _plan_cost(inputs)
    at_cheapest_price = (
        _plan_cost(_with_load(inputs, cheapest_window, 16, 20.0)) - without_load
    )
    assert answer["added_cost"] < at_cheapest_price - 1.0


def test_load_finishes_by_the_deadline() -> None:
    inputs = _inputs("regression_2026_07_25_090230")
    free = _ask(inputs)
    assert free is not None
    deadline = datetime.fromisoformat(free["end"]) - timedelta(minutes=30)

    limited = _ask(inputs, latest_end=deadline)

    assert limited is not None
    assert datetime.fromisoformat(limited["end"]) <= deadline
    assert limited["added_cost"] >= free["added_cost"]


def test_no_answer_when_the_load_does_not_fit() -> None:
    inputs = _inputs("regression_2026_08_06_466")
    assert _ask(inputs, latest_end=START + timedelta(hours=3)) is None
    assert _ask(inputs, duration=timedelta(hours=24)) is None


def test_start_is_never_already_past() -> None:
    # Flat prices, so the answer is the earliest start allowed.
    inputs = _inputs("regression_2026_12_29_flat_day_rate")
    now = START + timedelta(minutes=14)
    answer = _ask(inputs, now=now, duration=timedelta(minutes=50), energy_kwh=1.0)
    assert answer is not None
    assert datetime.fromisoformat(answer["start"]) == START + 2 * QUARTER


def test_start_is_not_past_in_the_hour_that_repeats() -> None:
    """At the second 02:30 of 25 Oct 2026, the first 02:45 is long gone."""
    inputs = _inputs("regression_2026_12_29_flat_day_rate")
    now = datetime(2026, 10, 25, 2, 30, tzinfo=TZ, fold=1)
    answer = _ask(
        inputs,
        horizon_start=datetime(2026, 10, 25, 1, 0, tzinfo=TZ),
        now=now,
        duration=timedelta(hours=1),
        energy_kwh=1.0,
    )
    assert answer is not None
    assert datetime.fromisoformat(answer["start"]) >= now.astimezone(UTC) + MIN_LEAD


def test_finds_a_cheap_hour_that_starts_on_the_half_hour() -> None:
    inputs = _inputs("regression_2026_12_29_flat_day_rate")
    prices = list(inputs["buy_price"])
    prices[22:26] = [0.05] * 4
    answer = _ask(
        {**inputs, "buy_price": prices}, duration=timedelta(hours=1), energy_kwh=5.0
    )
    assert answer is not None
    assert datetime.fromisoformat(answer["start"]) == START + 22 * QUARTER


def test_equal_cost_gives_the_earliest_start() -> None:
    inputs = _inputs("regression_2026_12_29_flat_day_rate")
    answer = _ask(inputs, duration=timedelta(hours=1), energy_kwh=1.0)
    assert answer is not None
    assert answer["added_cost"] == answer["added_cost_if_started_now"]
    assert datetime.fromisoformat(answer["start"]) == START


def test_times_follow_the_clock_change() -> None:
    """02:00-03:00 happens twice on 25 Oct 2026; a 4 h load still takes 4 h."""
    inputs = _inputs("regression_2026_08_06_466")
    night = datetime(2026, 10, 25, 0, 0, tzinfo=TZ)
    answer = _ask(
        inputs,
        horizon_start=night,
        now=night - MIN_LEAD,
        latest_end=datetime(2026, 10, 25, 3, 0, tzinfo=TZ),
    )
    assert answer is not None
    start = datetime.fromisoformat(answer["start"])
    end = datetime.fromisoformat(answer["end"])
    assert end - start == timedelta(hours=4)
    assert end == datetime(2026, 10, 25, 3, 0, tzinfo=TZ)
