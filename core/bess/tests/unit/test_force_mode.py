"""User force mode: an override of the plan, held until cleared.

The optimizer keeps planning; only the command follows the override. Outcomes
are asserted through the Growatt MIN execution model
(`core/bess/simulation/inverter_simulator.py`) wherever it can see the
behaviour. The write-path gates in `BatterySystemManager._apply_period_schedule`
read the plan's own verdicts, which no execution model sees, so those tests
assert the command that lands on the inverter instead -- the same stance as
`test_vpp_idle_gate_release.py`.
"""

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

import pytest
from apscheduler.schedulers.background import BackgroundScheduler

from core.bess import time_utils
from core.bess.battery_system_manager import BatterySystemManager
from core.bess.dp_schedule import DPSchedule
from core.bess.exceptions import SystemConfigurationError
from core.bess.execution_model import PlatformCapabilities
from core.bess.force_mode import FORCE_MODES, apply_force_mode
from core.bess.models import (
    DecisionData,
    EconomicData,
    EnergyData,
    OptimizationResult,
    PeriodData,
)
from core.bess.period_target import ApplyTrigger
from core.bess.price_manager import MockSource
from core.bess.schedule_store import ScheduleStore
from core.bess.settings import BatterySettings, HomeSettings
from core.bess.simulation.inverter_simulator import (
    ControlCommand,
    SimulationResult,
    derive_control_command,
    simulate,
)
from core.bess.solax_modbus_growatt_controller import (
    SolaxModbusGrowattController,
    SolaxModbusGrowattSphController,
)
from core.bess.tests.conftest import MockHomeAssistantController
from core.bess.tests.helpers import at_period, make_battery_settings

PERIODS = 96
DT = 24.0 / PERIODS


def _plan(intent: str, action_kwh: float, periods: int = PERIODS) -> DPSchedule:
    return DPSchedule(
        actions=[action_kwh] * periods,
        state_of_energy=[10.0] * periods,
        prices=[1.0] * periods,
        original_dp_results={"strategic_intent": [intent] * periods},
    )


# A 16 A single-phase fuse: 3.68 kW, under the test battery's 10 kW.
FUSE_KWH = 16 * 230 / 1000 * DT


def _fused_home(fuse_limits_export: bool = False) -> HomeSettings:
    return HomeSettings(
        max_fuse_current=16,
        voltage=230,
        safety_margin=1.0,
        phase_count=1,
        power_monitoring_enabled=True,
        fuse_limits_export=fuse_limits_export,
    )


def _force(
    plan: DPSchedule,
    mode: str,
    settings: BatterySettings,
    home_settings: HomeSettings | None = None,
    from_period: int = 0,
    home: float = 0.0,
    solar: float = 0.0,
    capabilities: PlatformCapabilities | None = None,
) -> DPSchedule:
    """Force ``mode`` against a flat load and solar forecast; by default the
    fuse caps nothing (fuse protection off)."""
    n = len(plan.actions)
    return apply_force_mode(
        plan,
        mode,
        from_period,
        settings,
        home_settings if home_settings is not None else HomeSettings(),
        capabilities if capabilities is not None else PlatformCapabilities(),
        home_consumption=[home] * n,
        solar_production=[solar] * n,
    )


def _commands(schedule: DPSchedule, settings: BatterySettings) -> list[ControlCommand]:
    dt = 24.0 / len(schedule.actions)
    return [
        derive_control_command(intent, action / dt, settings)
        for intent, action in zip(
            schedule.strategic_intents, schedule.actions, strict=True
        )
    ]


def _run(
    schedule: DPSchedule,
    settings: BatterySettings,
    solar: float,
    home: float,
    soe: float,
) -> SimulationResult:
    n = len(schedule.actions)
    return simulate(
        _commands(schedule, settings),
        solar_production=[solar] * n,
        home_consumption=[home] * n,
        buy_price=[1.0] * n,
        sell_price=[0.5] * n,
        initial_soe=soe,
        settings=settings,
        dt=24.0 / n,
    )


class TestForcedSchedule:
    def test_periods_before_the_override_keep_the_plan(self) -> None:
        settings = make_battery_settings()
        plan = _plan("GRID_CHARGING", 1.0)

        forced = _force(plan, "BATTERY_EXPORT", settings, from_period=40)

        assert forced.strategic_intents[:40] == ["GRID_CHARGING"] * 40
        assert forced.actions[:40] == [1.0] * 40
        assert forced.strategic_intents[40:] == ["BATTERY_EXPORT"] * 56
        assert forced.forced_from_period == 40

    def test_the_plan_itself_is_not_changed(self) -> None:
        settings = make_battery_settings()
        plan = _plan("IDLE", 0.0)

        _force(plan, "BATTERY_EXPORT", settings)

        assert plan.strategic_intents == ["IDLE"] * PERIODS
        assert plan.forced_from_period is None

    def test_unknown_mode_is_rejected(self) -> None:
        with pytest.raises(ValueError):
            _force(_plan("IDLE", 0.0), "SOLAR_EXPORT", make_battery_settings())


class TestForcedOutcomes:
    """What the battery does under each forced mode, against a plan that would
    have done something else."""

    def test_forced_export_discharges_to_the_grid_at_full_power(self) -> None:
        settings = make_battery_settings()
        forced = _force(_plan("IDLE", 0.0), "BATTERY_EXPORT", settings)

        first = _run(forced, settings, solar=0.0, home=0.0, soe=18.0).period_data[0]

        assert first.energy.battery_discharged == pytest.approx(
            settings.max_discharge_power_kw * DT, rel=0.01
        )
        assert first.energy.grid_exported > 0.9 * settings.max_discharge_power_kw * DT

    def test_forced_grid_charge_charges_at_full_power(self) -> None:
        settings = make_battery_settings()
        forced = _force(_plan("IDLE", 0.0), "GRID_CHARGING", settings)

        first = _run(forced, settings, solar=0.0, home=0.0, soe=5.0).period_data[0]

        assert first.energy.grid_imported == pytest.approx(
            settings.max_charge_power_kw * DT, rel=0.01
        )

    def test_forced_solar_storage_never_discharges_into_the_load(self) -> None:
        settings = make_battery_settings()
        plan = _plan("LOAD_SUPPORT", -0.5)
        # The plan itself would cover the house from the battery.
        planned = _run(plan, settings, solar=0.0, home=0.5, soe=15.0).period_data
        assert planned[0].energy.battery_discharged > 0

        forced = _force(plan, "SOLAR_STORAGE", settings)
        realized = _run(forced, settings, solar=0.0, home=0.5, soe=15.0).period_data

        assert all(p.energy.battery_discharged == 0 for p in realized)

    def test_forced_load_support_covers_the_house_without_exporting(self) -> None:
        settings = make_battery_settings()
        forced = _force(_plan("IDLE", 0.0), "LOAD_SUPPORT", settings)

        first = _run(forced, settings, solar=0.0, home=0.3, soe=15.0).period_data[0]

        assert first.energy.grid_imported == pytest.approx(0.0, abs=1e-9)
        assert first.energy.grid_exported == pytest.approx(0.0, abs=1e-9)

    def test_forced_grid_charge_keeps_import_under_the_fuse(self) -> None:
        """Without a real-time guard (SolaX VPP, say) the command alone must keep
        load plus charging under the fuse.

        Asserted on the command: the execution model charges at the full rate
        whenever it charges, throttled only by an import cap it is handed, so
        it cannot show what a partial charge rate delivers."""
        settings = make_battery_settings()
        forced = _force(
            _plan("IDLE", 0.0), "GRID_CHARGING", settings, _fused_home(), home=0.5
        )

        charge_pct = _commands(forced, settings)[0].charge_rate_pct
        grid_import = 0.5 + settings.max_charge_power_kw * charge_pct / 100 * DT

        step = settings.max_charge_power_kw / 100 * DT
        assert FUSE_KWH - step < grid_import <= FUSE_KWH

    def test_forced_grid_charge_keeps_under_the_fuse_on_growatt_gen3(self) -> None:
        """GEN3 applies the charge percentage to the inverter's rating (#976), so
        that is the step the capped charge must be floored onto: floored onto
        the battery's own, the write rounds it up past the fuse.

        Asserted on the command, for the same reason as the test above."""
        rated_kw = 10.0
        settings = make_battery_settings(
            max_charge_power_kw=6.4,
            max_discharge_power_kw=6.4,
            inverter_rated_power_kw=rated_kw,
        )
        controller = SolaxModbusGrowattSphController(settings)
        forced = _force(
            _plan("IDLE", 0.0),
            "GRID_CHARGING",
            settings,
            _fused_home(),
            capabilities=PlatformCapabilities.from_controller(controller, settings),
        )

        charge_pct = controller.compute_charge_rate(
            "GRID_CHARGING",
            controller.INTENT_TO_CONTROL["GRID_CHARGING"],
            forced.actions[0] / DT,
        )
        grid_import = rated_kw * charge_pct / 100 * DT

        step = rated_kw / 100 * DT
        assert FUSE_KWH - step < grid_import <= FUSE_KWH

    def test_forced_grid_charge_stops_when_the_load_leaves_no_fuse_room(self) -> None:
        """Too little room for one charge step: the import is the house's own."""
        settings = make_battery_settings()
        home = FUSE_KWH - settings.max_charge_power_kw / 100 * DT / 2
        forced = _force(
            _plan("IDLE", 0.0), "GRID_CHARGING", settings, _fused_home(), home=home
        )

        result = _run(forced, settings, solar=0.0, home=home, soe=10.0)

        assert not any(command.grid_charge for command in _commands(forced, settings))
        assert max(p.energy.grid_imported for p in result.period_data) == pytest.approx(
            home
        )

    @pytest.mark.parametrize("periods", [92, 96, 100])
    def test_no_fuse_room_is_the_same_on_dst_days(self, periods: int) -> None:
        """The slot schedule must agree with the period write, which always
        works on a real quarter-hour."""
        forced = _force(
            _plan("IDLE", 0.0, periods),
            "GRID_CHARGING",
            make_battery_settings(),
            _fused_home(),
            home=FUSE_KWH,
        )

        assert set(forced.strategic_intents) == {"SOLAR_STORAGE"}

    def test_forced_export_keeps_export_under_the_fuse_when_opted_in(self) -> None:
        settings = make_battery_settings()
        forced = _force(
            _plan("IDLE", 0.0),
            "BATTERY_EXPORT",
            settings,
            _fused_home(fuse_limits_export=True),
            solar=0.3,
        )

        first = _run(forced, settings, solar=0.3, home=0.0, soe=18.0).period_data[0]

        step = settings.max_discharge_power_kw / 100 * DT
        assert FUSE_KWH - step < first.energy.grid_exported <= FUSE_KWH

    def test_forced_export_is_not_capped_unless_opted_in(self) -> None:
        settings = make_battery_settings()
        forced = _force(_plan("IDLE", 0.0), "BATTERY_EXPORT", settings, _fused_home())

        first = _run(forced, settings, solar=0.0, home=0.0, soe=18.0).period_data[0]

        assert first.energy.battery_discharged == pytest.approx(
            settings.max_discharge_power_kw * DT, rel=0.01
        )

    @pytest.mark.parametrize("periods", [92, 100])
    def test_full_power_holds_on_dst_days(self, periods: int) -> None:
        """A 23- or 25-hour day still commands the full rate: the forced action
        uses the same period length every reader of the schedule converts with."""
        settings = make_battery_settings()
        forced = _force(_plan("IDLE", 0.0, periods), "BATTERY_EXPORT", settings)

        command = _commands(forced, settings)[0]

        assert command.discharge_rate_pct == 100


PERIOD = 40


def _make_bsm(
    platform: str = "growatt_server_min",
) -> tuple[BatterySystemManager, MockHomeAssistantController]:
    controller = MockHomeAssistantController()
    controller.settings["battery_soc"] = 60.0
    bsm = BatterySystemManager(
        controller=controller,
        price_source=MockSource([2.0] * PERIODS),
        addon_options={"inverter": {"platform": platform}},
    )
    return bsm, controller


def _command_plan(bsm: BatterySystemManager, intent: str) -> None:
    inverter_controller = bsm._inverter_controller
    assert inverter_controller is not None
    inverter_controller.strategic_intents = [intent] * PERIODS
    inverter_controller.current_schedule = cast(
        DPSchedule,
        SimpleNamespace(forced_from_period=None, actions=[1.0] * PERIODS),
    )


def _store_plan_period(
    bsm: BatterySystemManager,
    intent: str,
    discharge_allowed: bool,
    grid_exported: float = 0.0,
    sell_price: float = 0.5,
    home: float = 0.0,
) -> None:
    energy = EnergyData(
        solar_production=grid_exported,
        home_consumption=home,
        battery_charged=0.0,
        battery_discharged=0.0,
        grid_imported=0.0,
        grid_exported=grid_exported,
        battery_soe_start=10.0,
        battery_soe_end=10.0,
    )
    period_data = PeriodData(
        period=PERIOD,
        energy=energy,
        timestamp=time_utils.period_index_to_timestamp(PERIOD),
        economic=EconomicData(sell_price=sell_price),
        decision=DecisionData(
            strategic_intent=intent, intra_period_discharge_allowed=discharge_allowed
        ),
    )
    result = OptimizationResult(input_data={}, period_data=[period_data])
    bsm.schedule_store.store_schedule(result, optimization_period=PERIOD)


class TestWritePathFollowsTheOverride:
    """Force mode is an input to the period reconcile (#952 spec §6.7): it
    supplies the intent and power, and the plan-derived gates are skipped."""

    def test_forced_solar_storage_ignores_the_plans_open_discharge_verdict(
        self,
    ) -> None:
        """The plan's verdict would lift the ceiling to 100% (the unforced case
        in test_solar_storage_discharge_gate.py); a forced SOLAR_STORAGE must
        not discharge."""
        bsm, controller = _make_bsm()
        bsm.set_force_mode("SOLAR_STORAGE")
        _store_plan_period(bsm, "SOLAR_STORAGE", discharge_allowed=True)

        bsm._apply_period_schedule(PERIOD)

        assert controller.calls["discharge_rate"][-1] == 0

    def test_forced_export_writes_the_full_rate(self) -> None:
        bsm, controller = _make_bsm()
        bsm.set_force_mode("BATTERY_EXPORT")
        _store_plan_period(bsm, "IDLE", discharge_allowed=False)

        bsm._apply_period_schedule(PERIOD)

        assert controller.calls["discharge_rate"][-1] == 100

    def test_forced_export_is_held_under_the_fuse_when_opted_in(self) -> None:
        """The write path derives the forced power from the period's own plan
        row, under the same fuse cap as the forced schedule."""
        bsm, controller = _make_bsm()
        bsm.home_settings = _fused_home(fuse_limits_export=True)
        bsm.set_force_mode("BATTERY_EXPORT")
        _store_plan_period(bsm, "IDLE", discharge_allowed=False)

        bsm._apply_period_schedule(PERIOD)

        max_kw = bsm.battery_settings.max_discharge_power_kw
        commanded_kw = controller.calls["discharge_rate"][-1] / 100 * max_kw
        fuse_kw = FUSE_KWH / DT
        assert fuse_kw - max_kw / 100 < commanded_kw <= fuse_kw

    @pytest.mark.parametrize("load_over_fuse", [1.0, 1.5])
    @pytest.mark.parametrize(
        "platform",
        ["growatt_server_min", "solax_modbus_growatt_sph", "solax_modbus_native"],
    )
    def test_forced_grid_charge_with_no_fuse_room_charges_nothing(
        self, platform: str, load_over_fuse: float
    ) -> None:
        """A zero-power grid charge has no rate of its own, so it would be
        written as full power on top of a load already at the fuse."""
        bsm, controller = _make_bsm(platform)
        bsm.battery_settings.inverter_rated_power_kw = 10.0  # GEN3 needs it (#976)
        bsm.home_settings = _fused_home()
        bsm.set_force_mode("GRID_CHARGING")
        _store_plan_period(
            bsm, "IDLE", discharge_allowed=False, home=FUSE_KWH * load_over_fuse
        )

        bsm._apply_period_schedule(PERIOD)

        assert True not in controller.calls["grid_charge"]
        assert not [w for w in controller.calls["vpp_calls"] if w > 0]
        assert not [
            c for c in controller.calls["growatt_vpp_periods"] if c["power_pct"] > 0
        ]
        assert bsm._commanded_intent_for_period(PERIOD) == "SOLAR_STORAGE"

    def test_forced_grid_charge_sets_the_charge_rate(self) -> None:
        """The minute charge-power adjustment follows the forced command too,
        not the plan row's charge rate."""
        bsm, controller = _make_bsm()
        bsm.set_force_mode("GRID_CHARGING")
        # A planned export writes a 0% charge rate.
        _store_plan_period(bsm, "BATTERY_EXPORT", discharge_allowed=False)

        with at_period(PERIOD):
            bsm._apply_period_schedule(PERIOD)

        assert controller.calls["grid_charge"][-1] is True
        assert controller.calls["charge_rate"][-1] == 100

    def test_forced_export_is_not_curtailed_by_the_plans_export_verdict(self) -> None:
        bsm, controller = _make_bsm()
        bsm._inverter_controller = SolaxModbusGrowattController(
            bsm.battery_settings, control_mode="tou"
        )
        bsm.battery_settings.export_curtailment_enabled = True
        bsm.battery_settings.export_curtailment_price_floor = 0.0
        bsm.set_force_mode("BATTERY_EXPORT")
        # The unforced plan exports at a negative price -> it would curtail.
        _store_plan_period(
            bsm, "SOLAR_STORAGE", False, grid_exported=0.5, sell_price=-0.01
        )

        bsm._apply_period_schedule(PERIOD)

        assert True not in controller.calls["growatt_export_limit"]

    def test_forced_export_releases_a_curtailment_left_on_from_the_plan(self) -> None:
        bsm, controller = _make_bsm()
        bsm._inverter_controller = SolaxModbusGrowattController(
            bsm.battery_settings, control_mode="tou"
        )
        bsm.battery_settings.export_curtailment_enabled = True
        bsm._export_limit_curtailed = True
        bsm.set_force_mode("BATTERY_EXPORT")
        _store_plan_period(bsm, "SOLAR_STORAGE", discharge_allowed=False)

        bsm._apply_period_schedule(PERIOD)

        assert controller.calls["growatt_export_limit"] == [False]

    def test_forced_idle_holds_on_vpp_although_the_plan_would_release(self) -> None:
        """On Growatt VPP a planned IDLE whose verdict is open releases control
        (#786); a forced IDLE is a hold the user asked for."""
        controller = MockHomeAssistantController()
        controller.settings["battery_soc"] = 60.0
        bsm = BatterySystemManager(
            controller=controller,
            price_source=MockSource([2.2] * PERIODS),
            addon_options={
                "inverter": {
                    "platform": "solax_modbus_growatt_min",
                    "control_mode": "vpp",
                }
            },
        )
        bsm.set_force_mode("IDLE")
        _store_plan_period(bsm, "IDLE", discharge_allowed=True)

        bsm._apply_period_schedule(PERIOD)

        command = controller.calls["growatt_vpp_periods"][-1]
        assert command["remote_control_enabled"] is True
        assert command["power_pct"] == 1

    def test_the_discharge_inhibit_still_applies_to_a_forced_export(self) -> None:
        bsm, controller = _make_bsm()
        controller.get_discharge_inhibit_active = lambda: True  # type: ignore[method-assign]
        bsm.set_force_mode("BATTERY_EXPORT")
        _store_plan_period(bsm, "IDLE", discharge_allowed=False)

        bsm._apply_period_schedule(PERIOD)

        assert controller.calls["discharge_rate"][-1] == 0

    def test_setting_and_clearing_take_effect_without_a_replan(self) -> None:
        """A set or clear reconciles the current period itself, so it reaches
        the inverter even when the replan behind it writes nothing."""
        bsm, controller = _make_bsm()
        _store_plan_period(bsm, "IDLE", discharge_allowed=False)
        with at_period(PERIOD):
            bsm._apply_period_schedule(PERIOD)

            bsm.set_force_mode("BATTERY_EXPORT")
            bsm.reconcile_current_period(ApplyTrigger.FORCE_MODE)
            forced_rate = controller.calls["discharge_rate"][-1]
            bsm.set_force_mode(None)
            bsm.reconcile_current_period(ApplyTrigger.FORCE_MODE)

        assert forced_rate == 100
        assert controller.calls["discharge_rate"][-1] == 0

    def test_history_records_the_forced_intent(self) -> None:
        bsm, _ = _make_bsm()
        bsm.set_force_mode("SOLAR_STORAGE")
        _store_plan_period(bsm, "GRID_CHARGING", discharge_allowed=False)

        bsm._apply_period_schedule(PERIOD)

        assert bsm._commanded_intent_for_period(PERIOD) == "SOLAR_STORAGE"

    def test_an_unforced_period_records_the_planned_intent(self) -> None:
        bsm, _ = _make_bsm()
        _command_plan(bsm, "GRID_CHARGING")
        _store_plan_period(bsm, "GRID_CHARGING", discharge_allowed=False)

        bsm._apply_period_schedule(PERIOD)

        assert bsm._commanded_intent_for_period(PERIOD) == "GRID_CHARGING"

    def test_clearing_mid_period_records_the_planned_intent(self) -> None:
        """The period is re-applied from the plan once cleared; history and the
        GRID_CHARGING cost-basis split must follow that, not the earlier
        forced command."""
        bsm, _ = _make_bsm()
        _command_plan(bsm, "GRID_CHARGING")
        bsm.set_force_mode("SOLAR_STORAGE")
        _store_plan_period(bsm, "GRID_CHARGING", discharge_allowed=False)
        bsm._apply_period_schedule(PERIOD)

        bsm.set_force_mode(None)
        bsm._apply_period_schedule(PERIOD)

        assert bsm._commanded_intent_for_period(PERIOD) == "GRID_CHARGING"

    def test_a_forced_write_that_failed_is_not_recorded_as_commanded(
        self,
    ) -> None:
        """History and the GRID_CHARGING cost-basis split must follow what the
        inverter ran: a forced command that never landed is not it."""
        bsm, controller = _make_bsm()
        _command_plan(bsm, "IDLE")
        bsm.set_force_mode("BATTERY_EXPORT")
        _store_plan_period(bsm, "IDLE", discharge_allowed=False)

        def unreachable(rate: int) -> None:
            raise ConnectionError("inverter unreachable")

        controller.set_discharging_power_rate = unreachable  # type: ignore[method-assign]
        bsm._apply_period_schedule(PERIOD)

        assert bsm._commanded_intent_for_period(PERIOD) == "IDLE"

    def test_history_keeps_the_forced_intent_across_a_restart(
        self, tmp_path: Path
    ) -> None:
        """After a restart the backfill re-records today's earlier periods; a
        forced one must still read as the forced intent, not the plan's."""
        intents_file = tmp_path / "strategic_intents.json"
        bsm, _ = _make_bsm()
        bsm.schedule_store = ScheduleStore(persist_path=intents_file)
        bsm.set_force_mode("GRID_CHARGING")
        _store_plan_period(bsm, "IDLE", discharge_allowed=False)
        bsm._apply_period_schedule(PERIOD)

        restarted, _ = _make_bsm()
        restarted.schedule_store = ScheduleStore(persist_path=intents_file)

        assert restarted._commanded_intent_for_period(PERIOD) == "GRID_CHARGING"

    def test_displayed_power_follows_what_each_period_was_commanded(self) -> None:
        """A forced period keeps its power after it has passed and the mode is
        cleared; one that ran the plan before the force has none."""
        bsm, _ = _make_bsm()

        def row(period: int) -> PeriodData:
            return PeriodData(
                period=period,
                energy=EnergyData(
                    solar_production=0.0,
                    home_consumption=0.0,
                    battery_charged=0.0,
                    battery_discharged=0.0,
                    grid_imported=0.0,
                    grid_exported=0.0,
                    battery_soe_start=10.0,
                    battery_soe_end=10.0,
                ),
                timestamp=time_utils.period_index_to_timestamp(period),
            )

        _store_plan_period(bsm, "IDLE", discharge_allowed=False)
        full_kwh = bsm.battery_settings.max_charge_power_kw * DT
        with at_period(PERIOD):
            bsm.set_force_mode("GRID_CHARGING")
            bsm._apply_period_schedule(PERIOD)
            assert bsm.forced_action_kwh(row(PERIOD - 1)) is None
            assert bsm.forced_action_kwh(row(PERIOD + 1)) == pytest.approx(full_kwh)
        with at_period(PERIOD + 1):
            bsm.set_force_mode(None)
            assert bsm.forced_action_kwh(row(PERIOD)) == pytest.approx(full_kwh)
            assert bsm.forced_action_kwh(row(PERIOD + 1)) is None

    def test_the_repeated_dst_hour_keeps_one_forced_intent_per_quarter(
        self, tmp_path: Path
    ) -> None:
        """02:00 happens twice on the autumn clock change; only the second one
        was forced."""
        tz = time_utils.TIMEZONE
        first = datetime(2026, 10, 25, 2, 0, tzinfo=tz)
        second = first.replace(fold=1)
        path = tmp_path / "strategic_intents.json"
        with patch.object(time_utils, "today", return_value=first.date()):
            store = ScheduleStore(persist_path=path)
            store.store_schedule(
                OptimizationResult(input_data={}, period_data=[]),
                optimization_period=0,
            )
            store.set_forced_intent(second, "GRID_CHARGING")
            restarted = ScheduleStore(persist_path=path)

        for each in (store, restarted):
            assert each.get_forced_intent(first) is None
            assert each.get_forced_intent(second) == "GRID_CHARGING"

    def test_a_retry_after_a_clear_writes_the_plan_not_the_forced_command(
        self,
    ) -> None:
        """A forced export whose write failed leaves retries pending. The
        clear's replan may write nothing (no prices, an unreadable SoC); a
        retry then re-derives the period, so it sends the plan, never the
        export it was queued under."""
        bsm, controller = _make_bsm()
        scheduler = BackgroundScheduler()  # never started: jobs are run by hand
        bsm.set_scheduler(scheduler)
        _store_plan_period(bsm, "IDLE", discharge_allowed=False)
        write_rate = controller.set_discharging_power_rate

        def unreachable(rate: int) -> None:
            raise ConnectionError("inverter unreachable")

        with at_period(PERIOD):
            bsm.set_force_mode("BATTERY_EXPORT")
            controller.set_discharging_power_rate = unreachable  # type: ignore[method-assign]
            bsm._apply_period_schedule(PERIOD)
            controller.set_discharging_power_rate = write_rate  # type: ignore[method-assign]
            pending_retries = scheduler.get_jobs()
            assert pending_retries
            writes_before_clear = len(controller.calls["discharge_rate"])

            bsm.set_force_mode(None)
            for job in pending_retries:
                job.func()

        after_clear = controller.calls["discharge_rate"][writes_before_clear:]
        assert after_clear
        assert 100 not in after_clear


class TestForceModeLifecycle:
    def test_unsupported_mode_is_rejected(self) -> None:
        bsm, _ = _make_bsm("solax_modbus_native")

        with pytest.raises(SystemConfigurationError):
            bsm.set_force_mode("LOAD_SUPPORT")
        assert bsm.force_mode is None

    @pytest.mark.parametrize(
        ("platform", "missing"),
        [
            ("growatt_server_min", set()),
            ("growatt_server_sph", set()),
            ("solax_modbus_growatt_min", set()),
            # Its export slot is the load-support slot (#925).
            ("huawei_solar_luna2000", {"BATTERY_EXPORT"}),
            # Its LOAD_SUPPORT rate is a forced power, not a ceiling; its IDLE
            # is self-use, which holds nothing.
            ("solax_modbus_native", {"LOAD_SUPPORT", "IDLE"}),
            # Export slots and holds are built from the plan's period_data.
            ("solis_modbus", {"BATTERY_EXPORT", "IDLE"}),
        ],
    )
    def test_supported_modes_per_platform(
        self, platform: str, missing: set[str]
    ) -> None:
        bsm, _ = _make_bsm(platform)

        assert bsm.supported_force_modes == FORCE_MODES - missing

    def test_switching_to_a_platform_that_cannot_run_the_mode_drops_it_visibly(
        self,
    ) -> None:
        bsm, _ = _make_bsm("growatt_server_min")
        bsm.set_force_mode("LOAD_SUPPORT")

        bsm.switch_inverter_platform("solax_modbus_native")

        assert bsm.force_mode is None
        assert any(f.category == "force_mode" for f in bsm.get_runtime_failures())

    def test_clearing_returns_to_the_plan(self) -> None:
        bsm, _ = _make_bsm()
        bsm.set_force_mode("BATTERY_EXPORT")

        bsm.set_force_mode(None)

        assert bsm.force_mode is None
