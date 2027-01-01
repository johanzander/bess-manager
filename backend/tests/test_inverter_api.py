"""Tests for /api/growatt/inverter_status and /api/growatt/detailed_schedule.

These endpoints form the contract between the backend controller state and
the frontend InverterStatusDashboard component. Missing or wrong fields here
produce broken UI (wrong platform badge, "Segment #undefined" labels).
"""

import sys
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
from api import router
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.bess import time_utils
from core.bess.models import DecisionData, EnergyData, OptimizationResult, PeriodData
from core.bess.schedule_store import StoredSchedule
from core.bess.settings_store import VALID_PLATFORMS

_test_app = FastAPI()
_test_app.include_router(router)
_client = TestClient(_test_app, raise_server_exceptions=False)


def _make_controller(platform: str) -> MagicMock:
    """Return a bess_controller mock wired for the given inverter platform."""
    ctrl = MagicMock()
    ctrl.system.inverter_platform = platform
    ctrl.system.battery_settings.total_capacity = 30.0
    ctrl.system.battery_settings.max_soc = 95
    ctrl.system.battery_settings.min_soc = 10
    ctrl.system._controller.get_battery_soc.return_value = 75
    ctrl.system._controller.grid_charge_enabled.return_value = False
    ctrl.system._controller.get_discharging_power_rate.return_value = 100
    ctrl.system._controller.get_battery_charge_power.return_value = 0.0
    ctrl.system._controller.get_battery_discharge_power.return_value = 0.0

    sm = ctrl.system._inverter_controller
    # Default CONTROL_MODEL to a real classification string, not an
    # unconfigured MagicMock attribute (which isn't JSON-serializable and
    # would 500 every test hitting /api/inverter/status|schedule).
    sm.CONTROL_MODEL = "tou_register"
    sm.strategic_intents = ["IDLE"] * 96
    ctrl.system.forced_action_kwh.return_value = None
    sm.get_period_settings.return_value = {
        "batt_mode": "load_first",
        "strategic_intent": "IDLE",
        "grid_charge": False,
        "discharge_rate": 100,
    }
    sm.get_all_tou_segments.return_value = [
        {
            "segment_id": 1,
            "start_time": "02:00",
            "end_time": "05:59",
            "batt_mode": "battery_first",
            "enabled": True,
            "is_default": False,
            "strategic_intent": "GRID_CHARGING",
        }
    ]
    sm.get_strategic_intent_summary.return_value = {}
    sm._get_intent_description.return_value = ""
    sm.get_detailed_period_groups.return_value = []
    ctrl.system.price_manager.get_today_prices.return_value = [1.0] * 24
    ctrl.system.schedule_store.get_latest_schedule.return_value = None
    ctrl.system.historical_store.get_period.return_value = None
    return ctrl


# ===========================================================================
# GET /api/growatt/inverter_status
# ===========================================================================


@pytest.mark.parametrize("platform", VALID_PLATFORMS)
class TestInverterStatus:
    """inverterPlatform in the response must be the exact configured platform string."""

    def test_returns_200(self, platform):
        ctrl = _make_controller(platform)
        sys.modules["app"].bess_controller = ctrl
        resp = _client.get("/api/growatt/inverter_status")
        assert resp.status_code == 200

    def test_inverter_platform_is_exact_valid_platform_string(self, platform):
        ctrl = _make_controller(platform)
        sys.modules["app"].bess_controller = ctrl
        resp = _client.get("/api/growatt/inverter_status")
        assert resp.json()["inverterPlatform"] == platform


class TestInverterStatusControlModel:
    """controlModel must echo the schedule manager's CONTROL_MODEL classification
    ("tou_register" | "vpp_power" | "period_list") so the frontend can branch
    display logic instead of inferring TOU-vs-not from the platform string
    (issue #415)."""

    def test_control_model_is_passed_through(self):
        ctrl = _make_controller("growatt_server_sph")
        ctrl.system._inverter_controller.CONTROL_MODEL = "vpp_power"
        sys.modules["app"].bess_controller = ctrl
        resp = _client.get("/api/growatt/inverter_status")
        assert resp.status_code == 200
        assert resp.json()["controlModel"] == "vpp_power"


class TestInverterStatusUnavailableBatterySoc:
    """battery_soc sensor going 'unavailable' must not surface as an opaque
    TypeError from dividing None by a float."""

    def test_returns_clear_error(self):
        ctrl = _make_controller("growatt_server_min")
        ctrl.system._controller.get_battery_soc.return_value = None
        sys.modules["app"].bess_controller = ctrl

        resp = _client.get("/api/growatt/inverter_status")

        assert resp.status_code == 500
        detail = resp.json()["detail"]
        assert "NoneType" not in detail
        assert "battery_soc" in detail.lower() or "battery soc" in detail.lower()


class TestInverterStatusChargePowerRate:
    """chargePowerRate must be a live sensor read, not the config default (issue #271)."""

    def test_charge_power_rate_reflects_live_controller_value(self):
        ctrl = _make_controller("growatt_server_sph")
        # 40 is BATTERY_DEFAULT_CHARGING_POWER_RATE - use a different value to
        # prove this isn't falling back to the config default.
        ctrl.system._controller.get_charging_power_rate.return_value = 100
        sys.modules["app"].bess_controller = ctrl
        resp = _client.get("/api/growatt/inverter_status")
        assert resp.status_code == 200
        assert resp.json()["chargePowerRate"] == 100


class TestInverterStatusGridChargeEntityAbsent:
    """A platform with no grid-charge entity (Solis, Growatt SPH, SolaX
    native) must not log a missing-entity warning on every status poll
    (issue #885). Uses a real HomeAssistantAPIController so the warning
    under test is the one the production read path emits."""

    @staticmethod
    def _ha_controller(sensors: dict[str, str], states: dict[str, str]) -> Any:
        from core.bess.ha_api_controller import HomeAssistantAPIController
        from core.bess.settings_store import SettingsStore

        store = SettingsStore()
        store.data["sensors"] = dict(sensors)
        ha: Any = HomeAssistantAPIController(
            ha_url="http://ha.local:8123", token="t", settings_store=store
        )

        def fake_request(method: str, path: str, **kwargs: Any) -> Any:
            entity_id = path.rsplit("/", 1)[-1]
            return {"state": states[entity_id]} if entity_id in states else None

        ha._api_request = fake_request
        return ha

    @staticmethod
    def _status(ha: Any, control_model: str) -> Any:
        ctrl = _make_controller("solis_modbus")
        ctrl.system._controller = ha
        ctrl.system._inverter_controller.CONTROL_MODEL = control_model
        app_module: Any = sys.modules["app"]
        app_module.bess_controller = ctrl
        return _client.get("/api/inverter/status")

    def test_no_warning_when_platform_has_no_grid_charge_entity(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        ha = self._ha_controller(
            {"battery_soc": "sensor.battery_soc"}, {"sensor.battery_soc": "60"}
        )
        with caplog.at_level("WARNING"):
            resp = self._status(ha, "period_list")
        assert resp.status_code == 200
        assert resp.json()["gridChargeEnabled"] is None
        assert not [r for r in caplog.records if r.levelname == "WARNING"]

    def test_configured_grid_charge_entity_is_still_read(self) -> None:
        # Huawei is period_list yet has a grid-charge entity -- the gate is
        # the entity, not the control model.
        ha = self._ha_controller(
            {
                "battery_soc": "sensor.battery_soc",
                "grid_charge": "switch.storage_charge_from_grid_function",
            },
            {
                "sensor.battery_soc": "60",
                "switch.storage_charge_from_grid_function": "on",
            },
        )
        resp = self._status(ha, "period_list")
        assert resp.status_code == 200
        assert resp.json()["gridChargeEnabled"] is True


# ===========================================================================
# GET /api/growatt/detailed_schedule
# ===========================================================================


class TestDetailedSchedule:
    """touIntervals contract: every item must carry segmentId and isDefault."""

    def test_returns_200(self):
        ctrl = _make_controller("growatt_server_sph")
        sys.modules["app"].bess_controller = ctrl
        resp = _client.get("/api/growatt/detailed_schedule")
        assert resp.status_code == 200

    def test_inverter_platform_present(self):
        ctrl = _make_controller("growatt_server_sph")
        sys.modules["app"].bess_controller = ctrl
        resp = _client.get("/api/growatt/detailed_schedule")
        assert resp.json()["inverterPlatform"] == "growatt_server_sph"

    def test_control_model_present(self):
        ctrl = _make_controller("growatt_server_sph")
        ctrl.system._inverter_controller.CONTROL_MODEL = "vpp_power"
        sys.modules["app"].bess_controller = ctrl
        resp = _client.get("/api/growatt/detailed_schedule")
        assert resp.json()["controlModel"] == "vpp_power"

    def test_tou_intervals_have_segment_id(self):
        ctrl = _make_controller("growatt_server_sph")
        sys.modules["app"].bess_controller = ctrl
        resp = _client.get("/api/growatt/detailed_schedule")
        intervals = resp.json()["touIntervals"]
        assert len(intervals) > 0
        for interval in intervals:
            assert "segmentId" in interval, f"segmentId missing from {interval}"
            assert isinstance(interval["segmentId"], int)
            assert interval["segmentId"] >= 1

    def test_tou_intervals_have_is_default(self):
        ctrl = _make_controller("growatt_server_sph")
        sys.modules["app"].bess_controller = ctrl
        resp = _client.get("/api/growatt/detailed_schedule")
        intervals = resp.json()["touIntervals"]
        for interval in intervals:
            assert "isDefault" in interval, f"isDefault missing from {interval}"
            assert isinstance(interval["isDefault"], bool)

    def test_active_intervals_are_not_default(self):
        ctrl = _make_controller("growatt_server_sph")
        sys.modules["app"].bess_controller = ctrl
        resp = _client.get("/api/growatt/detailed_schedule")
        intervals = resp.json()["touIntervals"]
        for interval in intervals:
            if interval.get("enabled"):
                assert interval["isDefault"] is False


class TestScheduleDataChargeRate:
    """chargePowerRate in schedule_data must reflect charge_rate from get_period_settings."""

    def test_charge_power_rate_reflects_period_settings(self):
        ctrl = _make_controller("growatt_server_min")
        sm = ctrl.system._inverter_controller
        sm.get_period_settings.return_value = {
            "batt_mode": "battery_first",
            "strategic_intent": "GRID_CHARGING",
            "grid_charge": True,
            "charge_rate": 25,
            "discharge_rate": 0,
        }
        sys.modules["app"].bess_controller = ctrl
        resp = _client.get("/api/growatt/detailed_schedule")
        assert resp.status_code == 200
        schedule = resp.json()["scheduleData"]
        assert len(schedule) > 0
        for entry in schedule:
            assert (
                entry["chargePowerRate"] == 25
            ), f"hour {entry['hour']}: expected chargePowerRate=25, got {entry['chargePowerRate']}"

    def test_charge_power_rate_defaults_to_100_when_charge_rate_absent(self):
        ctrl = _make_controller("growatt_server_min")
        sm = ctrl.system._inverter_controller
        # get_period_settings returns no charge_rate key → should default to 100
        sm.get_period_settings.return_value = {
            "batt_mode": "load_first",
            "strategic_intent": "IDLE",
            "grid_charge": False,
            "discharge_rate": 100,
        }
        sys.modules["app"].bess_controller = ctrl
        resp = _client.get("/api/growatt/detailed_schedule")
        assert resp.status_code == 200
        schedule = resp.json()["scheduleData"]
        for entry in schedule:
            assert entry["chargePowerRate"] == 100


# ===========================================================================
# GET /api/growatt/detailed_schedule — period_groups
# ===========================================================================


def _make_period_data(
    period: int, data_source: str, strategic_intent: str, observed_intent: str | None
) -> PeriodData:
    energy = EnergyData(
        solar_production=0.0,
        home_consumption=0.0,
        battery_charged=0.0,
        battery_discharged=0.0,
        grid_imported=0.0,
        grid_exported=0.0,
        battery_soe_start=15.0,
        battery_soe_end=15.0,
    )
    decision = DecisionData(
        strategic_intent=strategic_intent, observed_intent=observed_intent
    )
    return PeriodData(
        period=period,
        energy=energy,
        timestamp=time_utils.period_index_to_timestamp(period),
        data_source=data_source,
        decision=decision,
    )


def _group_per_period(**kwargs) -> list[dict]:
    """Fake get_detailed_period_groups: one ungrouped group per period, echoing
    back whatever `intents` list was actually passed in — lets the test see
    exactly what the endpoint decided each period's intent and SOC are."""
    intents = kwargs["intents"]
    soc_values = kwargs["soc_values"]
    return [
        {
            "start_time": f"{i // 4:02d}:{(i % 4) * 15:02d}",
            "end_time": f"{i // 4:02d}:{(i % 4) * 15 + 15:02d}",
            "mode": "load_first",
            "intent": intents[i],
            "period_count": 1,
            "duration_minutes": 15,
            "charge_rate": 100,
            "discharge_rate": 0,
            "grid_charge": False,
            "total_action_kwh": 0.0,
            "soc_end_pct": soc_values[i],
            "curtailed": False,
            "planned_load_kwh": 0.0,
            "solar_to_battery_kwh": 0.0,
            "grid_to_battery_kwh": 0.0,
        }
        for i in range(len(intents))
    ]


class TestPeriodGroupsNextDaySchedule:
    """Regression for issue #380: /api/growatt/detailed_schedule's "today"
    period_groups block had no guard against the standalone prepare_next_day
    schedule (optimization_period=0, period_data[0] anchored to tomorrow
    00:00), unlike the two "tomorrow" lookups elsewhere in this file which
    were already patched for it."""

    def test_todays_period_groups_use_todays_schedule_not_next_days(self):
        from core.bess.schedule_store import ScheduleStore

        ctrl = _make_controller("growatt_server_sph")
        sm = ctrl.system._inverter_controller
        sm.strategic_intents = ["IDLE"] * 96
        sm.get_detailed_period_groups.side_effect = _group_per_period

        real_store = ScheduleStore()
        num_periods = time_utils.get_period_count(time_utils.today())

        # Today's real schedule, made moments earlier.
        today_periods = [
            _make_period_data(i, "predicted", "IDLE", None) for i in range(num_periods)
        ]
        real_store.store_schedule(
            OptimizationResult(input_data={}, period_data=today_periods),
            optimization_period=0,
        )

        # The prepare_next_day schedule stored at 23:55: optimization_period=0,
        # period_data[0] anchored to tomorrow 00:00 with a different SOE --
        # must not shadow today's period 0 at the same positional index.
        tomorrow_period_0 = _make_period_data(0, "predicted", "IDLE", None)
        tomorrow_period_0.energy.battery_soe_end = 21.0
        tomorrow_period_0.timestamp = time_utils.period_index_to_timestamp(num_periods)
        real_store.store_schedule(
            OptimizationResult(input_data={}, period_data=[tomorrow_period_0]),
            optimization_period=0,
        )

        ctrl.system.schedule_store = real_store

        sys.modules["app"].bess_controller = ctrl
        resp = _client.get("/api/growatt/detailed_schedule")
        assert resp.status_code == 200

        groups = resp.json()["periodGroups"]
        period_0_group = next(
            g for g in groups if g["startTime"] == "00:00" and g["endTime"] == "00:15"
        )
        assert period_0_group["socEndPct"] == pytest.approx(50.0)  # 15 of 30 kWh


def _flow_period(
    period: int,
    soe_start: float,
    soe_end: float,
    intent: str,
    *,
    data_source: str = "predicted",
    solar: float = 0.0,
    grid: float = 0.0,
) -> PeriodData:
    """A period whose battery inflow is `solar` kWh from solar and `grid` kWh
    from the grid, with the detailed flows derived by the real EnergyData."""
    return PeriodData(
        period=period,
        energy=EnergyData(
            solar_production=solar,
            home_consumption=0.0,
            battery_charged=solar + grid,
            battery_discharged=0.0,
            grid_imported=grid,
            grid_exported=0.0,
            battery_soe_start=soe_start,
            battery_soe_end=soe_end,
        ),
        timestamp=time_utils.period_index_to_timestamp(period),
        data_source=data_source,
        decision=DecisionData(strategic_intent=intent),
    )


class TestPeriodGroupsBatteryInflows:
    """Each row's Solar and Grid values are that row's own energy flows (#866).

    The numbers are the reporter's 8 Nov slots on a 15 kWh battery. Each
    elapsed slot's plan comes from the run that started in it, so a row's plan
    can differ from the previous row's by the previous slot's plan-vs-reality
    miss. That miss must not appear as energy in either column.
    """

    IDLE_0230 = 10
    CHARGE_0215 = 9
    CHARGE_0245 = 11
    CURRENT_0300 = 12

    def _groups_by_start(self) -> dict[str, Any]:
        from core.bess.growatt_min_controller import GrowattMinController
        from core.bess.schedule_store import ScheduleStore
        from core.bess.settings import BatterySettings

        ctrl = _make_controller("growatt_server_min")
        ctrl.system.battery_settings.total_capacity = 15.0
        today_count = time_utils.get_period_count(time_utils.today())
        intents = ["IDLE"] * today_count
        intents[self.CHARGE_0215] = "GRID_CHARGING"
        intents[self.CHARGE_0245] = "GRID_CHARGING"

        real_groups = GrowattMinController(
            BatterySettings(
                total_capacity=15.0,
                max_charge_power_kw=6.0,
                max_discharge_power_kw=6.0,
                min_soc=10.0,
                max_soc=95.0,
                cycle_cost_per_kwh=0.05,
            )
        )
        real_groups.strategic_intents = intents
        sm = ctrl.system._inverter_controller
        sm.strategic_intents = intents
        sm.get_detailed_period_groups.side_effect = (
            real_groups.get_detailed_period_groups
        )

        store = ScheduleStore()
        store.store_schedule(
            OptimizationResult(
                input_data={},
                period_data=[
                    _flow_period(9, 3.00, 3.30, "GRID_CHARGING", grid=0.30),
                ],
            ),
            optimization_period=9,
        )
        store.store_schedule(
            OptimizationResult(
                input_data={},
                period_data=[_flow_period(10, 3.60, 3.60, "IDLE")],
            ),
            optimization_period=10,
        )
        store.store_schedule(
            OptimizationResult(
                input_data={},
                period_data=[
                    _flow_period(11, 3.60, 4.79, "GRID_CHARGING", grid=1.19),
                    _flow_period(12, 4.79, 5.19, "IDLE", solar=0.40),
                    _flow_period(today_count, 5.19, 5.69, "SOLAR_STORAGE", solar=0.50),
                ],
            ),
            optimization_period=11,
        )
        ctrl.system.schedule_store = store

        measured = {
            9: _flow_period(9, 3.00, 3.60, "IDLE", data_source="actual", grid=0.60),
            10: _flow_period(10, 3.60, 3.60, "IDLE", data_source="actual"),
            11: _flow_period(11, 3.60, 4.35, "IDLE", data_source="actual", grid=0.75),
        }
        ctrl.system.historical_store.get_period.side_effect = measured.get

        app_module: Any = sys.modules["app"]
        app_module.bess_controller = ctrl
        resp = _client.get("/api/growatt/detailed_schedule")
        assert resp.status_code == 200
        body: dict[str, Any] = resp.json()
        return body

    def test_idle_row_after_a_charge_miss_shows_no_solar(self) -> None:
        groups = {g["startTime"]: g for g in self._groups_by_start()["periodGroups"]}

        assert groups["02:30"]["dominantIntent"] == "IDLE"
        assert groups["02:30"]["solarToBatteryKwh"] == pytest.approx(0.0)

    def test_elapsed_charge_rows_show_measured_grid_energy(self) -> None:
        groups = {g["startTime"]: g for g in self._groups_by_start()["periodGroups"]}

        assert groups["02:15"]["gridToBatteryKwh"] == pytest.approx(0.60)  # plan 0.30
        assert groups["02:45"]["gridToBatteryKwh"] == pytest.approx(0.75)  # plan 1.19

    def test_slot_without_a_measured_record_shows_its_planned_flow(self) -> None:
        groups = {g["startTime"]: g for g in self._groups_by_start()["periodGroups"]}

        assert groups["03:00"]["solarToBatteryKwh"] == pytest.approx(0.40)

    def test_tomorrow_rows_show_their_planned_flows(self) -> None:
        tomorrow = self._groups_by_start()["tomorrowPeriodGroups"]

        assert tomorrow[0]["solarToBatteryKwh"] == pytest.approx(0.50)
        assert tomorrow[0]["gridToBatteryKwh"] == pytest.approx(0.0)

    def test_target_soc_stays_the_plan_on_elapsed_rows(self) -> None:
        groups = {g["startTime"]: g for g in self._groups_by_start()["periodGroups"]}

        assert groups["02:15"]["socEndPct"] == pytest.approx(22.0)  # measured 24 %


class TestPeriodGroupsPlannedLoad:
    """period_groups carry the planned managed load of their periods (#813)."""

    def test_group_reports_planned_load_from_consumption_breakdown(self) -> None:
        from core.bess.models import ConsumptionBreakdown

        ctrl = _make_controller("growatt_server_sph")
        sm = ctrl.system._inverter_controller
        sm.strategic_intents = ["IDLE"] * 96

        def _fake_groups(**kwargs: Any) -> list[dict]:
            planned = kwargs["planned_loads"]
            return [
                {
                    "start_time": "00:00",
                    "end_time": "23:59",
                    "intent": "IDLE",
                    "period_count": len(planned),
                    "duration_minutes": 15 * len(planned),
                    "charge_rate": 100,
                    "discharge_rate": 0,
                    "grid_charge": False,
                    "total_action_kwh": 0.0,
                    "soc_end_pct": None,
                    "curtailed": False,
                    "planned_load_kwh": sum(planned),
                    "solar_to_battery_kwh": 0.0,
                    "grid_to_battery_kwh": 0.0,
                }
            ]

        sm.get_detailed_period_groups.side_effect = _fake_groups

        num_periods = time_utils.get_period_count(time_utils.today())
        period_data = []
        for i in range(num_periods):
            pd = _make_period_data(i, "predicted", "IDLE", None)
            if 18 <= i < 22:  # 04:30-05:30: the EV block
                pd.consumption_breakdown = ConsumptionBreakdown(
                    residual=0.2, planned=0.75, total=0.95
                )
            period_data.append(pd)
        # Tomorrow's quarters live after today's in the same schedule; an EV
        # block there must reach tomorrowPeriodGroups the same way (#813).
        tomorrow_count = time_utils.get_period_count(
            time_utils.today() + timedelta(days=1)
        )
        for i in range(num_periods, num_periods + tomorrow_count):
            pd = _make_period_data(i, "predicted", "IDLE", None)
            if i in (num_periods + 20, num_periods + 21):
                pd.consumption_breakdown = ConsumptionBreakdown(
                    residual=0.2, planned=0.5, total=0.7
                )
            period_data.append(pd)
        ctrl.system.schedule_store.get_latest_schedule.return_value = StoredSchedule(
            timestamp=datetime.now(),
            optimization_period=0,
            optimization_result=OptimizationResult(
                input_data={}, period_data=period_data
            ),
        )
        by_timestamp = {p.timestamp: p for p in period_data}
        ctrl.system.schedule_store.get_period_data_at.side_effect = (
            lambda ts: by_timestamp.get(ts)
        )

        app_module: Any = sys.modules["app"]
        app_module.bess_controller = ctrl
        resp = _client.get("/api/growatt/detailed_schedule")
        assert resp.status_code == 200

        assert resp.json()["periodGroups"][0]["plannedLoadKwh"] == pytest.approx(3.0)
        tomorrow = resp.json()["tomorrowPeriodGroups"]
        assert tomorrow[0]["plannedLoadKwh"] == pytest.approx(1.0)


# ===========================================================================
# GET /api/growatt/detailed_schedule — period_groups vpp_power field
# propagation (issue #415)
# ===========================================================================


def _group_per_period_vpp(**kwargs) -> list[dict]:
    """Fake get_detailed_period_groups for a vpp_power CONTROL_MODEL
    controller: each group carries vpp_power_pct/vpp_remote_control instead
    of batt_mode, matching Task 5's conditional _mode_display_fields shape.
    Mirrors the real method's fallback to self.strategic_intents when
    intents is None (schedule_store has no latest schedule in this test)."""
    intents = kwargs.get("intents") or ["IDLE"] * 96
    return [
        {
            "start_time": f"{i // 4:02d}:{(i % 4) * 15:02d}",
            "end_time": f"{i // 4:02d}:{(i % 4) * 15 + 15:02d}",
            "vpp_power_pct": 50,
            "vpp_remote_control": True,
            "intent": intents[i],
            "period_count": 1,
            "duration_minutes": 15,
            "charge_rate": 100,
            "discharge_rate": 0,
            "grid_charge": False,
            "total_action_kwh": 0.0,
            "soc_end_pct": None,
            "curtailed": False,
            "planned_load_kwh": 0.0,
            "solar_to_battery_kwh": 0.0,
            "grid_to_battery_kwh": 0.0,
        }
        for i in range(len(intents))
    ]


class TestPeriodGroupsVppFields:
    """period_groups entries must carry vppPowerPct/vppRemoteControl (and
    omit battMode) when the underlying controller is CONTROL_MODEL ==
    "vpp_power", instead of assuming every controller has a TOU batt_mode
    (issue #415)."""

    def test_vpp_power_groups_include_vpp_fields_not_batt_mode(self):
        ctrl = _make_controller("solax_vpp")
        sm = ctrl.system._inverter_controller
        sm.CONTROL_MODEL = "vpp_power"
        sm.strategic_intents = ["IDLE"] * 96
        sm.get_detailed_period_groups.side_effect = _group_per_period_vpp

        sys.modules["app"].bess_controller = ctrl
        resp = _client.get("/api/growatt/detailed_schedule")
        assert resp.status_code == 200

        body = resp.json()
        assert body["controlModel"] == "vpp_power"
        groups = body["periodGroups"]
        assert groups
        for group in groups:
            assert "vppPowerPct" in group
            assert "vppRemoteControl" in group
            assert "battMode" not in group


# ===========================================================================
# GET /api/growatt/inverter_status, /api/growatt/detailed_schedule --
# no fabricated batt_mode for non-tou_register controllers (final-review
# fix wave for issue #415, Finding 1)
# ===========================================================================


class TestInverterStatusBatteryModeNotFabricated:
    """battery_mode/batteryMode must not default to "load_first" when the
    underlying controller has no TOU register concept -- get_period_settings()
    for a vpp_power controller returns vpp_power_pct/vpp_remote_control
    instead of batt_mode, and the endpoint must not paper over that with a
    hardcoded default."""

    def test_vpp_power_status_has_no_battery_mode(self):
        ctrl = _make_controller("solax_vpp")
        sm = ctrl.system._inverter_controller
        sm.CONTROL_MODEL = "vpp_power"
        sm.get_period_settings.return_value = {
            "vpp_power_pct": 50,
            "vpp_remote_control": True,
            "strategic_intent": "IDLE",
            "grid_charge": False,
            "discharge_rate": 100,
        }
        sys.modules["app"].bess_controller = ctrl

        resp = _client.get("/api/growatt/inverter_status")

        assert resp.status_code == 200
        body = resp.json()
        assert body["controlModel"] == "vpp_power"
        assert "batteryMode" not in body or body["batteryMode"] is None

    def test_vpp_power_status_reports_the_commanded_mode_not_the_plan(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An active discharge inhibit holds the battery in a period the plan
        releases; the status is live, so it must say what was commanded."""
        ctrl = _make_controller("solax_modbus_growatt_min")
        sm = ctrl.system._inverter_controller
        sm.CONTROL_MODEL = "vpp_power"
        sm.get_period_settings.return_value = {
            "vpp_power_pct": 0,
            "vpp_remote_control": False,
            "strategic_intent": "SOLAR_STORAGE",
            "grid_charge": False,
            "discharge_rate": 0,
        }
        ctrl.system.commanded_mode_fields.return_value = {
            "vpp_power_pct": 1,
            "vpp_remote_control": True,
        }
        monkeypatch.setattr(sys.modules["app"], "bess_controller", ctrl)

        body = _client.get("/api/inverter/status").json()

        assert body["vppPowerPct"] == 1
        assert body["vppRemoteControl"] is True

    def test_tou_register_status_still_has_battery_mode(self):
        ctrl = _make_controller("growatt_server_sph")
        sm = ctrl.system._inverter_controller
        sm.CONTROL_MODEL = "tou_register"
        sm.get_period_settings.return_value = {
            "batt_mode": "battery_first",
            "strategic_intent": "GRID_CHARGING",
            "grid_charge": True,
            "discharge_rate": 0,
        }
        sys.modules["app"].bess_controller = ctrl

        resp = _client.get("/api/growatt/inverter_status")

        assert resp.status_code == 200
        assert resp.json()["batteryMode"] == "battery_first"


class TestScheduleDataBatteryModeNotFabricated:
    """scheduleData[].batt_mode/batteryMode and modeDistribution must not
    fabricate "load_first" for a vpp_power controller -- mirrors the
    periodGroups fix (TestPeriodGroupsVppFields) at hourly-schedule
    resolution."""

    def test_vpp_power_schedule_data_has_no_battery_mode(self):
        ctrl = _make_controller("solax_vpp")
        sm = ctrl.system._inverter_controller
        sm.CONTROL_MODEL = "vpp_power"
        sm.strategic_intents = ["IDLE"] * 96
        sm.get_period_settings.return_value = {
            "vpp_power_pct": 0,
            "vpp_remote_control": False,
            "strategic_intent": "IDLE",
            "grid_charge": False,
            "discharge_rate": 100,
        }

        sys.modules["app"].bess_controller = ctrl
        resp = _client.get("/api/growatt/detailed_schedule")

        assert resp.status_code == 200
        body = resp.json()
        assert body["controlModel"] == "vpp_power"

        schedule = body["scheduleData"]
        assert len(schedule) == 24
        for entry in schedule:
            assert "batteryMode" not in entry, entry
            assert "battMode" not in entry, entry
            assert entry.get("vppPowerPct") == 0
            assert entry.get("vppRemoteControl") is False

        # mode_distribution must not report a fabricated "load_first: 24"
        assert body["modeDistribution"] == {}

    def test_tou_register_schedule_data_keeps_battery_mode(self):
        ctrl = _make_controller("growatt_server_sph")
        sm = ctrl.system._inverter_controller
        sm.CONTROL_MODEL = "tou_register"
        sm.strategic_intents = ["IDLE"] * 96
        sm.get_period_settings.return_value = {
            "batt_mode": "load_first",
            "strategic_intent": "IDLE",
            "grid_charge": False,
            "discharge_rate": 100,
        }

        sys.modules["app"].bess_controller = ctrl
        resp = _client.get("/api/growatt/detailed_schedule")

        assert resp.status_code == 200
        body = resp.json()
        schedule = body["scheduleData"]
        assert len(schedule) == 24
        for entry in schedule:
            assert entry["batteryMode"] == "load_first"
        assert body["modeDistribution"] == {"loadFirst": 24}


class TestScheduleShowsTheCommandedChargeRate:
    """Temperature derating lowers the planned charge, not the command, so both
    days' rows must show the rate that is written, not the planned power."""

    def test_today_and_tomorrow_rows_use_the_command(self) -> None:
        from core.bess.growatt_min_controller import GrowattMinController
        from core.bess.schedule_store import ScheduleStore
        from core.bess.settings import BatterySettings

        today_count = time_utils.get_period_count(time_utils.today())
        intents = ["IDLE"] * (today_count - 1) + ["GRID_CHARGING"]
        controller = GrowattMinController(
            BatterySettings(max_charge_power_kw=5.0, max_discharge_power_kw=5.0)
        )
        periods = []
        for index in (today_count - 1, today_count):
            period = _flow_period(index, 3.0, 3.5, "GRID_CHARGING", grid=0.5)
            period.decision.battery_action = 0.5  # 2 kW planned
            period.decision.charge_command_kwh = 1.25  # 5 kW commanded
            periods.append(period)
        store = ScheduleStore()
        store.store_schedule(
            OptimizationResult(input_data={}, period_data=periods),
            optimization_period=today_count - 1,
        )
        ctrl = _make_controller("growatt_server_min")
        sm = ctrl.system._inverter_controller
        sm.strategic_intents = intents
        sm.get_detailed_period_groups.side_effect = (
            controller.get_detailed_period_groups
        )
        ctrl.system.schedule_store = store
        app_module: Any = sys.modules["app"]
        app_module.bess_controller = ctrl

        body = _client.get("/api/growatt/detailed_schedule").json()

        for groups in (body["periodGroups"], body["tomorrowPeriodGroups"]):
            charging = [g for g in groups if g["dominantIntent"] == "GRID_CHARGING"]
            assert [g["chargePowerRate"] for g in charging] == [100]
            assert charging[0]["totalActionKwh"] == pytest.approx(0.5)

    def test_a_forced_row_shows_the_forced_power(self) -> None:
        """The store keeps the unforced plan, so its power is not the rate a
        forced period is written with."""
        from core.bess.growatt_min_controller import GrowattMinController
        from core.bess.schedule_store import ScheduleStore
        from core.bess.settings import BatterySettings

        today_count = time_utils.get_period_count(time_utils.today())
        last = today_count - 1
        controller = GrowattMinController(
            BatterySettings(max_charge_power_kw=5.0, max_discharge_power_kw=5.0)
        )
        planned = _flow_period(last, 3.0, 3.5, "GRID_CHARGING", grid=0.5)
        planned.decision.battery_action = 0.5  # the plan's 2 kW
        store = ScheduleStore()
        store.store_schedule(
            OptimizationResult(input_data={}, period_data=[planned]),
            optimization_period=last,
        )
        ctrl = _make_controller("growatt_server_min")
        sm = ctrl.system._inverter_controller
        sm.strategic_intents = ["IDLE"] * last + ["GRID_CHARGING"]
        ctrl.system.forced_action_kwh.return_value = 1.25  # forced 5 kW
        sm.get_detailed_period_groups.side_effect = (
            controller.get_detailed_period_groups
        )
        ctrl.system.schedule_store = store
        app_module: Any = sys.modules["app"]
        app_module.bess_controller = ctrl

        body = _client.get("/api/growatt/detailed_schedule").json()

        (row,) = [
            g for g in body["periodGroups"] if g["dominantIntent"] == "GRID_CHARGING"
        ]
        assert row["chargePowerRate"] == 100
