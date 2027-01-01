"""derive_period_target: one period's wanted state from the time-keyed plan
and one read of the live inputs (#952).

Pure function, so these tests need no manager and no clock: the plan row,
the live readings and the platform's rate mapping are all arguments.
"""

from core.bess import time_utils
from core.bess.execution_model import command_index
from core.bess.growatt_min_controller import GrowattMinController
from core.bess.models import PeriodData
from core.bess.period_target import LiveInputs, PeriodTarget, derive_period_target
from core.bess.settings import BatterySettings
from core.bess.tests.helpers import make_period_data

PERIOD = 20
# -0.75 kWh over a quarter is -3.0 kW; on the default 15 kW battery that is
# 20%, the same baseline test_load_support_discharge_gate.py pins.
BASELINE_ACTION_KWH = -0.75
BASELINE_DISCHARGE_RATE = 20

CALM = LiveInputs(inhibit_active=False, at_reserve_floor=False, solar_surplus_kw=None)


def _derive(
    period_data: PeriodData, live: LiveInputs = CALM, load_following: bool = True
) -> PeriodTarget:
    return derive_period_target(
        time_utils.period_index_to_timestamp(PERIOD),
        PERIOD,
        period_data,
        live,
        GrowattMinController(battery_settings=BatterySettings()),
        load_following,
        None,
    )


def test_load_support_rate_from_store_action() -> None:
    target = _derive(make_period_data(PERIOD, "LOAD_SUPPORT", BASELINE_ACTION_KWH))
    assert target.intent == "LOAD_SUPPORT"
    assert target.discharge_rate == BASELINE_DISCHARGE_RATE
    assert target.period_start == time_utils.period_index_to_timestamp(PERIOD)


def test_ceiling_lift_only_when_load_following() -> None:
    row = make_period_data(
        PERIOD, "LOAD_SUPPORT", BASELINE_ACTION_KWH, discharge_allowed=True
    )
    assert _derive(row, load_following=True).discharge_rate > BASELINE_DISCHARGE_RATE
    assert _derive(row, load_following=False).discharge_rate == BASELINE_DISCHARGE_RATE


def test_inhibit_zeroes_rate_and_withdraws_release() -> None:
    inhibited = LiveInputs(
        inhibit_active=True, at_reserve_floor=False, solar_surplus_kw=None
    )
    discharging = _derive(
        make_period_data(PERIOD, "LOAD_SUPPORT", BASELINE_ACTION_KWH), inhibited
    )
    assert discharging.discharge_rate == 0
    assert discharging.inhibit_active is True

    # An IDLE period the plan would release: the inhibit withdraws it.
    releasable = make_period_data(PERIOD, "IDLE", 0.0, discharge_allowed=True)
    assert _derive(releasable).discharge_authorized is True
    assert _derive(releasable, inhibited).discharge_authorized is False


def test_action_kw_uses_quarter_hours_on_dst_day() -> None:
    # Independent of the day's period count: 0.75 kWh in a quarter is 3 kW.
    target = _derive(make_period_data(PERIOD, "LOAD_SUPPORT", BASELINE_ACTION_KWH))
    assert target.battery_action_kw == -3.0


def test_grid_charging_charge_rate_action_derived() -> None:
    settings = BatterySettings()
    target = _derive(make_period_data(PERIOD, "GRID_CHARGING", 1.0))
    assert target.grid_charge is True
    assert target.charge_rate == command_index(
        4.0, settings.max_charge_power_kw / 100, rate_is_ceiling=True
    )


def test_at_reserve_floor_comes_from_live_inputs() -> None:
    floor = LiveInputs(
        inhibit_active=False, at_reserve_floor=True, solar_surplus_kw=None
    )
    assert _derive(make_period_data(PERIOD, "IDLE", 0.0), floor).at_reserve_floor
