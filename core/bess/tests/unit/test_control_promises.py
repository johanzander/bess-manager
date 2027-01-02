"""What the discharge inhibit, fuse protection and force mode guarantee, on
every platform and plan type.

The promises are declared once, in the table under "What the user's controls
guarantee" in `docs/INVERTER_PLATFORMS.md`. These tests read that table and run
each row through the real write path, so neither can change alone. The inhibit
was previously fixed one plan type at a time (#881, #868, #1006) because nothing
looked at all of them together.
"""

import re
from collections.abc import Iterator
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from core.bess.battery_system_manager import BatterySystemManager
from core.bess.force_mode import FORCE_MODES
from core.bess.huawei_controller import EXCESS_PV_CHARGE
from core.bess.period_target import ApplyTrigger
from core.bess.price_manager import MockSource
from core.bess.simulation.inverter_simulator import ControlCommand, mode_to_power
from core.bess.simulation.vpp_simulator import VppCommand, vpp_command_to_power
from core.bess.tests.conftest import MockHomeAssistantController
from core.bess.tests.helpers import at_period, store_plan_period

DOC = Path(__file__).resolve().parents[4] / "docs" / "INVERTER_PLATFORMS.md"
PERIOD = 20
DT = 0.25

# An evening with a car charging: 18 kW of load, no solar, battery at 60%.
LOAD_KW = 18.0
FULL_POWER_KWH = 3.75  # 15 kW for a quarter, the default battery limit

# Battery action per plan type. GRID_CHARGING is absent: it never discharges.
DISCHARGE_TEST_PLANS = {
    "LOAD_SUPPORT": -FULL_POWER_KWH,
    "BATTERY_EXPORT": -FULL_POWER_KWH,
    "SOLAR_STORAGE": 0.0,
    "SOLAR_EXPORT": 0.0,
    "IDLE": 0.0,
}


@dataclass(frozen=True)
class Promise:
    platform: str
    control_mode: str
    inhibit_gaps: frozenset[str]
    charge_power_planned: bool
    live_fuse_guard: bool
    modes_not_offered: frozenset[str]

    def __str__(self) -> str:
        return f"{self.platform}-{self.control_mode}"


def _names(cell: str) -> frozenset[str]:
    return frozenset(re.findall(r"`([A-Z_]+)`", cell))


def _inhibit_gaps(cell: str) -> frozenset[str]:
    if cell == "Held":
        return frozenset()
    if cell.startswith("Held, except "):
        gaps = _names(cell)
        assert gaps, f"no plan type named in {cell!r}"
        return gaps
    assert cell.startswith("Not held"), cell
    return frozenset(DISCHARGE_TEST_PLANS)


def _read_promises() -> list[Promise]:
    section = DOC.read_text().split("### What the user's controls guarantee\n")[1]
    section = section.split("\n### ")[0]
    rows = [line for line in section.splitlines() if line.startswith("| `")]
    promises = []
    for row in rows:
        platform, mode, inhibit, charge, guard, not_offered = (
            cell.strip() for cell in row.strip("|").split("|")
        )
        promises.append(
            Promise(
                platform=platform.strip("`"),
                control_mode=mode,
                inhibit_gaps=_inhibit_gaps(inhibit),
                charge_power_planned={"Planned": True, "Not controlled": False}[charge],
                live_fuse_guard={"Yes": True, "No": False}[guard],
                modes_not_offered=_names(not_offered),
            )
        )
    return promises


PROMISES = _read_promises()
per_platform = pytest.mark.parametrize("promise", PROMISES, ids=str)


class _Controller(MockHomeAssistantController):
    def __init__(self, inhibit_active: bool) -> None:
        super().__init__()
        self.inhibit_active = inhibit_active
        self.settings["battery_soc"] = 60
        self.excess_pv_mode = EXCESS_PV_CHARGE

    def get_discharge_inhibit_active(self) -> bool:
        return self.inhibit_active

    def get_pv_power(self) -> float:
        return 0.0

    def get_local_load_power(self) -> float:
        return LOAD_KW * 1000

    def get_huawei_excess_pv_mode(self) -> str:
        return self.excess_pv_mode

    def set_huawei_excess_pv_mode(self, mode: str) -> None:
        self.excess_pv_mode = mode


@pytest.fixture(autouse=True)
def _clock_in_test_period() -> Iterator[None]:
    with at_period(PERIOD):
        yield


def _make(
    promise: Promise, inhibit_active: bool = False
) -> tuple[BatterySystemManager, _Controller]:
    controller = _Controller(inhibit_active)
    bsm = BatterySystemManager(
        controller=controller,
        price_source=MockSource([1.0] * 96),
        addon_options={
            "inverter": {
                "platform": promise.platform,
                "control_mode": promise.control_mode,
            }
        },
    )
    bsm.battery_settings.inverter_rated_power_kw = (
        bsm.battery_settings.max_discharge_power_kw
    )
    return bsm, controller


def _write(
    promise: Promise, intent: str, action_kwh: float, inhibit_active: bool = False
) -> tuple[BatterySystemManager, dict[str, Any]]:
    """Every hardware write BESS makes for one period of this plan."""
    bsm, controller = _make(promise, inhibit_active)
    # The plan allows extra discharge within the quarter, so on TOU platforms
    # a plan that only holds would serve the load if the inhibit did not stop it.
    store_plan_period(
        bsm, PERIOD, intent, action_kwh, discharge_allowed=True, grid_imported=1.0
    )
    bsm._apply_period_schedule(PERIOD)
    bsm.adjust_charging_power()
    bsm.reconcile_current_period(ApplyTrigger.MINUTE_TICK)
    return bsm, deepcopy(controller.calls)


def _battery_serves_the_load(
    bsm: BatterySystemManager, intent: str, calls: dict[str, Any]
) -> bool:
    """Whether the battery discharges into the 18 kW load under these writes."""
    settings = bsm.battery_settings
    home, soe = LOAD_KW * DT, settings.total_capacity * 0.6
    if calls["growatt_vpp_periods"]:
        last = calls["growatt_vpp_periods"][-1]
        power = vpp_command_to_power(
            VppCommand(last["power_pct"], last["remote_control_enabled"]),
            solar=0.0,
            home=home,
            soe=soe,
            settings=settings,
            dt=DT,
        )
    elif calls["discharge_rate"]:
        inverter = bsm._inverter_controller
        assert inverter is not None
        power = mode_to_power(
            ControlCommand(
                battery_mode=inverter.INTENT_TO_MODE[intent],
                discharge_rate_pct=calls["discharge_rate"][-1],
                grid_charge=False,
            ),
            solar=0.0,
            home=home,
            soe=soe,
            settings=settings,
            dt=DT,
        )
    else:
        # Native SolaX with VPP disabled, and the inverters that run a slot list
        # with no per-period write: their own self-use covers the load. No
        # execution model exists for them, so this is the documented behaviour
        # in INVERTER_PLATFORMS.md, not a simulated one.
        return True
    return power is not None and power < 0


def test_every_platform_has_a_row() -> None:
    rows = {promise.platform for promise in PROMISES}
    assert rows == BatterySystemManager.VALID_PLATFORMS
    assert len(PROMISES) == len({str(promise) for promise in PROMISES})


@per_platform
@pytest.mark.parametrize("intent", sorted(DISCHARGE_TEST_PLANS))
def test_discharge_inhibit(promise: Promise, intent: str) -> None:
    bsm, calls = _write(
        promise, intent, DISCHARGE_TEST_PLANS[intent], inhibit_active=True
    )

    serves_load = _battery_serves_the_load(bsm, intent, calls)
    assert serves_load is (intent in promise.inhibit_gaps)


@per_platform
def test_load_support_serves_the_load_without_the_inhibit(promise: Promise) -> None:
    """The contrast that gives `test_discharge_inhibit` its meaning."""
    bsm, calls = _write(promise, "LOAD_SUPPORT", DISCHARGE_TEST_PLANS["LOAD_SUPPORT"])

    assert _battery_serves_the_load(bsm, "LOAD_SUPPORT", calls)


@per_platform
def test_charge_power_follows_the_plan(promise: Promise) -> None:
    _, half = _write(promise, "GRID_CHARGING", FULL_POWER_KWH / 2)
    _, full = _write(promise, "GRID_CHARGING", FULL_POWER_KWH)

    assert (half != full) is promise.charge_power_planned


@per_platform
def test_live_fuse_guard(promise: Promise) -> None:
    bsm, _ = _make(promise)
    bsm.home_settings.power_monitoring_enabled = True
    bsm._sync_power_monitor()

    assert (bsm._power_monitor is not None) is promise.live_fuse_guard


@per_platform
def test_force_modes_offered(promise: Promise) -> None:
    bsm, _ = _make(promise)

    assert bsm.supported_force_modes == FORCE_MODES - promise.modes_not_offered
