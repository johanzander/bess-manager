"""The wanted state of the inverter for one period (#952).

`docs/agents/architecture.md` → Hardware Control: every per-period hardware
write is derived fresh from the period's start instant, the time-keyed plan and
one read of each live input, and handed to the inverter controller as one
`PeriodTarget`. Nothing is replayed from arguments captured earlier.
"""

from dataclasses import dataclass
from datetime import datetime
from enum import Enum


class ApplyTrigger(Enum):
    """What asked for the current period to be reconciled."""

    QUARTERLY = "quarterly"  # the scheduled cycle, startup and re-plans
    RETRY = "retry"  # a timed retry after a failed write
    MINUTE_TICK = "minute_tick"  # the every-minute check (inhibit changes)


@dataclass(frozen=True)
class LiveInputs:
    """The live readings one reconcile is based on, each read exactly once."""

    inhibit_active: bool
    at_reserve_floor: bool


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
