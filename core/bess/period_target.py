"""The wanted state of the inverter for one period (#952).

`docs/agents/architecture.md` → Hardware Control: every per-period hardware
write is derived fresh from the period's start instant, the time-keyed plan and
one read of each live input, and handed to the inverter controller as one
`PeriodTarget`. Nothing is replayed from arguments captured earlier.
"""

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import TYPE_CHECKING

from .execution_model import intra_period_discharge_gate
from .models import PeriodData
from .strategic_intent import discharge_ceiling_lifts, idle_hold_releasable
from .time_utils import PERIOD_HOURS

if TYPE_CHECKING:
    from .inverter_controller import InverterController


class ApplyTrigger(Enum):
    """What asked for the current period to be reconciled."""

    QUARTERLY = "quarterly"  # the scheduled cycle, startup and re-plans
    RETRY = "retry"  # a timed retry after a failed write
    MINUTE_TICK = "minute_tick"  # the every-minute check (inhibit changes)
    FORCE_MODE = "force_mode"  # a force mode was set or cleared


@dataclass(frozen=True)
class PendingFailure:
    """A period whose write failed and whose timed retries are still to run.

    Retries carry no command: each one reconciles the current period afresh,
    and this record is only what is needed to time, cancel and report them
    (#952)."""

    period_start: datetime
    # Kept, not recomputed from period_start: after midnight yesterday's
    # timestamp no longer maps to an index of today's (#952 review).
    period_index: int
    first_attempt_at: datetime
    attempts: int
    error: str
    job_ids: tuple[str, ...]


@dataclass(frozen=True)
class LiveInputs:
    """The live readings one reconcile is based on, each read exactly once."""

    inhibit_active: bool
    at_reserve_floor: bool
    # Measured solar minus house load; None unless the inhibit holds a period
    # that should store it (`stores_surplus_while_inhibited`).
    solar_surplus_kw: float | None


@dataclass(frozen=True)
class PeriodTarget:
    """Everything a controller needs to act on one period.

    Rates are final: the intra-period ceiling lift and the discharge inhibit
    are already applied, so a controller never reads the plan or a live input
    itself. Equality is value equality -- the minute tick writes only when the
    target differs from the last one attempted.
    """

    period_start: datetime
    period_index: int  # for logs and display only, never for lookup
    intent: str
    battery_action_kw: float
    grid_charge: bool
    discharge_rate: int
    charge_rate: int
    block_passive_charging: bool
    at_reserve_floor: bool
    discharge_authorized: bool
    inhibit_active: bool
    forced: bool = False


@dataclass(frozen=True)
class PlannedRates:
    """What a period's plan row asks of the inverter, before any live input."""

    battery_action_kw: float
    grid_charge: bool
    discharge_rate: int
    block_passive_charging: bool
    charge_rate: int


def planned_rates(
    period_data: PeriodData, inverter: "InverterController"
) -> PlannedRates:
    """The rate mapping of a plan row -- shared by the period write and the
    minute charge-power adjustment, so both read the same row the same way."""
    # A quarter is 0.25 h on every day, DST included (time_utils.PERIOD_HOURS).
    return command_rates(
        period_data.decision.strategic_intent,
        (period_data.decision.battery_action or 0.0) / PERIOD_HOURS,
        inverter,
        charge_command_kw=period_data.decision.commanded_action_kwh / PERIOD_HOURS,
    )


def commanded_rates(
    period_data: PeriodData,
    forced: tuple[str, float] | None,
    inverter: "InverterController",
) -> PlannedRates:
    """The rates a period commands: an active force mode's ``(intent,
    battery_action_kw)``, otherwise its plan row's (#879)."""
    if forced is None:
        return planned_rates(period_data, inverter)
    return command_rates(forced[0], forced[1], inverter, charge_command_kw=forced[1])


def command_rates(
    intent: str,
    battery_action_kw: float,
    inverter: "InverterController",
    charge_command_kw: float,
) -> PlannedRates:
    """The rate mapping of one intent and battery power, whether a plan row's
    or a force mode's (#879).

    ``charge_command_kw`` sets the charge rate. It exceeds the planned power only
    where temperature derating limits the plan
    (`DecisionData.charge_command_kwh`)."""
    grid_charge, discharge_rate, block_passive_charging = inverter.compute_rates(
        intent, battery_action_kw
    )
    charge_rate = inverter.compute_charge_rate(
        intent, inverter.INTENT_TO_CONTROL[intent], charge_command_kw
    )
    return PlannedRates(
        battery_action_kw,
        grid_charge,
        discharge_rate,
        block_passive_charging,
        charge_rate,
    )


def derive_period_target(
    period_start: datetime,
    period_index: int,
    period_data: PeriodData,
    live: LiveInputs,
    inverter: "InverterController",
    discharge_rate_is_load_following: bool,
    forced: tuple[str, float] | None,
) -> PeriodTarget:
    """The wanted state for one period, from its plan row and one read of the
    live inputs. Pure: the same arguments always give the same target.

    The rules are the ones the write path has always applied, in the same
    order -- rate mapping, the intra-period ceiling lift (#526, #811), the
    IDLE-hold release (#786) and the discharge inhibit -- but fed from the
    period's own plan row, so nothing depends on which day's plan the
    controller's arrays hold (#952).

    ``forced`` is an active force mode's ``(intent, battery_action_kw)``, or
    None to follow the plan (#879). It replaces the plan's intent and power,
    and the plan-derived gates are skipped: the ceiling lift and the IDLE-hold
    release are the plan's verdict on its own action, and would add discharge
    to a forced SOLAR_STORAGE or IDLE. The inhibit still applies.
    """
    decision = period_data.decision
    intent = decision.strategic_intent if forced is None else forced[0]
    rates = commanded_rates(period_data, forced, inverter)
    battery_action_kw = rates.battery_action_kw
    grid_charge, discharge_rate = rates.grid_charge, rates.discharge_rate
    block_passive_charging, charge_rate = (
        rates.block_passive_charging,
        rates.charge_rate,
    )

    verdict_open = decision.intra_period_discharge_allowed
    planned_import = period_data.energy.grid_imported
    # Only where the rate is a load-following ceiling: on a forced-power
    # platform a lifted ceiling would force a full-power discharge (#324).
    if (
        forced is None
        and discharge_rate_is_load_following
        and discharge_ceiling_lifts(intent, verdict_open, planned_import)
    ):
        discharge_rate = max(discharge_rate, intra_period_discharge_gate(True))

    # The inhibit (e.g. an EV charging) forbids the battery serving the house:
    # it zeroes a discharge rate and withdraws an IDLE-hold release.
    discharge_authorized = (
        forced is None
        and idle_hold_releasable(verdict_open, planned_import)
        and not live.inhibit_active
    )
    if live.inhibit_active:
        discharge_rate = 0
    if live.solar_surplus_kw is not None:
        charge_rate = inverter.surplus_charge_rate(live.solar_surplus_kw)

    return PeriodTarget(
        period_start=period_start,
        period_index=period_index,
        intent=intent,
        battery_action_kw=battery_action_kw,
        grid_charge=grid_charge,
        discharge_rate=discharge_rate,
        charge_rate=charge_rate,
        block_passive_charging=block_passive_charging,
        at_reserve_floor=live.at_reserve_floor,
        discharge_authorized=discharge_authorized,
        inhibit_active=live.inhibit_active,
        forced=forced is not None,
    )
