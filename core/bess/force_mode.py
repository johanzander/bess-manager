"""User-set force mode: an override of the optimizer's plan, held until cleared.

The optimizer keeps planning every cycle; only what is commanded to the
inverter follows the override. The override is expressed in the vocabulary
every platform already executes -- a strategic intent plus a per-period
battery action -- so each platform runs a forced mode exactly the way it runs
that intent when the optimizer plans it, with no platform-specific code here.
"""

import math
from dataclasses import replace

from .dp_battery_algorithm import period_export_caps_kwh, period_import_caps_kwh
from .dp_schedule import DPSchedule
from .execution_model import LATTICE_EPS, PlatformCapabilities, lattice_grid_charge
from .models import PeriodData
from .settings import BatterySettings, HomeSettings

# Runtime-failure category for a replan after a force-mode change that did not
# complete: the inverter kept the old command. A later successful write of the
# current period supersedes it. Kept apart from "force_mode" so dismissing it never
# takes a dropped-mode notice with it.
FORCE_MODE_REBUILD_FAILURE = "force_mode_rebuild"

FORCE_MODES: frozenset[str] = frozenset(
    {
        "SOLAR_STORAGE",
        "LOAD_SUPPORT",
        "BATTERY_EXPORT",
        "GRID_CHARGING",
        "IDLE",
    }
)


def forced_actions_kwh(
    mode: str,
    battery_settings: BatterySettings,
    home_settings: HomeSettings,
    capabilities: PlatformCapabilities,
    home_consumption: list[float],
    solar_production: list[float],
) -> list[float]:
    """The battery action per period (kWh, + charge / - discharge) a forced mode
    commands, for a day of ``len(home_consumption)`` periods.

    Export and grid charging run at the configured maximum power, held under
    the same fuse caps the optimizer plans under (#429, #910), against the
    period's forecast load and solar: a force overrides the plan's economics,
    never the fuse. The caps are the fuse's only, not peak shaving's or a
    Power Down session's, which are economic limits a force may override.
    Like the plan's own cap, this works on forecast load; a platform with the
    real-time guard also throttles grid charging against measured load.

    A capped action is floored onto the command lattice, as the DP floors a
    capped plan: the write path rounds a charge rate up and an export rate to
    nearest, and either could otherwise land a step over the cap.

    LOAD_SUPPORT carries the full discharge ceiling: it is written as a
    load-following mode, so the ceiling only bounds how much of the house
    load the battery may cover -- it is not an export command, and cannot
    push power out through the fuse. SOLAR_STORAGE and IDLE command no
    battery power of their own.
    """
    if mode not in FORCE_MODES:
        raise ValueError(f"Unknown force mode: {mode}")
    period_count = len(home_consumption)
    if len(solar_production) != period_count:
        raise ValueError(
            f"solar_production has {len(solar_production)} periods, "
            f"home_consumption {period_count}"
        )
    # Same duration convention as every reader of DPSchedule.actions
    # (BatterySystemManager._apply_period_schedule, get_period_settings), so
    # an uncapped forced action converts back to exactly the maximum rate --
    # including on DST days, whose period count is not 96.
    dt = 24.0 / period_count
    if mode == "GRID_CHARGING":
        import_caps = period_import_caps_kwh(home_settings, None, period_count, dt)
        full_charge = battery_settings.max_charge_power_kw * dt
        if import_caps is None:
            return [full_charge] * period_count
        charge_step = battery_settings.max_charge_power_kw / 100 * dt
        return [
            float(
                lattice_grid_charge(
                    0.0,
                    _capped(
                        full_charge,
                        import_caps[t],
                        # Import = load + charge - solar: the cap leaves the
                        # charge whatever the net load does not use.
                        solar_production[t] - home_consumption[t],
                    ),
                    charge_step,
                )
            )
            for t in range(period_count)
        ]
    if mode == "BATTERY_EXPORT":
        export_caps = period_export_caps_kwh(home_settings, period_count, dt)
        full_discharge = battery_settings.max_discharge_power_kw * dt
        if export_caps is None:
            return [-full_discharge] * period_count
        discharge_step = capabilities.discharge_rate_step_kw(battery_settings) * dt
        return [
            -math.floor(
                _capped(
                    full_discharge,
                    export_caps[t],
                    # Export = discharge + solar - load: the load absorbs
                    # part of the discharge, solar adds to it.
                    home_consumption[t] - solar_production[t],
                )
                / discharge_step
                + LATTICE_EPS
            )
            * discharge_step
            for t in range(period_count)
        ]
    if mode == "LOAD_SUPPORT":
        return [-battery_settings.max_discharge_power_kw * dt] * period_count
    return [0.0] * period_count


def _capped(full_kwh: float, cap_kwh: float | None, room_kwh: float) -> float:
    """``full_kwh``, cut to what a grid cap leaves once the house's own flow
    is counted: ``room_kwh`` is how much it widens (+) or narrows (-) the cap.
    No cap this period leaves it whole."""
    if cap_kwh is None:
        return full_kwh
    return min(full_kwh, max(0.0, cap_kwh + room_kwh))


def _forced_period(planned: PeriodData, mode: str, action_kwh: float) -> PeriodData:
    """``planned`` with its decisions replaced by the forced command's.

    The forced mode is the whole command: its intent and action, no intra-period
    discharge lift or IDLE release (both are the plan's verdict on its own
    action, and would add discharge to a forced SOLAR_STORAGE or IDLE), and not
    curtailed. Nothing on the write path reads ``curtailed``: the curtail gate
    reads planned export energy, which this record keeps as the plan's, so it
    keeps its own forced branch. The valuation fields (shadow price, future
    value, cost basis) also stay the unforced plan's. A copy, because the
    stored plan the dashboard shows shares the planned record.
    """
    return replace(
        planned,
        decision=replace(
            planned.decision,
            strategic_intent=mode,
            battery_action=action_kwh,
            intra_period_discharge_allowed=False,
            curtailed=False,
        ),
    )


def apply_force_mode(
    schedule: DPSchedule,
    mode: str,
    from_period: int,
    battery_settings: BatterySettings,
    home_settings: HomeSettings,
    capabilities: PlatformCapabilities,
    home_consumption: list[float],
    solar_production: list[float],
) -> DPSchedule:
    """A copy of ``schedule`` that commands ``mode`` from ``from_period`` onward.

    ``home_consumption`` and ``solar_production`` are the day's per-period
    forecasts (kWh), which the fuse caps are held against
    (``forced_actions_kwh``).

    Periods before ``from_period`` keep the plan's intent and action. From
    ``from_period`` on, each period's decisions (``period_data[p].decision``)
    are the forced command's, so a reader of the commanded schedule needs no
    forced check of its own. The energy trajectory (``state_of_energy`` and
    each period's ``energy``) stays as the optimizer produced it: what a forced
    period's flows would be depends on the forecast and is not modelled here.
    A reader of energy figures still has to treat a forced period, marked by
    ``forced_from_period``, as not following them.
    """
    if mode not in FORCE_MODES:
        raise ValueError(f"Unknown force mode: {mode}")
    period_count = len(schedule.actions)
    if not 0 <= from_period <= period_count:
        raise ValueError(f"from_period {from_period} out of range [0, {period_count}]")

    if len(home_consumption) != period_count:
        raise ValueError(
            f"Forecast has {len(home_consumption)} periods, schedule {period_count}"
        )
    forced_actions = forced_actions_kwh(
        mode,
        battery_settings,
        home_settings,
        capabilities,
        home_consumption,
        solar_production,
    )
    forced_count = period_count - from_period

    actions = list(schedule.actions[:from_period]) + forced_actions[from_period:]
    intents = list(schedule.strategic_intents[:from_period]) + [mode] * forced_count
    period_data = [
        (
            planned
            if p < from_period or planned is None
            else _forced_period(planned, mode, forced_actions[p])
        )
        for p, planned in enumerate(schedule.period_data)
    ]

    return DPSchedule(
        actions=actions,
        state_of_energy=schedule.state_of_energy,
        prices=schedule.prices,
        cycle_cost=schedule.cycle_cost,
        hourly_consumption=schedule.hourly_consumption,
        hourly_data={**schedule.hourly_data, "strategic_intent": intents},
        summary=schedule.summary,
        solar_charged=schedule.solar_charged,
        original_dp_results={
            **schedule.original_dp_results,
            "strategic_intent": intents,
            "period_data": period_data,
        },
        forced_from_period=from_period,
    )
