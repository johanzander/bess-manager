"""User-set force mode: an override of the optimizer's plan, held until cleared.

The optimizer keeps planning every cycle; only what is commanded to the
inverter follows the override. The override is expressed in the vocabulary
every platform already executes -- a strategic intent plus a per-period
battery action -- so each platform runs a forced mode exactly the way it runs
that intent when the optimizer plans it, with no platform-specific code here.
"""

import math

from .dp_battery_algorithm import period_export_caps_kwh, period_import_caps_kwh
from .dp_schedule import DPSchedule
from .execution_model import LATTICE_EPS, PlatformCapabilities, lattice_grid_charge
from .settings import BatterySettings, HomeSettings
from .time_utils import PERIOD_HOURS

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
    # (get_period_settings and the TOU / period-list sync), so an uncapped
    # forced action converts back to exactly the maximum rate -- including on
    # DST days, whose period count is not 96. The forecasts and the fuse are
    # held to the real quarter-hour, as in the period write.
    scale = 24.0 / period_count / PERIOD_HOURS
    return [
        scale
        * forced_period_action_kwh(
            mode,
            battery_settings,
            home_settings,
            capabilities,
            home_kwh=home_consumption[t],
            solar_kwh=solar_production[t],
            dt=PERIOD_HOURS,
        )
        for t in range(period_count)
    ]


def forced_period_action_kwh(
    mode: str,
    battery_settings: BatterySettings,
    home_settings: HomeSettings,
    capabilities: PlatformCapabilities,
    home_kwh: float,
    solar_kwh: float,
    dt: float,
) -> float:
    """The battery action (kWh, + charge / - discharge) ``mode`` commands for
    one period of ``dt`` hours with this forecast load and solar -- the rule
    `forced_actions_kwh` documents. The fuse caps are the same for every
    period, so one period's action needs only that period's forecast: the
    period write derives it from the period's own plan row (#952)."""
    if mode not in FORCE_MODES:
        raise ValueError(f"Unknown force mode: {mode}")
    if mode == "GRID_CHARGING":
        import_caps = period_import_caps_kwh(home_settings, None, 1, dt)
        full_charge = battery_settings.max_charge_power_kw * dt
        if import_caps is None:
            return full_charge
        charge_step = capabilities.charge_rate_step_kw(battery_settings) * dt
        return float(
            lattice_grid_charge(
                0.0,
                _capped(
                    full_charge,
                    import_caps[0],
                    # Import = load + charge - solar: the cap leaves the
                    # charge whatever the net load does not use.
                    solar_kwh - home_kwh,
                ),
                charge_step,
            )
        )
    if mode == "BATTERY_EXPORT":
        export_caps = period_export_caps_kwh(home_settings, 1, dt)
        full_discharge = battery_settings.max_discharge_power_kw * dt
        if export_caps is None:
            return -full_discharge
        discharge_step = capabilities.discharge_rate_step_kw(battery_settings) * dt
        return (
            -math.floor(
                _capped(
                    full_discharge,
                    export_caps[0],
                    # Export = discharge + solar - load: the load absorbs part of
                    # the discharge, solar adds to it.
                    home_kwh - solar_kwh,
                )
                / discharge_step
                + LATTICE_EPS
            )
            * discharge_step
        )
    if mode == "LOAD_SUPPORT":
        return -battery_settings.max_discharge_power_kw * dt
    return 0.0


def forced_intent(mode: str, action_kwh: float) -> str:
    """The intent a period under ``mode`` is commanded with, given its action.

    It is the mode itself, except where the forecast leaves no room under the
    fuse for even one charge step: a GRID_CHARGING command with no power has
    no rate of its own and is written as full power, so that period is
    commanded as SOLAR_STORAGE, which never charges from the grid. IDLE would
    not do: a VPP hold asks for 1% charge."""
    if mode == "GRID_CHARGING" and action_kwh <= 0:
        return "SOLAR_STORAGE"
    return mode


def _capped(full_kwh: float, cap_kwh: float | None, room_kwh: float) -> float:
    """``full_kwh``, cut to what a grid cap leaves once the house's own flow
    is counted: ``room_kwh`` is how much it widens (+) or narrows (-) the cap.
    No cap this period leaves it whole."""
    if cap_kwh is None:
        return full_kwh
    return min(full_kwh, max(0.0, cap_kwh + room_kwh))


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

    Periods before ``from_period`` keep the plan's intent and action. The
    plan's energy trajectory and per-period decisions (``state_of_energy``,
    ``period_data``) are left as the optimizer produced them: they describe
    what the optimizer would have done, and ``forced_from_period`` marks
    where the commanded schedule stops following them.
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

    actions = list(schedule.actions[:from_period]) + forced_actions[from_period:]
    intents = list(schedule.strategic_intents[:from_period]) + [
        forced_intent(mode, action) for action in forced_actions[from_period:]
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
        },
        forced_from_period=from_period,
    )
