"""Cheapest start time for a load the user is about to run (issue #978).

Answers a question and changes nothing: the load's own automation starts it,
and declares it under Planned Consumption Changes (`consumption_overlay.py`).
"""

from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np

from .consumption_overlay import (
    PERIOD_DURATION,
    OverlayBlock,
    apply_overlay,
    period_starts_from,
)
from .dp_battery_algorithm import (
    _interpolate_value,
    _run_dynamic_programming,
    period_export_caps_kwh,
    period_import_caps_kwh,
    reward_sell_prices,
)

# Coarser than the optimizer's own steps: this ranks starts and never picks a
# battery action, and a small Home Assistant box has to answer in seconds.
BEST_START_SOE_STEP_KWH = 0.1
BEST_START_POWER_STEP_KW = 0.5

# An automation waiting for a time that has passed by the time it gets the
# answer would never fire.
MIN_LEAD = timedelta(minutes=2)

# Every hour is tried first, then the quarters around the cheapest of them.
COARSE_STRIDE = 4


def find_best_start(
    optimizer_inputs: dict[str, Any],
    horizon_start: datetime,
    now: datetime,
    energy_kwh: float,
    duration: timedelta,
    latest_end: datetime | None = None,
) -> dict[str, Any] | None:
    """Find the start that adds least to the optimal plan's total cost.

    Args:
        optimizer_inputs: Keyword arguments of the last
            ``optimize_battery_schedule`` run.
        horizon_start: Start of the first period in those inputs.
        now: Current time; no start earlier than ``MIN_LEAD`` after it.
        energy_kwh: Energy the load uses, spread evenly over ``duration``.
        duration: How long the load runs.
        latest_end: When the load must be done, or None for the whole horizon.

    Returns:
        The start, end and added cost, the added cost of the earliest possible
        start, and when the known prices end. None when the load cannot finish
        before both ``latest_end`` and the end of the known prices.

    """
    horizon = len(optimizer_inputs["buy_price"])
    # UTC throughout: datetimes sharing a local zone compare by wall clock, which
    # repeats an hour when the clocks go back.
    period_starts = period_starts_from(horizon_start.astimezone(UTC), horizon)
    horizon_end = period_starts[-1] + PERIOD_DURATION
    deadline = horizon_end if latest_end is None else min(latest_end, horizon_end)
    earliest = now.astimezone(UTC) + MIN_LEAD
    candidates = [
        index
        for index, start in enumerate(period_starts)
        if start >= earliest and start + duration <= deadline
    ]
    if not candidates:
        return None

    dp_inputs = _value_function_inputs(optimizer_inputs)
    base_values = _run_dynamic_programming(**dp_inputs)
    base_cost = _plan_cost(base_values, optimizer_inputs)

    def added_cost(index: int) -> float:
        start = period_starts[index]
        consumption = apply_overlay(
            dp_inputs["home_consumption"],
            period_starts,
            [OverlayBlock(start, start + duration, energy_kwh, mode="add")],
        ).values
        # Nothing after the load changes, so those values are reused.
        stop = index + -(-duration // PERIOD_DURATION)
        values = _run_dynamic_programming(
            **_first_periods({**dp_inputs, "home_consumption": consumption}, stop),
            terminal_row=base_values[stop],
        )
        # Rounded to what the answer shows, so starts that cost the same to the
        # user resolve to the earliest one.
        return round(_plan_cost(values, optimizer_inputs) - base_cost, 2)

    costs = {index: added_cost(index) for index in candidates[::COARSE_STRIDE]}
    cheapest = min(costs, key=lambda index: (costs[index], index))
    for index in candidates:
        if abs(index - cheapest) < COARSE_STRIDE and index not in costs:
            costs[index] = added_cost(index)
    best = min(costs, key=lambda index: (costs[index], index))

    def local(moment: datetime) -> str:
        return moment.astimezone(horizon_start.tzinfo).isoformat()

    return {
        "start": local(period_starts[best]),
        "end": local(period_starts[best] + duration),
        "added_cost": costs[best],
        "added_cost_if_started_now": costs[candidates[0]],
        "currency": optimizer_inputs["currency"],
        "prices_known_until": local(horizon_end),
    }


def _value_function_inputs(optimizer_inputs: dict[str, Any]) -> dict[str, Any]:
    """Translate the optimizer's arguments into its backward pass's arguments."""
    horizon = len(optimizer_inputs["buy_price"])
    dt = optimizer_inputs["period_duration_hours"]
    battery_settings = optimizer_inputs["battery_settings"]
    return {
        "horizon": horizon,
        "buy_price": optimizer_inputs["buy_price"],
        "sell_price": reward_sell_prices(
            optimizer_inputs["sell_price"],
            battery_settings,
            optimizer_inputs["export_curtailment_active"],
        ),
        "home_consumption": optimizer_inputs["home_consumption"],
        "solar_production": optimizer_inputs["solar_production"],
        "battery_settings": battery_settings,
        "dt": dt,
        "terminal_curve": optimizer_inputs["terminal_curve"],
        "max_charge_power_per_period": optimizer_inputs["max_charge_power_per_period"],
        "import_cap_kwh": period_import_caps_kwh(
            optimizer_inputs["home_settings"],
            optimizer_inputs["peak_shaving_import_cap_per_period"],
            horizon,
            dt,
            session_import_cap_kwh_per_period=optimizer_inputs[
                "session_import_cap_kwh_per_period"
            ],
        ),
        "export_cap_kwh": period_export_caps_kwh(
            optimizer_inputs["home_settings"], horizon, dt
        ),
        "capabilities": optimizer_inputs["capabilities"],
        "min_grid_export_kwh": optimizer_inputs["min_grid_export_kwh_per_period"],
        "discharge_blocked": optimizer_inputs["discharge_blocked_per_period"],
        "soe_step_kwh": BEST_START_SOE_STEP_KWH,
        "power_step_kw": BEST_START_POWER_STEP_KW,
    }


def _first_periods(dp_inputs: dict[str, Any], stop: int) -> dict[str, Any]:
    """The same backward-pass arguments, cut to the first ``stop`` periods."""
    cut = {
        key: value[:stop] if isinstance(value, list) else value
        for key, value in dp_inputs.items()
    }
    return {**cut, "horizon": stop}


def _plan_cost(values: np.ndarray, optimizer_inputs: dict[str, Any]) -> float:
    """Cost of the optimal plan from the battery's current charge, net of the
    value of the energy left at the end."""
    return -_interpolate_value(
        values[0],
        optimizer_inputs["initial_soe"],
        optimizer_inputs["battery_settings"],
        BEST_START_SOE_STEP_KWH,
    )
