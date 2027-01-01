"""The minute tick (formerly apply_discharge_inhibit()) must route through
the inverter controller's per-period write path, not write directly to the
EMS discharge_rate entity.

Found during #324 code review: apply_discharge_inhibit() called
self.controller.set_discharging_power_rate() directly, bypassing
self._inverter_controller.apply_period(). On platforms where
discharge_rate_is_load_following is False (VPP-style control), hardware
never reads that EMS entity -- it reads growatt_vpp_power / active-power
targets instead. So on exactly the platforms #324 concerns, the mid-period
discharge-inhibit safety mechanism (meant to stop discharge within ~1 minute
when e.g. an EV starts charging) was a dead write: it recorded a suppression
in the mock's discharge_rate call list, but never touched the VPP command
actually controlling the inverter.
"""

from collections.abc import Iterator

import pytest

from core.bess.battery_system_manager import BatterySystemManager
from core.bess.period_target import ApplyTrigger
from core.bess.price_manager import MockSource
from core.bess.settings import BatterySettings
from core.bess.simulation.vpp_simulator import VppCommand, vpp_command_to_power
from core.bess.solax_modbus_growatt_controller import SolaxModbusGrowattSphController
from core.bess.tests.conftest import MockHomeAssistantController
from core.bess.tests.helpers import at_period, store_plan_period

PERIOD = 20


class InhibitableController(MockHomeAssistantController):
    def __init__(self, inhibit_active: bool = False) -> None:
        super().__init__()
        self.inhibit_active = inhibit_active
        self.pv_w: float | None = 0.0
        self.load_w: float | None = 18000.0

    def get_discharge_inhibit_active(self) -> bool:
        return self.inhibit_active

    def get_pv_power(self) -> float | None:
        return self.pv_w

    def get_local_load_power(self) -> float | None:
        return self.load_w


def _make_vpp_bsm(
    inhibit_active: bool = False,
) -> tuple[BatterySystemManager, InhibitableController]:
    controller = InhibitableController(inhibit_active=inhibit_active)
    bsm = BatterySystemManager(
        controller=controller,
        price_source=MockSource([1.0] * 96),
        addon_options={
            "inverter": {
                "platform": "solax_modbus_growatt_min",
                "control_mode": "vpp",
            }
        },
    )
    return bsm, controller


@pytest.fixture(autouse=True)
def _clock_in_test_period() -> Iterator[None]:
    """The minute tick reconciles the period the clock is in (#952), so the
    clock sits inside PERIOD, where these tests' plan rows are."""
    with at_period(PERIOD):
        yield


class TestApplyDischargeInhibitRoutesThroughVppPath:
    def test_inhibit_suppresses_the_actual_vpp_command(self) -> None:
        # BATTERY_EXPORT, not LOAD_SUPPORT: #413 made LOAD_SUPPORT release VPP
        # control entirely (no forced rate to suppress), so it no longer
        # exercises this routing path. BATTERY_EXPORT still forces a rate.
        bsm, controller = _make_vpp_bsm(inhibit_active=False)
        store_plan_period(bsm, PERIOD, "BATTERY_EXPORT", -3.75)  # -15 kW -> 100%
        bsm._apply_period_schedule(PERIOD)
        assert controller.calls["growatt_vpp_periods"][-1]["power_pct"] == -100

        controller.inhibit_active = True
        bsm.reconcile_current_period(ApplyTrigger.MINUTE_TICK)

        vpp_call = controller.calls["growatt_vpp_periods"][-1]
        assert vpp_call["power_pct"] == 0
        # BATTERY_EXPORT blocks passive charging (INTENT_TO_CONTROL charge_rate=0)
        # -- an inhibited discharge should hold the battery (grid first), not
        # fall back to self-use and let solar recharge it mid-inhibit. Fixed
        # alongside #355 (see
        # docs/superpowers/specs/2026-07-20-vpp-passive-charge-block-design.md) --
        # this was the same class of bug on the discharge-inhibit path.
        assert vpp_call["remote_control_enabled"] is True

    def test_inhibit_release_restores_the_actual_vpp_command(self) -> None:
        bsm, controller = _make_vpp_bsm(inhibit_active=True)
        store_plan_period(bsm, PERIOD, "BATTERY_EXPORT", -3.75)  # -15 kW -> 100%
        bsm._apply_period_schedule(PERIOD)  # inhibited: desired=100, applied=0

        controller.inhibit_active = False
        bsm.reconcile_current_period(ApplyTrigger.MINUTE_TICK)

        vpp_call = controller.calls["growatt_vpp_periods"][-1]
        assert vpp_call["power_pct"] == -100
        assert vpp_call["remote_control_enabled"] is True


def _battery_power_under_last_command(
    bsm: BatterySystemManager, controller: InhibitableController
) -> float | None:
    """What the battery does under the VPP command BSM last wrote, executed
    through `vpp_simulator`'s firmware model: an evening of two EVs charging
    (18 kW house deficit, no solar) on a battery well above its floor --
    #881's night. 0.0 or None means the battery is not discharging."""
    vpp_call = controller.calls["growatt_vpp_periods"][-1]
    settings = bsm.battery_settings
    return vpp_command_to_power(
        VppCommand(vpp_call["power_pct"], vpp_call["remote_control_enabled"]),
        solar=0.0,
        home=18.0 * 0.25,
        soe=settings.total_capacity * 0.6,
        settings=settings,
        dt=0.25,
    )


def _discharging(power: float | None) -> bool:
    return power is not None and power < 0


class TestInhibitHoldsLoadSupport:
    """#881: on Growatt VPP a LOAD_SUPPORT period releases remote control, so
    the inverter's own self-use covers whatever load appears -- including the
    EVs the discharge inhibit exists to keep the battery out of. The inhibit
    zeroed the discharge rate, but the release ignored the rate, so the
    inhibit did nothing on exactly the periods it matters most.

    Asserted on the battery's resulting power under the firmware model, not on
    the register values: the point is that the battery stops serving the load.
    """

    def test_load_support_follows_load_without_inhibit(self) -> None:
        """Unchanged #413 behaviour: no inhibit, the period follows load."""
        bsm, controller = _make_vpp_bsm(inhibit_active=False)
        store_plan_period(bsm, PERIOD, "LOAD_SUPPORT", -0.1)
        bsm._apply_period_schedule(PERIOD)

        power = _battery_power_under_last_command(bsm, controller)
        assert power is not None and power < -1.0

    def test_inhibit_keeps_the_battery_out_of_the_load(self) -> None:
        bsm, controller = _make_vpp_bsm(inhibit_active=True)
        store_plan_period(bsm, PERIOD, "LOAD_SUPPORT", -0.1)
        bsm._apply_period_schedule(PERIOD)

        assert not _discharging(_battery_power_under_last_command(bsm, controller))

    def test_inhibit_toggling_mid_period_holds_then_restores(self) -> None:
        """The every-minute inhibit job must reach a LOAD_SUPPORT period too:
        an EV that starts charging mid-period stops the discharge, and one that
        stops hands the period back to load-following."""
        bsm, controller = _make_vpp_bsm(inhibit_active=False)
        store_plan_period(bsm, PERIOD, "LOAD_SUPPORT", -0.1)
        bsm._apply_period_schedule(PERIOD)

        controller.inhibit_active = True
        bsm.reconcile_current_period(ApplyTrigger.MINUTE_TICK)
        assert not _discharging(_battery_power_under_last_command(bsm, controller))

        controller.inhibit_active = False
        bsm.reconcile_current_period(ApplyTrigger.MINUTE_TICK)
        power = _battery_power_under_last_command(bsm, controller)
        assert power is not None and power < -1.0


class TestInhibitHoldsSolarStorage:
    """#868: a SOLAR_STORAGE period releases remote control so the battery can
    absorb solar surplus, but the released inverter also covers any deficit.
    When solar comes in below load -- an EV charging on a cloudy day -- the
    battery drained into the car with the inhibit on, because SOLAR_STORAGE's
    discharge rate is already 0 and the inhibit had nothing left to zero.

    The inhibit is a live input the DP never sees, so there is no planned cost
    to compare against (no R == P form); the battery's power under the
    firmware model is the outcome.
    """

    def test_solar_storage_serves_a_deficit_without_inhibit(self) -> None:
        bsm, controller = _make_vpp_bsm(inhibit_active=False)
        store_plan_period(bsm, PERIOD, "SOLAR_STORAGE", 0.0)
        bsm._apply_period_schedule(PERIOD)

        power = _battery_power_under_last_command(bsm, controller)
        assert power is not None and power < -1.0

    def test_inhibit_keeps_the_battery_out_of_the_load(self) -> None:
        bsm, controller = _make_vpp_bsm(inhibit_active=True)
        store_plan_period(bsm, PERIOD, "SOLAR_STORAGE", 0.0)
        bsm._apply_period_schedule(PERIOD)

        assert not _discharging(_battery_power_under_last_command(bsm, controller))

    def test_inhibit_toggling_mid_period_holds_then_restores(self) -> None:
        bsm, controller = _make_vpp_bsm(inhibit_active=False)
        store_plan_period(bsm, PERIOD, "SOLAR_STORAGE", 0.0)
        bsm._apply_period_schedule(PERIOD)

        controller.inhibit_active = True
        bsm.reconcile_current_period(ApplyTrigger.MINUTE_TICK)
        assert not _discharging(_battery_power_under_last_command(bsm, controller))

        controller.inhibit_active = False
        bsm.reconcile_current_period(ApplyTrigger.MINUTE_TICK)
        power = _battery_power_under_last_command(bsm, controller)
        assert power is not None and power < -1.0

    def test_inhibit_releases_at_the_reserve_floor(self) -> None:
        """At the floor there is nothing left to hold, and holding would keep
        the BMS awake (#592) -- the same exception IDLE and LOAD_SUPPORT have.

        Asserted on the command: at the floor neither a hold nor a release
        moves energy in the model, so only the command tells them apart.
        """
        bsm, controller = _make_vpp_bsm(inhibit_active=True)
        controller.settings["battery_soc"] = bsm.battery_settings.min_soc
        store_plan_period(bsm, PERIOD, "SOLAR_STORAGE", 0.0)
        bsm._apply_period_schedule(PERIOD)

        vpp_call = controller.calls["growatt_vpp_periods"][-1]
        assert vpp_call["remote_control_enabled"] is False


def _charge_kw(bsm: BatterySystemManager, controller: InhibitableController) -> float:
    """Charge power the last VPP command asks for. The firmware model cannot
    stand in here: its STORE physics is binary and it rejects partial charge
    rates (see `vpp_command_to_power`), so the command is scaled by what one
    percent means on this inverter."""
    inverter = bsm._inverter_controller
    assert inverter is not None
    command = controller.calls["growatt_vpp_periods"][-1]
    assert command["remote_control_enabled"] is True
    power_pct: int = command["power_pct"]
    return power_pct * inverter.charge_resolution_kw(inverter.max_charge_power_kw)


class TestInhibitStoresSolarSurplus:
    """#991: the +1% hold keeps the battery out of the load, but also exports
    nearly all solar surplus. While the inhibit holds a SOLAR_STORAGE period,
    the charge power follows the measured surplus."""

    def _inhibited(
        self, pv_w: float | None, load_w: float | None, intent: str = "SOLAR_STORAGE"
    ) -> tuple[BatterySystemManager, InhibitableController]:
        bsm, controller = _make_vpp_bsm(inhibit_active=True)
        controller.pv_w, controller.load_w = pv_w, load_w
        store_plan_period(bsm, PERIOD, intent, 0.0)
        bsm._apply_period_schedule(PERIOD)
        return bsm, controller

    def test_the_surplus_is_stored_without_importing(self) -> None:
        bsm, controller = self._inhibited(pv_w=7000.0, load_w=4000.0)
        assert 2.8 < _charge_kw(bsm, controller) <= 3.0

    def test_the_charge_power_follows_the_surplus_every_minute(self) -> None:
        bsm, controller = self._inhibited(pv_w=7000.0, load_w=4000.0)
        controller.load_w = 6000.0
        bsm.reconcile_current_period(ApplyTrigger.MINUTE_TICK)
        assert 0.8 < _charge_kw(bsm, controller) <= 1.0

        controller.load_w = 9000.0
        bsm.reconcile_current_period(ApplyTrigger.MINUTE_TICK)
        assert controller.calls["growatt_vpp_periods"][-1]["power_pct"] == 1

    def test_an_unchanged_surplus_writes_nothing(self) -> None:
        bsm, controller = self._inhibited(pv_w=7000.0, load_w=4000.0)
        writes = len(controller.calls["growatt_vpp_periods"])
        bsm.reconcile_current_period(ApplyTrigger.MINUTE_TICK)
        assert len(controller.calls["growatt_vpp_periods"]) == writes

    def test_the_battery_limit_caps_the_charge_power(self) -> None:
        bsm, controller = self._inhibited(pv_w=60000.0, load_w=0.0)
        limit_kw = bsm.battery_settings.max_charge_power_kw
        assert _charge_kw(bsm, controller) == pytest.approx(limit_kw)

    @pytest.mark.parametrize(("pv_w", "load_w"), [(None, 500.0), (7000.0, None)])
    def test_an_unreadable_sensor_keeps_the_hold(
        self, pv_w: float | None, load_w: float | None
    ) -> None:
        _, controller = self._inhibited(pv_w=pv_w, load_w=load_w)
        command = controller.calls["growatt_vpp_periods"][-1]
        assert (command["power_pct"], command["remote_control_enabled"]) == (1, True)

    def test_other_held_intents_keep_the_plain_hold(self) -> None:
        _, controller = self._inhibited(pv_w=7000.0, load_w=4000.0, intent="IDLE")
        assert controller.calls["growatt_vpp_periods"][-1]["power_pct"] == 1

    def test_gen3_scales_by_the_inverter_rating(self) -> None:
        """One percent is the 10 kW rating there, not the battery limit (#976)."""
        settings = BatterySettings(
            max_charge_power_kw=6.4,
            max_discharge_power_kw=6.4,
            inverter_rated_power_kw=10.0,
        )
        inverter = SolaxModbusGrowattSphController(settings)
        assert inverter.surplus_charge_rate(3.0) == 30
        assert inverter.surplus_charge_rate(20.0) == 64


class TestCommandedModeFieldsFollowTheInhibit:
    """The status shown as "Current Mode" is what the inverter was commanded,
    not what the plan row says: with the inhibit holding the battery, the plan
    still reads "released"."""

    @pytest.mark.parametrize(
        ("intent", "action_kwh"), [("SOLAR_STORAGE", 0.0), ("LOAD_SUPPORT", -0.5)]
    )
    def test_reported_mode_matches_the_last_command(
        self, intent: str, action_kwh: float
    ) -> None:
        bsm, controller = _make_vpp_bsm(inhibit_active=False)
        store_plan_period(bsm, PERIOD, intent, action_kwh)
        bsm._apply_period_schedule(PERIOD)
        assert bsm.commanded_mode_fields()["vpp_remote_control"] is False

        controller.inhibit_active = True
        bsm.reconcile_current_period(ApplyTrigger.MINUTE_TICK)
        command = controller.calls["growatt_vpp_periods"][-1]
        assert command["remote_control_enabled"] is True
        assert bsm.commanded_mode_fields() == {
            "vpp_power_pct": command["power_pct"],
            "vpp_remote_control": True,
        }

        controller.inhibit_active = False
        bsm.reconcile_current_period(ApplyTrigger.MINUTE_TICK)
        assert bsm.commanded_mode_fields()["vpp_remote_control"] is False

    def test_nothing_is_reported_before_the_first_command(self) -> None:
        bsm, _ = _make_vpp_bsm()
        assert bsm.commanded_mode_fields() == {}
