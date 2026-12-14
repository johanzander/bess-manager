"""Tests for setup wizard API endpoints.

Coverage goals:
- GET /api/setup/status: returns wizard_needed based on sensor config
- POST /api/setup/confirm: validates entity IDs, persists config
- POST /api/setup/complete: persists all settings, applies live, starts scheduler
"""

import sys
from collections.abc import Callable
from copy import deepcopy
from unittest.mock import MagicMock

import pytest
from api import router
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.bess.ha_api_controller import HomeAssistantAPIController
from core.bess.settings import (
    POWER_DOWN_EXPORT_KW,
    POWER_DOWN_EXPORT_MINUTES,
    PriceSettings,
)

_test_app = FastAPI()
_test_app.include_router(router)
_client = TestClient(_test_app, raise_server_exceptions=False)


@pytest.fixture()
def mock_controller():
    """Minimal bess_controller mock for setup endpoints."""
    ctrl = MagicMock()
    ctrl.ha_controller.sensors = {}
    ctrl.settings_store.data = {}
    ctrl.settings_store.get_section.return_value = {}
    sys.modules["app"].bess_controller = ctrl
    return ctrl


# ---------------------------------------------------------------------------
# Richer fixture for setup_complete — needs mutable read-modify-write store
# ---------------------------------------------------------------------------

_PRE_EXISTING_STORE: dict = {
    "battery": {
        "total_capacity": 10.0,
        "min_soc": 5.0,
        "max_soc": 100.0,
        "max_charge_power_kw": 5.0,
        "max_discharge_power_kw": 5.0,
        "cycle_cost_per_kwh": 0.3,
        "efficiency_charge": 0.97,
        "efficiency_discharge": 0.95,
        "temperature_derating": {"enabled": False, "weather_entity": ""},
    },
    "home": {
        "default_hourly": 2.0,
        "currency": "EUR",
        "consumption_strategy": "fixed",
        "max_fuse_current": 16,
        "voltage": 230,
        "safety_margin": 1.0,
        "phase_count": 1,
        "power_monitoring_enabled": False,
    },
    "electricity_price": {
        "area": "SE3",
        "markup_rate": 0.05,
        "vat_multiplier": 1.20,
        "additional_costs": 0.50,
        "tax_reduction": 0.10,
    },
    "energy_provider": {
        "provider": "nordpool_official",
        "nordpool_official": {"config_entry_id": "old-entry"},
    },
    "growatt": {"device_id": "old-dev"},
    "inverter": {"platform": "growatt_server_min"},
    "sensors": {"battery_soc": "sensor.old_soc"},
}


@pytest.fixture()
def complete_controller():
    """A bess_controller with a mutable store for setup_complete tests."""
    ctrl = MagicMock()
    store_data = deepcopy(_PRE_EXISTING_STORE)
    ctrl.settings_store.data = store_data

    def _get_section(name: str) -> dict:
        return dict(store_data.get(name, {}))

    def _save_all(data: dict) -> None:
        for key, val in data.items():
            store_data[key] = dict(val)

    def _get_active_sensors() -> dict:
        sensors = store_data.get("sensors", {})
        if "platform" not in sensors:
            return {k: v for k, v in sensors.items() if isinstance(v, str)}
        platform = sensors.get("platform", "")
        result = dict(sensors.get("shared", {}))
        result.update(sensors.get(platform, {}))
        return result

    ctrl.settings_store.get_section.side_effect = _get_section
    ctrl.settings_store.save_all.side_effect = _save_all
    ctrl.settings_store.get_active_sensors.side_effect = _get_active_sensors
    ctrl.system.price_settings = PriceSettings()

    # Real controller (not a further mock) so ha_controller.sensors is a
    # live view over store_data, exactly like production (#334) — no
    # refresh call needed between setup_complete persisting and the
    # assertion.
    ctrl.ha_controller = HomeAssistantAPIController(
        ha_url="http://ha.local", token="tok", settings_store=ctrl.settings_store
    )

    sys.modules["app"].bess_controller = ctrl
    return ctrl


def _full_wizard_payload(**overrides) -> dict:
    """A realistic wizard completion payload (mirrors what the frontend sends)."""
    base = {
        "sensors": {
            "platform": "growatt_server_min",
            "growatt_server_min": {
                "battery_soc": "sensor.growatt_battery_soc",
                "pv_power": "sensor.growatt_pv_power",
            },
            "growatt_server_sph": {},
            "solax_modbus_growatt_min": {},
            "solax_modbus_growatt_sph": {},
            "solax_modbus_native": {},
            # phaseCount defaults to 3 and powerMonitoringEnabled defaults to
            # True below, so the phase-current sensors it requires must be
            # mapped here too — otherwise the API's server-side validation
            # (added to close the gap that let power_monitoring_enabled=True
            # crash-loop without them, 2026-08-07) rejects every payload
            # built from this base with a 422.
            "shared": {
                "current_l1": "sensor.current_l1",
                "current_l2": "sensor.current_l2",
                "current_l3": "sensor.current_l3",
                "battery_charging_power_rate": "sensor.charge_rate",
                # consumptionStrategy is "sensor" below, which has no
                # fallback — without this sensor every optimization run
                # aborts and the dashboard never leaves "Initializing", so
                # the API rejects that combination with a 422 (#558).
                "48h_avg_grid_import": "sensor.avg_grid_import",
            },
        },
        "nordpoolArea": "SE4",
        "nordpoolConfigEntryId": "entry-abc",
        "growattDeviceId": "dev-123",
        "totalCapacity": 30.0,
        "minSoc": 10.0,
        "maxSoc": 95.0,
        "maxChargeDischargePower": 15.0,
        "cycleCost": 0.50,
        "currency": "SEK",
        "consumption": 3.5,
        "consumptionStrategy": "sensor",
        "maxFuseCurrent": 25,
        "voltage": 230,
        "safetyMarginFactor": 1.0,
        "phaseCount": 3,
        "powerMonitoringEnabled": True,
        "area": "SE4",
        "markupRate": 0.08,
        "vatMultiplier": 1.25,
        "additionalCosts": 0.77,
        "taxReduction": 0.20,
        "provider": "nordpool_official",
        "inverterPlatform": "growatt_server_min",
    }
    base.update(overrides)
    return base


class TestGetSetupStatus:
    """GET /api/setup/status."""

    def test_wizard_needed_when_no_sensors(self, mock_controller):
        mock_controller.settings_store.get_active_sensors.return_value = {
            "battery_soc": "",
            "solar_power": "",
        }
        resp = _client.get("/api/setup/status")
        assert resp.status_code == 200
        body = resp.json()
        assert body["wizardNeeded"] is True
        assert body["configuredSensors"] == 0

    def test_wizard_not_needed_when_sensors_configured(self, mock_controller):
        mock_controller.settings_store.get_active_sensors.return_value = {
            "battery_soc": "sensor.growatt_battery_soc",
            "solar_power": "sensor.growatt_solar_power",
        }
        resp = _client.get("/api/setup/status")
        assert resp.status_code == 200
        body = resp.json()
        assert body["wizardNeeded"] is False
        assert body["configuredSensors"] == 2
        assert body["totalSensors"] == 2

    def test_partially_configured_still_needs_wizard(self, mock_controller):
        mock_controller.settings_store.get_active_sensors.return_value = {
            "battery_soc": "sensor.growatt_battery_soc",
            "solar_power": "",
            "import_power": "",
        }
        resp = _client.get("/api/setup/status")
        body = resp.json()
        # Only 1 configured sensor — wizard_needed is False because at least 1 is configured
        assert body["wizardNeeded"] is False
        assert body["configuredSensors"] == 1


_OCTOPUS_WIZARD_PAYLOAD: dict = {
    "sensors": {"battery_soc": "sensor.growatt_battery_soc"},
    "provider": "octopus",
    "currency": "GBP",
    "octopusImportTodayEntity": "event.octopus_electricity_import_current_day_rates",
    "octopusImportTomorrowEntity": "event.octopus_electricity_import_next_day_rates",
    "octopusExportTodayEntity": "event.octopus_electricity_export_current_day_rates",
    "octopusExportTomorrowEntity": "event.octopus_electricity_export_next_day_rates",
}


class TestSetupCompleteLegacy:
    """POST /api/setup/complete — legacy persistence tests."""

    def test_persists_octopus_entities(self, mock_controller):
        """Octopus Energy entity IDs from the wizard are saved to settings."""
        # get_section returns a fresh dict each time (read-modify-write pattern)
        mock_controller.settings_store.get_section.return_value = {}

        resp = _client.post(
            "/api/setup/complete",
            json={
                "sensors": {"battery_soc": "sensor.growatt_battery_soc"},
                "provider": "octopus",
                "currency": "GBP",
                "octopusImportTodayEntity": "event.octopus_electricity_import_current_day_rates",
                "octopusImportTomorrowEntity": "event.octopus_electricity_import_next_day_rates",
                "octopusExportTodayEntity": "event.octopus_electricity_export_current_day_rates",
                "octopusExportTomorrowEntity": "event.octopus_electricity_export_next_day_rates",
            },
        )
        assert resp.status_code == 200

        # Find the save_all call and verify octopus entities were persisted
        save_all_call = mock_controller.settings_store.save_all.call_args
        assert save_all_call is not None
        sections = save_all_call[0][0]

        ep = sections["energy_provider"]
        assert ep["provider"] == "octopus"
        assert (
            ep["octopus"]["import_today_entity"]
            == "event.octopus_electricity_import_current_day_rates"
        )
        assert (
            ep["octopus"]["import_tomorrow_entity"]
            == "event.octopus_electricity_import_next_day_rates"
        )
        assert (
            ep["octopus"]["export_today_entity"]
            == "event.octopus_electricity_export_current_day_rates"
        )
        assert (
            ep["octopus"]["export_tomorrow_entity"]
            == "event.octopus_electricity_export_next_day_rates"
        )
        assert ep["octopus"]["free_import_price"] == 0.0
        assert ep["octopus"]["power_up_calendar_entity"] == ""

    def test_persists_octopus_free_import_price_when_given(
        self, mock_controller: MagicMock
    ) -> None:
        """A wizard-supplied free_import_price is saved verbatim."""
        mock_controller.settings_store.get_section.return_value = {}

        resp = _client.post(
            "/api/setup/complete",
            json={
                "sensors": {"battery_soc": "sensor.growatt_battery_soc"},
                "provider": "octopus",
                "currency": "GBP",
                "octopusImportTodayEntity": "event.octopus_electricity_import_current_day_rates",
                "octopusImportTomorrowEntity": "event.octopus_electricity_import_next_day_rates",
                "octopusExportTodayEntity": "event.octopus_electricity_export_current_day_rates",
                "octopusExportTomorrowEntity": "event.octopus_electricity_export_next_day_rates",
                "octopusFreeImportPrice": 0.05,
                "octopusPowerUpCalendarEntity": (
                    "calendar.octopus_energy_a_982b3d40_octoplus_power_up"
                ),
            },
        )
        assert resp.status_code == 200

        sections = mock_controller.settings_store.save_all.call_args[0][0]
        ep = sections["energy_provider"]
        assert ep["octopus"]["free_import_price"] == 0.05
        assert (
            ep["octopus"]["power_up_calendar_entity"]
            == "calendar.octopus_energy_a_982b3d40_octoplus_power_up"
        )

    def test_rerunning_wizard_keeps_power_down_settings(
        self, mock_controller: MagicMock
    ) -> None:
        """The wizard doesn't collect Power Down settings, so a re-run must
        leave the configured ones in place rather than rebuilding the section."""
        stored_octopus = {
            "import_today_entity": "event.old_import_today",
            "import_tomorrow_entity": "event.old_import_tomorrow",
            "export_today_entity": "event.old_export_today",
            "export_tomorrow_entity": "event.old_export_tomorrow",
            "free_import_price": 0.02,
            "power_up_calendar_entity": "",
            "power_down_enabled": True,
            "power_down_calendar_entity": "calendar.octoplus_power_down",
            "power_down_export_kw": 2.5,
            "power_down_export_minutes": 30,
            "power_down_events_entity": "event.octoplus_power_down_events",
        }
        mock_controller.settings_store.get_section.side_effect = lambda name: (
            {"provider": "octopus", "octopus": dict(stored_octopus)}
            if name == "energy_provider"
            else {}
        )

        resp = _client.post("/api/setup/complete", json=_OCTOPUS_WIZARD_PAYLOAD)
        assert resp.status_code == 200

        octopus = mock_controller.settings_store.save_all.call_args[0][0][
            "energy_provider"
        ]["octopus"]
        assert octopus["power_down_enabled"] is True
        assert octopus["power_down_calendar_entity"] == "calendar.octoplus_power_down"
        assert octopus["power_down_export_kw"] == 2.5
        assert octopus["power_down_export_minutes"] == 30
        assert octopus["power_down_events_entity"] == "event.octoplus_power_down_events"
        assert octopus["free_import_price"] == 0.02
        assert (
            octopus["import_today_entity"]
            == "event.octopus_electricity_import_current_day_rates"
        )

    def test_first_octopus_wizard_run_writes_every_octopus_setting(
        self, mock_controller: MagicMock
    ) -> None:
        """A store that has never had an octopus section gets the full set of
        keys the schedule reads, not just the ones the wizard collects."""
        mock_controller.settings_store.get_section.return_value = {}

        resp = _client.post("/api/setup/complete", json=_OCTOPUS_WIZARD_PAYLOAD)
        assert resp.status_code == 200

        octopus = mock_controller.settings_store.save_all.call_args[0][0][
            "energy_provider"
        ]["octopus"]
        assert octopus["power_down_enabled"] is False
        assert octopus["power_down_calendar_entity"] == ""
        assert octopus["power_down_export_kw"] == POWER_DOWN_EXPORT_KW
        assert octopus["power_down_export_minutes"] == POWER_DOWN_EXPORT_MINUTES
        assert octopus["power_down_events_entity"] == ""

    def test_persists_without_octopus_entities(self, mock_controller):
        """Non-Octopus wizard completion does not create octopus section."""
        mock_controller.settings_store.get_section.return_value = {}

        resp = _client.post(
            "/api/setup/complete",
            json={
                "sensors": {"battery_soc": "sensor.growatt_battery_soc"},
                "provider": "nordpool_official",
                "nordpoolConfigEntryId": "entry-abc",
                "currency": "SEK",
                "nordpoolArea": "SE4",
            },
        )
        assert resp.status_code == 200

        sections = mock_controller.settings_store.save_all.call_args[0][0]
        ep = sections["energy_provider"]
        assert ep["provider"] == "nordpool_official"
        assert "octopus" not in ep

    def test_persists_battery_and_home_settings(self, mock_controller):
        """Core wizard fields (battery, home) are persisted correctly."""
        mock_controller.settings_store.get_section.return_value = {}

        resp = _client.post(
            "/api/setup/complete",
            json={
                "sensors": {},
                "provider": "nordpool_official",
                "nordpoolConfigEntryId": "entry-abc",
                "totalCapacity": 30.0,
                "minSoc": 15,
                "maxSoc": 95,
                "currency": "SEK",
                "consumption": 3.5,
            },
        )
        assert resp.status_code == 200

        sections = mock_controller.settings_store.save_all.call_args[0][0]
        assert sections["battery"]["total_capacity"] == 30.0
        assert sections["battery"]["min_soc"] == 15
        assert sections["battery"]["max_soc"] == 95
        assert sections["home"]["currency"] == "SEK"
        assert sections["home"]["default_hourly"] == 3.5


class TestRuntimeFailures:
    """GET/POST /api/runtime-failures."""

    def test_get_returns_list(self, mock_controller):
        mock_controller.system.get_runtime_failures.return_value = []
        resp = _client.get("/api/runtime-failures")
        assert resp.status_code == 200
        assert resp.json() == []

    def test_dismiss_nonexistent_returns_404(self, mock_controller):
        mock_controller.system.dismiss_runtime_failure.side_effect = ValueError(
            "not found"
        )
        resp = _client.post("/api/runtime-failures/fake-id/dismiss")
        assert resp.status_code == 404

    def test_dismiss_all_returns_count(self, mock_controller):
        mock_controller.system.dismiss_all_runtime_failures.return_value = 3
        resp = _client.post("/api/runtime-failures/dismiss-all")
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert "3" in body["message"]


# ===========================================================================
# POST /api/setup/complete
# ===========================================================================


class TestSetupComplete:
    """POST /api/setup/complete — the atomic wizard completion endpoint."""

    def test_returns_200_with_full_payload(self, complete_controller):
        resp = _client.post("/api/setup/complete", json=_full_wizard_payload())
        assert resp.status_code == 200
        assert resp.json()["success"] is True

    def test_saved_sections_listed_in_response(self, complete_controller):
        resp = _client.post("/api/setup/complete", json=_full_wizard_payload())
        saved = resp.json()["saved_sections"]
        assert "battery" in saved
        assert "home" in saved
        assert "electricity_price" in saved
        assert "energy_provider" in saved
        assert "inverter" in saved
        assert "sensors" in saved

    # -- Battery persistence --

    def test_battery_fields_persisted_as_snake_case(self, complete_controller):
        _client.post("/api/setup/complete", json=_full_wizard_payload())
        call_args = complete_controller.settings_store.save_all.call_args[0][0]
        bat = call_args["battery"]
        assert bat["total_capacity"] == 30.0
        assert bat["min_soc"] == 10.0
        assert bat["max_soc"] == 95.0
        assert bat["max_charge_power_kw"] == 15.0
        assert bat["max_discharge_power_kw"] == 15.0
        assert bat["cycle_cost_per_kwh"] == 0.50

    def test_battery_preserves_keys_not_in_wizard(self, complete_controller):
        """Keys like efficiency_charge and temperature_derating must survive."""
        _client.post("/api/setup/complete", json=_full_wizard_payload())
        call_args = complete_controller.settings_store.save_all.call_args[0][0]
        bat = call_args["battery"]
        assert bat["efficiency_charge"] == 0.97
        assert bat["temperature_derating"]["enabled"] is False

    # -- Home persistence --

    def test_home_fields_persisted(self, complete_controller):
        _client.post("/api/setup/complete", json=_full_wizard_payload())
        call_args = complete_controller.settings_store.save_all.call_args[0][0]
        home = call_args["home"]
        assert home["default_hourly"] == 3.5
        assert home["currency"] == "SEK"
        assert home["consumption_strategy"] == "sensor"
        assert home["max_fuse_current"] == 25
        assert home["voltage"] == 230
        assert home["safety_margin"] == 1.0
        assert home["phase_count"] == 3
        assert home["power_monitoring_enabled"] is True

    def test_consumption_strategy_saved_without_currency_or_consumption(
        self, complete_controller
    ):
        """consumptionStrategy must be persisted even when currency/consumption are omitted."""
        payload = {
            "consumptionStrategy": "ha_statistics",
            "maxFuseCurrent": 25,
            "voltage": 230,
            "safetyMarginFactor": 1.0,
            "phaseCount": 3,
            "powerMonitoringEnabled": True,
            "sensors": {
                "current_l1": "sensor.current_l1",
                "current_l2": "sensor.current_l2",
                "current_l3": "sensor.current_l3",
                "battery_charging_power_rate": "sensor.charge_rate",
            },
        }
        resp = _client.post("/api/setup/complete", json=payload)
        assert resp.status_code == 200
        call_args = complete_controller.settings_store.save_all.call_args[0][0]
        home = call_args["home"]
        assert home["consumption_strategy"] == "ha_statistics"

    def test_battery_fields_saved_without_total_capacity(self, complete_controller):
        """Battery fields must be persisted even when totalCapacity is omitted."""
        payload = {"minSoc": 15, "cycleCost": 0.6}
        resp = _client.post("/api/setup/complete", json=payload)
        assert resp.status_code == 200
        call_args = complete_controller.settings_store.save_all.call_args[0][0]
        bat = call_args["battery"]
        assert bat["min_soc"] == 15
        assert bat["cycle_cost_per_kwh"] == 0.6

    # -- Electricity price persistence --

    def test_electricity_price_fields_persisted(self, complete_controller):
        _client.post("/api/setup/complete", json=_full_wizard_payload())
        call_args = complete_controller.settings_store.save_all.call_args[0][0]
        elec = call_args["electricity_price"]
        assert elec["area"] == "SE4"
        assert elec["markup_rate"] == 0.08
        assert elec["vat_multiplier"] == 1.25
        assert elec["additional_costs"] == 0.77
        assert elec["tax_reduction"] == 0.20

    def test_spot_multiplier_fields_persisted(self, complete_controller):
        """spotMultiplier/exportSpotMultiplier must reach electricity_price, not be dropped."""
        payload = _full_wizard_payload(
            provider="entsoe",
            entsoeEntity="sensor.entsoe_average_electricity_price",
            spotMultiplier=1.0175,
            exportSpotMultiplier=1.018,
        )
        resp = _client.post("/api/setup/complete", json=payload)
        assert resp.status_code == 200
        call_args = complete_controller.settings_store.save_all.call_args[0][0]
        elec = call_args["electricity_price"]
        assert elec["spot_multiplier"] == 1.0175
        assert elec["export_spot_multiplier"] == 1.018

    def test_grid_tariff_profiles_persisted_and_sent_live(
        self, complete_controller: MagicMock
    ) -> None:
        """The wizard shares the pricing form, so its tariff must not be dropped (#861)."""
        winter = [0.45] * 24
        summer = [0.23] * 24
        payload = _full_wizard_payload(
            gridTariffHourly=winter, gridTariffSummerHourly=summer
        )
        resp = _client.post("/api/setup/complete", json=payload)
        assert resp.status_code == 200
        elec = complete_controller.settings_store.save_all.call_args[0][0][
            "electricity_price"
        ]
        assert elec["grid_tariff_hourly"] == winter
        assert elec["grid_tariff_summer_hourly"] == summer
        price_calls = [
            c
            for c in complete_controller.system.update_settings.call_args_list
            if "price" in c[0][0]
        ]
        assert price_calls[0][0][0]["price"]["grid_tariff_summer_hourly"] == summer

    def test_malformed_grid_tariff_rejected(
        self, complete_controller: MagicMock
    ) -> None:
        payload = _full_wizard_payload(gridTariffHourly=[0.45] * 23)
        resp = _client.post("/api/setup/complete", json=payload)
        assert resp.status_code == 422
        complete_controller.settings_store.save_all.assert_not_called()

    def test_nonfinite_export_fee_is_not_persisted(
        self, complete_controller: MagicMock
    ) -> None:
        response = _client.post(
            "/api/setup/complete",
            json=_full_wizard_payload(exportAdditionalCosts="nan"),
        )

        assert response.status_code == 422
        assert "export_additional_costs" in response.json()["detail"]
        complete_controller.settings_store.save_all.assert_not_called()

    def test_price_windows_persist_and_apply_live(
        self, complete_controller: MagicMock
    ) -> None:
        payload = _full_wizard_payload(
            exportVatMultiplier=1.21,
            exportAdditionalCosts=-0.02,
            importTimeWindows=[{"start": "06:00", "end": "07:00", "spotFactor": 0.2}],
            exportTimeWindows=[
                {
                    "start": "06:15",
                    "end": "22:00",
                    "spotFactor": 0.5,
                    "amount": -0.01,
                    "op": "ge",
                    "threshold": 0.1,
                }
            ],
        )

        response = _client.post("/api/setup/complete", json=payload)

        assert response.status_code == 200
        elec = complete_controller.settings_store.save_all.call_args[0][0][
            "electricity_price"
        ]
        assert elec["export_vat_multiplier"] == 1.21
        assert elec["export_additional_costs"] == -0.02
        assert elec["export_time_windows"][0]["spot_factor"] == 0.5
        assert elec["import_time_windows"] == [
            {
                "start": "06:00",
                "end": "07:00",
                "spot_factor": 0.2,
                "amount": 0.0,
                "op": "any",
                "threshold": 0.0,
                "months": [],
            }
        ]
        live_price = next(
            call[0][0]["price"]
            for call in complete_controller.system.update_settings.call_args_list
            if "price" in call[0][0]
        )
        assert live_price["export_vat_multiplier"] == 1.21
        assert live_price["export_additional_costs"] == -0.02
        assert live_price["export_time_windows"] == elec["export_time_windows"]
        assert live_price["import_time_windows"] == elec["import_time_windows"]

    def test_omitted_export_fields_preserve_existing_settings(
        self, complete_controller: MagicMock
    ) -> None:
        window = {
            "start": "06:00",
            "end": "22:00",
            "spot_factor": 0.5,
            "amount": 0.0,
            "op": "any",
            "threshold": 0.0,
        }
        complete_controller.settings_store.data["electricity_price"].update(
            {
                "export_vat_multiplier": 1.15,
                "export_additional_costs": -0.02,
                "export_time_windows": [window],
            }
        )

        response = _client.post("/api/setup/complete", json=_full_wizard_payload())

        assert response.status_code == 200
        elec = complete_controller.settings_store.save_all.call_args[0][0][
            "electricity_price"
        ]
        assert elec["export_vat_multiplier"] == 1.15
        assert elec["export_additional_costs"] == -0.02
        assert elec["export_time_windows"] == [window]
        live_price = next(
            call[0][0]["price"]
            for call in complete_controller.system.update_settings.call_args_list
            if "price" in call[0][0]
        )
        assert "export_time_windows" not in live_price

    def test_empty_export_window_list_clears_existing_windows(
        self, complete_controller: MagicMock
    ) -> None:
        complete_controller.settings_store.data["electricity_price"][
            "export_time_windows"
        ] = [{"start": "06:00", "end": "22:00"}]

        response = _client.post(
            "/api/setup/complete",
            json=_full_wizard_payload(exportTimeWindows=[]),
        )

        assert response.status_code == 200
        elec = complete_controller.settings_store.save_all.call_args[0][0][
            "electricity_price"
        ]
        assert elec["export_time_windows"] == []
        live_price = next(
            call[0][0]["price"]
            for call in complete_controller.system.update_settings.call_args_list
            if "price" in call[0][0]
        )
        assert live_price["export_time_windows"] == []

    def test_invalid_export_windows_do_not_partially_persist_setup(
        self, complete_controller: MagicMock
    ) -> None:
        before = deepcopy(complete_controller.settings_store.data)

        response = _client.post(
            "/api/setup/complete",
            json=_full_wizard_payload(
                nordpoolArea="SE4",
                exportTimeWindows=[
                    {"start": "06:00", "end": "22:00", "spotFactor": True}
                ],
            ),
        )

        assert response.status_code == 422
        assert "export_time_windows[0].spot_factor" in response.json()["detail"]
        assert complete_controller.settings_store.data == before
        complete_controller.apply_discovered_config.assert_not_called()
        complete_controller.settings_store.save_all.assert_not_called()
        complete_controller.system.update_settings.assert_not_called()

    def test_price_fields_saved_without_markup_or_vat(self, complete_controller):
        """additionalCosts/taxReduction must be persisted even without markupRate/vatMultiplier."""
        payload = {"additionalCosts": 0.99, "taxReduction": 0.25}
        resp = _client.post("/api/setup/complete", json=payload)
        assert resp.status_code == 200
        call_args = complete_controller.settings_store.save_all.call_args[0][0]
        elec = call_args["electricity_price"]
        assert elec["additional_costs"] == 0.99
        assert elec["tax_reduction"] == 0.25

    # -- Energy provider persistence --

    def test_energy_provider_persisted(self, complete_controller):
        _client.post("/api/setup/complete", json=_full_wizard_payload())
        call_args = complete_controller.settings_store.save_all.call_args[0][0]
        ep = call_args["energy_provider"]
        assert ep["provider"] == "nordpool_official"

    def test_octopus_entities_persisted_when_provider_is_octopus(
        self, complete_controller
    ):
        payload = _full_wizard_payload(
            provider="octopus",
            octopusImportTodayEntity="sensor.octopus_import_today",
            octopusImportTomorrowEntity="sensor.octopus_import_tomorrow",
            octopusExportTodayEntity="sensor.octopus_export_today",
            octopusExportTomorrowEntity="sensor.octopus_export_tomorrow",
        )
        _client.post("/api/setup/complete", json=payload)
        call_args = complete_controller.settings_store.save_all.call_args[0][0]
        octopus = call_args["energy_provider"]["octopus"]
        assert octopus["import_today_entity"] == "sensor.octopus_import_today"
        assert octopus["export_tomorrow_entity"] == "sensor.octopus_export_tomorrow"

    # -- Inverter persistence --

    def test_inverter_platform_set_for_min(self, complete_controller):
        _client.post(
            "/api/setup/complete",
            json=_full_wizard_payload(inverterPlatform="growatt_server_min"),
        )
        call_args = complete_controller.settings_store.save_all.call_args[0][0]
        assert call_args["inverter"]["platform"] == "growatt_server_min"

    def test_inverter_platform_set_for_sph(self, complete_controller):
        _client.post(
            "/api/setup/complete",
            json=_full_wizard_payload(inverterPlatform="growatt_server_sph"),
        )
        call_args = complete_controller.settings_store.save_all.call_args[0][0]
        assert call_args["inverter"]["platform"] == "growatt_server_sph"

    def test_inverter_platform_set_for_solax(self, complete_controller):
        _client.post(
            "/api/setup/complete",
            json=_full_wizard_payload(inverterPlatform="solax_modbus_native"),
        )
        call_args = complete_controller.settings_store.save_all.call_args[0][0]
        assert call_args["inverter"]["platform"] == "solax_modbus_native"

    def test_inverter_platform_set_for_solax_modbus_growatt_min(
        self, complete_controller
    ):
        _client.post(
            "/api/setup/complete",
            json=_full_wizard_payload(inverterPlatform="solax_modbus_growatt_min"),
        )
        call_args = complete_controller.settings_store.save_all.call_args[0][0]
        assert call_args["inverter"]["platform"] == "solax_modbus_growatt_min"

    def test_inverter_platform_set_for_sph_modbus(self, complete_controller):
        _client.post(
            "/api/setup/complete",
            json=_full_wizard_payload(inverterPlatform="solax_modbus_growatt_sph"),
        )
        call_args = complete_controller.settings_store.save_all.call_args[0][0]
        assert call_args["inverter"]["platform"] == "solax_modbus_growatt_sph"

    def test_huawei_device_id_persisted_to_inverter_section(self, complete_controller):
        """Huawei device_id is stored on the generic inverter section, not a
        dedicated top-level section (mirrors the growatt migration target)."""
        _client.post(
            "/api/setup/complete",
            json=_full_wizard_payload(
                inverterPlatform="huawei_solar_luna2000",
                huaweiDeviceId="huawei-dev-456",
            ),
        )
        call_args = complete_controller.settings_store.save_all.call_args[0][0]
        assert call_args["inverter"]["platform"] == "huawei_solar_luna2000"
        assert call_args["inverter"]["device_id"] == "huawei-dev-456"

    def test_service_domain_override_persisted(self, complete_controller):
        """An install whose integration exposes the vendor services under its
        own domain (e.g. huawei_emma_management, PR #412) configures that
        here rather than needing a separate inverter platform."""
        _client.post(
            "/api/setup/complete",
            json=_full_wizard_payload(
                inverterPlatform="huawei_solar_luna2000",
                inverterServiceDomain="huawei_emma_management",
            ),
        )
        call_args = complete_controller.settings_store.save_all.call_args[0][0]
        assert call_args["inverter"]["service_domain"] == "huawei_emma_management"

    def test_malformed_service_domain_rejected(self, complete_controller):
        """The value is interpolated into /api/services/<domain>/<service>."""
        resp = _client.post(
            "/api/setup/complete",
            json=_full_wizard_payload(
                inverterPlatform="huawei_solar_luna2000",
                inverterServiceDomain="switch.some_entity",
            ),
        )
        assert resp.status_code == 422

    def test_growatt_inverter_type_not_written(self, complete_controller):
        """Setup should not write legacy growatt.inverter_type for any platform."""
        # Clear pre-existing legacy field to verify setup doesn't add it
        complete_controller.settings_store.data["growatt"] = {"device_id": "old-dev"}
        _client.post(
            "/api/setup/complete",
            json=_full_wizard_payload(inverterPlatform="growatt_server_sph"),
        )
        call_args = complete_controller.settings_store.save_all.call_args[0][0]
        assert "inverter_type" not in call_args.get("growatt", {})

    def test_growatt_section_not_written_without_device_id(self, complete_controller):
        _client.post(
            "/api/setup/complete",
            json=_full_wizard_payload(
                inverterPlatform="solax_modbus_native", growattDeviceId=None
            ),
        )
        call_args = complete_controller.settings_store.save_all.call_args[0][0]
        assert "growatt" not in call_args

    # -- Sensors --

    def test_sensors_persisted(self, complete_controller):
        _client.post("/api/setup/complete", json=_full_wizard_payload())
        call_args = complete_controller.settings_store.save_all.call_args[0][0]
        assert (
            call_args["sensors"]["growatt_server_min"]["battery_soc"]
            == "sensor.growatt_battery_soc"
        )

    def test_setup_complete_rejects_power_monitoring_without_phase_sensors(
        self, complete_controller
    ):
        """Completing the wizard with power monitoring on but phase-current
        sensors missing must fail with 422 — the server-side backstop for
        the same gap that let power_monitoring_enabled=True crash-loop in
        production (2026-08-07 debug bundle)."""
        complete_controller.settings_store.data["sensors"] = {
            "current_l1": "sensor.l1"  # L2/L3 missing
        }
        resp = _client.post(
            "/api/setup/complete",
            json={"powerMonitoringEnabled": True, "phaseCount": 3},
        )
        assert resp.status_code == 422

    def test_setup_complete_accepts_power_monitoring_with_nested_shared_sensors(
        self, complete_controller
    ):
        """A fresh install (empty settings store) submitting a realistic wizard
        payload with current_l1/l2/l3 correctly mapped under sensors.shared —
        the actual nested per-platform shape the real wizard always sends,
        see APISetupCompletePayload.sensors — must succeed. This is the
        golden path this whole plan exists to fix (Task 3's wizard
        auto-enables power monitoring exactly like this). The validation must
        flatten this nested shape via flatten_sensors(), not just check the
        already-persisted store, otherwise a brand-new install would 422 on
        its own first-ever setup_complete call."""
        complete_controller.settings_store.data["sensors"] = {}
        payload = _full_wizard_payload(
            sensors={
                "platform": "growatt_server_min",
                "growatt_server_min": {
                    "battery_soc": "sensor.growatt_battery_soc",
                    "pv_power": "sensor.growatt_pv_power",
                },
                "growatt_server_sph": {},
                "solax_modbus_growatt_min": {},
                "solax_modbus_growatt_sph": {},
                "solax_modbus_native": {},
                "shared": {
                    "current_l1": "sensor.current_l1",
                    "current_l2": "sensor.current_l2",
                    "current_l3": "sensor.current_l3",
                    "battery_charging_power_rate": "sensor.charge_rate",
                    # matches the base payload's "sensor" strategy (#558)
                    "48h_avg_grid_import": "sensor.avg_grid_import",
                },
            },
            powerMonitoringEnabled=True,
            phaseCount=3,
        )
        resp = _client.post("/api/setup/complete", json=payload)
        assert resp.status_code == 200
        call_args = complete_controller.settings_store.save_all.call_args[0][0]
        assert call_args["home"]["power_monitoring_enabled"] is True

    def test_rejects_invalid_sensor_entity_ids(self, complete_controller):
        payload = _full_wizard_payload(
            sensors={
                "platform": "growatt_server_min",
                "growatt_server_min": {"battery_soc": "BAD-FORMAT"},
                "growatt_server_sph": {},
                "solax_modbus_growatt_min": {},
                "solax_modbus_growatt_sph": {},
                "solax_modbus_native": {},
                "shared": {},
            }
        )
        resp = _client.post("/api/setup/complete", json=payload)
        assert resp.status_code == 422

    # -- Live system updates --

    def test_live_battery_update_sent(self, complete_controller):
        """Battery is sent snake_case — no camelCase translation (issue #197, #219)."""
        _client.post("/api/setup/complete", json=_full_wizard_payload())
        calls = complete_controller.system.update_settings.call_args_list
        battery_calls = [c for c in calls if "battery" in c[0][0]]
        assert len(battery_calls) >= 1
        sent = battery_calls[0][0][0]["battery"]
        assert sent["total_capacity"] == 30.0
        assert sent["max_charge_power_kw"] == 15.0

    def test_live_home_update_sent(self, complete_controller):
        """Home is sent snake_case — no camelCase translation (issue #197, #219)."""
        _client.post("/api/setup/complete", json=_full_wizard_payload())
        calls = complete_controller.system.update_settings.call_args_list
        home_calls = [c for c in calls if "home" in c[0][0]]
        assert len(home_calls) >= 1
        sent = home_calls[0][0][0]["home"]
        assert sent["default_hourly"] == 3.5
        assert sent["currency"] == "SEK"

    def test_live_price_update_sent(self, complete_controller):
        """Price is sent snake_case, unlike battery/home (issue #197)."""
        _client.post("/api/setup/complete", json=_full_wizard_payload())
        calls = complete_controller.system.update_settings.call_args_list
        price_calls = [c for c in calls if "price" in c[0][0]]
        assert len(price_calls) >= 1
        sent = price_calls[0][0][0]["price"]
        assert sent["vat_multiplier"] == 1.25

    def test_live_spot_multiplier_update_sent(self, complete_controller):
        """spotMultiplier/exportSpotMultiplier must reach the live system update,
        not just the persisted store — otherwise the optimizer keeps using the
        default 1.0 until the addon restarts."""
        payload = _full_wizard_payload(
            provider="entsoe",
            entsoeEntity="sensor.entsoe_average_electricity_price",
            spotMultiplier=1.0175,
            exportSpotMultiplier=1.018,
        )
        _client.post("/api/setup/complete", json=payload)
        calls = complete_controller.system.update_settings.call_args_list
        price_calls = [c for c in calls if "price" in c[0][0]]
        assert len(price_calls) >= 1
        sent = price_calls[0][0][0]["price"]
        assert sent["spot_multiplier"] == 1.0175
        assert sent["export_spot_multiplier"] == 1.018

    def test_live_energy_provider_update_sent(self, complete_controller):
        _client.post("/api/setup/complete", json=_full_wizard_payload())
        calls = complete_controller.system.update_settings.call_args_list
        ep_calls = [c for c in calls if "energy_provider" in c[0][0]]
        assert len(ep_calls) >= 1

    def test_inverter_platform_switched_live(self, complete_controller):
        _client.post(
            "/api/setup/complete",
            json=_full_wizard_payload(inverterPlatform="growatt_server_sph"),
        )
        complete_controller.system.switch_inverter_platform.assert_called_once_with(
            "growatt_server_sph"
        )

    def test_control_mode_persisted_for_solax_modbus_growatt_min(
        self, complete_controller
    ):
        _client.post(
            "/api/setup/complete",
            json=_full_wizard_payload(
                inverterPlatform="solax_modbus_growatt_min",
                inverterControlMode="vpp",
            ),
        )
        call_args = complete_controller.settings_store.save_all.call_args[0][0]
        assert call_args["inverter"]["control_mode"] == "vpp"

    def test_control_mode_switched_live_for_solax_modbus_growatt_min(
        self, complete_controller
    ):
        _client.post(
            "/api/setup/complete",
            json=_full_wizard_payload(
                inverterPlatform="solax_modbus_growatt_min",
                inverterControlMode="vpp",
            ),
        )
        complete_controller.system.switch_control_mode.assert_called_once_with("vpp")

    def test_control_mode_not_switched_live_for_other_platforms(
        self, complete_controller
    ):
        _client.post(
            "/api/setup/complete",
            json=_full_wizard_payload(
                inverterPlatform="growatt_server_min",
                inverterControlMode="tou",
            ),
        )
        complete_controller.system.switch_control_mode.assert_not_called()

    def test_control_mode_not_switched_live_for_solax_modbus_growatt_sph(
        self, complete_controller
    ):
        """GEN3 is already resolved to 'vpp' by switch_inverter_platform().

        A stale client-side 'tou' default (the wizard form's initial state)
        must not be re-applied via switch_control_mode() — the real
        BatterySystemManager rejects any control_mode other than 'vpp' for
        this platform and would raise, turning the wizard's last step into
        an HTTP 500 (regression: this Mock-based test suite couldn't catch
        it until the real E2E stack exercised the actual rejection logic).
        """
        _client.post(
            "/api/setup/complete",
            json=_full_wizard_payload(
                inverterPlatform="solax_modbus_growatt_sph",
                inverterControlMode="tou",
            ),
        )
        complete_controller.system.switch_control_mode.assert_not_called()

    def test_sensors_applied_to_ha_controller(self, complete_controller):
        _client.post("/api/setup/complete", json=_full_wizard_payload())
        assert (
            complete_controller.ha_controller.sensors["battery_soc"]
            == "sensor.growatt_battery_soc"
        )

    def test_empty_sensor_values_treated_as_unconfigured(self, complete_controller):
        """An empty-string sensor entity resolves as not configured."""
        payload = _full_wizard_payload(
            sensors={
                "platform": "growatt_server_min",
                "growatt_server_min": {"battery_soc": "sensor.batt", "pv_power": ""},
                "growatt_server_sph": {},
                "solax_modbus_growatt_min": {},
                "solax_modbus_growatt_sph": {},
                "solax_modbus_native": {},
                "shared": {},
            }
        )
        _client.post("/api/setup/complete", json=payload)
        assert (
            complete_controller.ha_controller.is_sensor_configured("pv_power") is False
        )

    def test_growatt_device_id_applied_to_ha_controller(self, complete_controller):
        _client.post("/api/setup/complete", json=_full_wizard_payload())
        assert complete_controller.ha_controller.growatt_device_id == "dev-123"

    def test_huawei_device_id_applied_to_ha_controller(self, complete_controller):
        _client.post(
            "/api/setup/complete",
            json=_full_wizard_payload(
                inverterPlatform="huawei_solar_luna2000",
                huaweiDeviceId="huawei-dev-456",
            ),
        )
        assert complete_controller.ha_controller.huawei_device_id == "huawei-dev-456"

    def test_scheduler_started(self, complete_controller):
        _client.post("/api/setup/complete", json=_full_wizard_payload())
        complete_controller.start_scheduler.assert_called_once()

    def test_health_check_rerun(self, complete_controller):
        _client.post("/api/setup/complete", json=_full_wizard_payload())
        complete_controller.system.refresh_health_check.assert_called()

    def test_discovered_config_applied(self, complete_controller):
        _client.post("/api/setup/complete", json=_full_wizard_payload())
        complete_controller.apply_discovered_config.assert_called_once_with(
            sensor_map={},
            nordpool_area="SE4",
            nordpool_config_entry_id="entry-abc",
            growatt_device_id="dev-123",
            huawei_device_id=None,
        )

    def test_discovered_config_applied_with_huawei_device_id(self, complete_controller):
        _client.post(
            "/api/setup/complete",
            json=_full_wizard_payload(huaweiDeviceId="huawei-dev-456"),
        )
        complete_controller.apply_discovered_config.assert_called_once_with(
            sensor_map={},
            nordpool_area="SE4",
            nordpool_config_entry_id="entry-abc",
            growatt_device_id="dev-123",
            huawei_device_id="huawei-dev-456",
        )

    # -- Partial payloads --

    def test_minimal_payload_succeeds(self, complete_controller):
        """Wizard with only sensors and no other settings should not crash."""
        resp = _client.post(
            "/api/setup/complete",
            json={"sensors": {"battery_soc": "sensor.batt"}},
        )
        assert resp.status_code == 200

    def test_no_battery_section_when_capacity_is_none(self, complete_controller):
        """If the wizard sends no battery fields, battery should not be in save_all."""
        payload = {"sensors": {"battery_soc": "sensor.batt"}}
        _client.post("/api/setup/complete", json=payload)
        call_args = complete_controller.settings_store.save_all.call_args[0][0]
        assert "battery" not in call_args

    def test_setup_complete_with_demo_mode(self, complete_controller):
        resp = _client.post(
            "/api/setup/complete",
            json={
                "sensors": {"platform": "growatt_server_min"},
                "totalCapacity": 10.0,
                "inverterPlatform": "growatt_server_min",
                "demoMode": True,
            },
        )
        assert resp.status_code == 200
        stored = complete_controller.settings_store.data.get("demo_mode", {})
        assert stored["enabled"] is True
        complete_controller.system.set_demo_mode.assert_called_with(True)


# ---------------------------------------------------------------------------
# Discovery locale persistence (#113)
# ---------------------------------------------------------------------------


def _make_discover_controller(store_data: dict) -> MagicMock:
    """Build a bess_controller mock for /api/setup/discover tests.

    The mock stores data mutably so save_section calls are visible in asserts.
    """
    ctrl = MagicMock()
    ctrl.settings_store.data = store_data

    def _get_section(name: str) -> dict:
        return dict(store_data.get(name, {}))

    def _save_section(name: str, data: dict) -> None:
        store_data[name] = dict(data)

    ctrl.settings_store.get_section.side_effect = _get_section
    ctrl.settings_store.save_section.side_effect = _save_section
    return ctrl


class TestDiscoverLocaleDefaults:
    """POST /api/setup/discover — locale-appropriate defaults (#113)."""

    def _run_discover(self, ctrl, integrations, registry=None):
        """Helper: mock HA calls and POST /api/setup/discover."""
        ha = ctrl.ha_controller
        ha.discover_integrations.return_value = (integrations, [])
        ha.fetch_entity_registry.return_value = [] if registry is None else registry
        ha.discover_sensors_from_registry.return_value = ({}, None, {})
        ha.discover_current_sensors.return_value = {}
        ha.discover_optional_sensors.return_value = {}
        ha.discover_octopus_entities.return_value = {}
        ha.ENTITY_SUFFIX_MAP = {}
        ha.SOLAX_GROWATT_MIN_SUFFIX_MAP = {}
        ha.SOLAX_GROWATT_SPH_SUFFIX_MAP = {}
        ha.SOLAX_NATIVE_SUFFIX_MAP = {}
        sys.modules["app"].bess_controller = ctrl
        return _client.post("/api/setup/discover")

    def test_octopus_only_persists_gbp_defaults(self):
        """Octopus-only discovery overwrites Swedish bootstrap defaults with UK values."""
        store = deepcopy(_PRE_EXISTING_STORE)
        store["home"]["currency"] = "SEK"
        store["electricity_price"]["vat_multiplier"] = 1.25
        store["electricity_price"]["additional_costs"] = 0.773
        store["electricity_price"]["tax_reduction"] = 0.1988
        store["energy_provider"]["provider"] = "nordpool_official"

        ctrl = _make_discover_controller(store)
        integrations = {
            "growatt_found": False,
            "growatt_device_id": None,
            "huawei_found": False,
            "solax_found": False,
            "nordpool_found": False,
            "nordpool_area": None,
            "nordpool_custom_area": None,
            "nordpool_custom_entity": None,
            "nordpool_config_entry_id": None,
            "octopus_found": True,
            "detected_inverter_platforms": [],
            "detected_phase_count": None,
            "currency": "GBP",
            "vat_multiplier": 1.0,
        }
        resp = self._run_discover(ctrl, integrations)
        assert resp.status_code == 200

        assert store["home"]["currency"] == "GBP"
        assert store["electricity_price"]["vat_multiplier"] == 1.0
        assert store["electricity_price"]["additional_costs"] == 0.0
        assert store["electricity_price"]["tax_reduction"] == 0.0
        assert store["energy_provider"]["provider"] == "octopus"

    def test_nordpool_discovery_does_not_clear_costs(self):
        """Nordpool discovery updates currency/vat but keeps additional_costs/tax_reduction."""
        store = deepcopy(_PRE_EXISTING_STORE)
        store["home"]["currency"] = "SEK"
        store["electricity_price"]["vat_multiplier"] = 1.25
        store["electricity_price"]["additional_costs"] = 0.773
        store["electricity_price"]["tax_reduction"] = 0.1988

        ctrl = _make_discover_controller(store)
        integrations = {
            "growatt_found": False,
            "growatt_device_id": None,
            "huawei_found": False,
            "solax_found": False,
            "nordpool_found": True,
            "nordpool_area": "SE3",
            "nordpool_custom_area": None,
            "nordpool_custom_entity": None,
            "nordpool_config_entry_id": "entry-123",
            "octopus_found": False,
            "detected_inverter_platforms": [],
            "detected_phase_count": None,
            "currency": "SEK",
            "vat_multiplier": 1.25,
        }
        resp = self._run_discover(ctrl, integrations)
        assert resp.status_code == 200

        # Currency and VAT unchanged (already correct)
        assert store["home"]["currency"] == "SEK"
        assert store["electricity_price"]["vat_multiplier"] == 1.25
        # Swedish cost fields preserved
        assert store["electricity_price"]["additional_costs"] == 0.773
        assert store["electricity_price"]["tax_reduction"] == 0.1988

    def test_norwegian_nordpool_updates_currency_preserves_costs(self):
        """Non-Swedish Nordpool updates currency but keeps cost fields as rough defaults."""
        store = deepcopy(_PRE_EXISTING_STORE)
        store["home"]["currency"] = "SEK"
        store["electricity_price"]["additional_costs"] = 0.773
        store["electricity_price"]["tax_reduction"] = 0.1988

        ctrl = _make_discover_controller(store)
        integrations = {
            "growatt_found": False,
            "growatt_device_id": None,
            "huawei_found": False,
            "solax_found": False,
            "nordpool_found": True,
            "nordpool_area": "NO1",
            "nordpool_custom_area": None,
            "nordpool_custom_entity": None,
            "nordpool_config_entry_id": "entry-456",
            "octopus_found": False,
            "detected_inverter_platforms": [],
            "detected_phase_count": None,
            "currency": "NOK",
            "vat_multiplier": 1.25,
        }
        resp = self._run_discover(ctrl, integrations)
        assert resp.status_code == 200

        assert store["home"]["currency"] == "NOK"
        # Cost fields kept — Swedish values are a rough approximation, better than zero
        assert store["electricity_price"]["additional_costs"] == 0.773
        assert store["electricity_price"]["tax_reduction"] == 0.1988

    def test_no_locale_hints_leaves_defaults_unchanged(self):
        """When discovery returns no currency/vat hints, store is untouched."""
        store = deepcopy(_PRE_EXISTING_STORE)
        original_currency = store["home"]["currency"]
        original_vat = store["electricity_price"]["vat_multiplier"]

        ctrl = _make_discover_controller(store)
        integrations = {
            "growatt_found": False,
            "growatt_device_id": None,
            "huawei_found": False,
            "solax_found": False,
            "nordpool_found": False,
            "nordpool_area": None,
            "nordpool_custom_area": None,
            "nordpool_custom_entity": None,
            "nordpool_config_entry_id": None,
            "octopus_found": False,
            "detected_inverter_platforms": [],
            "detected_phase_count": None,
            "currency": None,
            "vat_multiplier": None,
        }
        resp = self._run_discover(ctrl, integrations)
        assert resp.status_code == 200

        assert store["home"]["currency"] == original_currency
        assert store["electricity_price"]["vat_multiplier"] == original_vat

    def test_discover_optional_sensors_receives_entity_registry(self):
        """discover_optional_sensors must receive the entity registry (#218).

        The registry is already fetched in this endpoint for Octopus
        discovery; without passing it through, Solcast detection falls back
        to fragile entity_id substring matching that breaks on non-English
        HA locales.
        """
        store = deepcopy(_PRE_EXISTING_STORE)
        ctrl = _make_discover_controller(store)
        integrations = {
            "growatt_found": False,
            "growatt_device_id": None,
            "huawei_found": False,
            "solax_found": False,
            "nordpool_found": False,
            "nordpool_area": None,
            "nordpool_custom_area": None,
            "nordpool_custom_entity": None,
            "nordpool_config_entry_id": None,
            "octopus_found": False,
            "detected_inverter_platforms": [],
            "detected_phase_count": None,
            "currency": None,
            "vat_multiplier": None,
        }
        registry = [
            {
                "entity_id": "sensor.solpanel_prognos_idag",
                "platform": "solcast_solar",
                "unique_id": "abc_total_kwh_forecast_today",
            }
        ]

        resp = self._run_discover(ctrl, integrations, registry=registry)

        assert resp.status_code == 200
        ctrl.ha_controller.discover_optional_sensors.assert_called_once_with(
            [], registry
        )


class TestDiscoverForwardsInverterDetectionFlags:
    """POST /api/setup/discover must forward a detection flag for EVERY
    inverter platform the wizard shows (#621).

    `discover_integrations()` produces `huawei_found`, but the endpoint
    dropped it while forwarding the other three. The wizard's
    `DiscoveryResult` declares `huaweiFound: boolean` (non-optional), so the
    missing key surfaced as `undefined` rather than a type error, and the
    Huawei detection dot read grey for every user including a correctly
    detected stock `huawei_solar` install.

    Asserting the flag on `discover_integrations()` alone is what let this
    through — `test_scenario_discovery.py::...` already did that and passed.
    The gap is in the endpoint's payload, so that is what these assert.
    """

    def _run_discover(self, ctrl, integrations):
        ha = ctrl.ha_controller
        ha.discover_integrations.return_value = (integrations, [])
        ha.fetch_entity_registry.return_value = []
        ha.discover_sensors_from_registry.return_value = ({}, None, {})
        ha.discover_current_sensors.return_value = {}
        ha.discover_optional_sensors.return_value = {}
        ha.discover_octopus_entities.return_value = {}
        ha.ENTITY_SUFFIX_MAP = {}
        ha.SOLAX_GROWATT_MIN_SUFFIX_MAP = {}
        ha.SOLAX_GROWATT_SPH_SUFFIX_MAP = {}
        ha.SOLAX_NATIVE_SUFFIX_MAP = {}
        sys.modules["app"].bess_controller = ctrl
        return _client.post("/api/setup/discover")

    @staticmethod
    def _integrations(**overrides):
        base = {
            "growatt_found": False,
            "growatt_device_id": None,
            "huawei_found": False,
            "huawei_device_id": None,
            "solax_found": False,
            "solis_found": False,
            "nordpool_found": False,
            "nordpool_area": None,
            "nordpool_custom_area": None,
            "nordpool_custom_entity": None,
            "nordpool_config_entry_id": None,
            "octopus_found": False,
            "detected_inverter_platforms": [],
            "detected_phase_count": None,
            "currency": None,
            "vat_multiplier": None,
        }
        base.update(overrides)
        return base

    def test_every_platform_detection_flag_is_present_in_the_payload(self):
        """All four wizard platform tabs need their flag, not just three."""
        ctrl = _make_discover_controller(deepcopy(_PRE_EXISTING_STORE))
        resp = self._run_discover(ctrl, self._integrations())

        assert resp.status_code == 200
        body = resp.json()
        for key in ("growattFound", "solaxFound", "solisFound", "huaweiFound"):
            assert key in body, f"{key} missing from /api/setup/discover payload"

    def test_detected_huawei_is_reported_as_found(self):
        """A stock huawei_solar install must light the Huawei dot green."""
        ctrl = _make_discover_controller(deepcopy(_PRE_EXISTING_STORE))
        resp = self._run_discover(
            ctrl,
            self._integrations(
                huawei_found=True,
                huawei_device_id="dev-huawei-1",
                detected_inverter_platforms=["huawei_solar_luna2000"],
            ),
        )

        assert resp.status_code == 200
        assert resp.json()["huaweiFound"] is True

    def test_undetected_huawei_is_reported_as_not_found(self):
        """The reporter's case: EMMA integration, so the flag is False --
        False, not absent. The wizard must still be able to offer the tab.
        """
        ctrl = _make_discover_controller(deepcopy(_PRE_EXISTING_STORE))
        resp = self._run_discover(ctrl, self._integrations(huawei_found=False))

        assert resp.status_code == 200
        assert resp.json()["huaweiFound"] is False


class TestDiscoverReportsDisabledSensors:
    """POST /api/setup/discover must tell the wizard which sensors are
    unmapped because their entity is disabled in HA (#549).

    Without this the wizard cannot distinguish "no such entity" from
    "entity exists but is switched off", and the user is left to decode a
    runtime 404 that claims the sensor is missing.
    """

    def _run_discover(self, ctrl, platform_sensors, platform_disabled, platform):
        ha = ctrl.ha_controller
        ha.discover_integrations.return_value = (
            {
                "growatt_found": False,
                "growatt_device_id": None,
                "huawei_found": False,
                "solax_found": True,
                "nordpool_found": False,
                "nordpool_area": None,
                "nordpool_custom_area": None,
                "nordpool_custom_entity": None,
                "nordpool_config_entry_id": None,
                "octopus_found": False,
                "detected_inverter_platforms": ["solax_modbus_growatt_min"],
                "detected_phase_count": None,
                "currency": None,
                "vat_multiplier": None,
            },
            [],
        )
        ha.fetch_entity_registry.return_value = []
        ha.discover_sensors_from_registry.return_value = (
            platform_sensors,
            platform,
            platform_disabled,
        )
        ha.discover_current_sensors.return_value = {}
        ha.discover_optional_sensors.return_value = {}
        ha.discover_octopus_entities.return_value = {}
        ha.SOLAX_GROWATT_MIN_SUFFIX_MAP = {"soc": "battery_soc"}
        sys.modules["app"].bess_controller = ctrl
        return _client.post("/api/setup/discover")

    def test_disabled_sensors_returned_for_active_platform(self):
        """The reporter's exact case: solax_modbus ships Total * disabled."""
        ctrl = _make_discover_controller(deepcopy(_PRE_EXISTING_STORE))
        disabled = {
            "lifetime_import_from_grid": (
                "sensor.solaxgrowatt_inverter_total_grid_import"
            ),
            "lifetime_export_to_grid": (
                "sensor.solaxgrowatt_inverter_total_grid_export"
            ),
        }

        resp = self._run_discover(
            ctrl,
            {"solax_modbus_growatt_min": {"battery_soc": "sensor.soc"}},
            {"solax_modbus_growatt_min": disabled},
            "solax_modbus_growatt_min",
        )

        assert resp.status_code == 200
        assert resp.json()["disabledSensors"] == disabled

    def test_disabled_sensors_returned_per_platform(self):
        """The wizard lets the user switch inverter tabs, so the gate needs
        every platform's disabled set — not just the auto-detected one.

        The #549 reporter had both a Growatt cloud entry and a solax_modbus
        entry, so this is their configuration, not a hypothetical.
        """
        ctrl = _make_discover_controller(deepcopy(_PRE_EXISTING_STORE))
        per_platform = {
            "solax_modbus_growatt_min": {
                "lifetime_import_from_grid": "sensor.solax_total_grid_import"
            },
            "growatt_server_min": {
                "lifetime_solar_energy": "sensor.growatt_total_solar"
            },
        }

        resp = self._run_discover(
            ctrl,
            {
                "solax_modbus_growatt_min": {"battery_soc": "sensor.soc"},
                "growatt_server_min": {"battery_soc": "sensor.cloud_soc"},
            },
            per_platform,
            "solax_modbus_growatt_min",
        )

        assert resp.status_code == 200
        assert resp.json()["platformDisabledSensors"] == per_platform

    def test_disabled_sensors_empty_when_everything_enabled(self):
        ctrl = _make_discover_controller(deepcopy(_PRE_EXISTING_STORE))

        resp = self._run_discover(
            ctrl,
            {"solax_modbus_growatt_min": {"battery_soc": "sensor.soc"}},
            {"solax_modbus_growatt_min": {}},
            "solax_modbus_growatt_min",
        )

        assert resp.status_code == 200
        assert resp.json()["disabledSensors"] == {}


class TestDiscoverPricingDefaults:
    """POST /api/setup/discover must suggest provider-aware pricing defaults.

    Without this, the setup wizard has no way to pre-fill spotMultiplier for
    an auto-detected ENTSO-e provider — the user would have to know the
    Luminus-style 1.0175 factor and enter it manually.
    """

    def _run_discover(self, ctrl, integrations):
        ha = ctrl.ha_controller
        ha.discover_integrations.return_value = (integrations, [])
        ha.fetch_entity_registry.return_value = []
        ha.discover_sensors_from_registry.return_value = ({}, None, {})
        ha.discover_current_sensors.return_value = {}
        ha.discover_optional_sensors.return_value = {}
        ha.discover_octopus_entities.return_value = {}
        ha.ENTITY_SUFFIX_MAP = {}
        ha.SOLAX_GROWATT_MIN_SUFFIX_MAP = {}
        ha.SOLAX_GROWATT_SPH_SUFFIX_MAP = {}
        ha.SOLAX_NATIVE_SUFFIX_MAP = {}
        sys.modules["app"].bess_controller = ctrl
        return _client.post("/api/setup/discover")

    def _integrations(self, **overrides) -> dict:
        base = {
            "growatt_found": False,
            "growatt_device_id": None,
            "huawei_found": False,
            "solax_found": False,
            "nordpool_found": False,
            "nordpool_area": None,
            "nordpool_custom_area": None,
            "nordpool_custom_entity": None,
            "nordpool_config_entry_id": None,
            "octopus_found": False,
            "entsoe_found": False,
            "detected_inverter_platforms": [],
            "detected_phase_count": None,
            "currency": None,
            "vat_multiplier": None,
        }
        base.update(overrides)
        return base

    def test_entsoe_only_suggests_spot_multiplier_defaults(self):
        store = deepcopy(_PRE_EXISTING_STORE)
        ctrl = _make_discover_controller(store)
        integrations = self._integrations(entsoe_found=True)
        resp = self._run_discover(ctrl, integrations)
        assert resp.status_code == 200
        defaults = resp.json()["pricingDefaults"]
        assert defaults["spotMultiplier"] == 1.0175
        assert defaults["exportSpotMultiplier"] == 1.018

    def test_octopus_only_suggests_no_adjustment(self):
        store = deepcopy(_PRE_EXISTING_STORE)
        ctrl = _make_discover_controller(store)
        integrations = self._integrations(octopus_found=True)
        resp = self._run_discover(ctrl, integrations)
        assert resp.status_code == 200
        defaults = resp.json()["pricingDefaults"]
        assert defaults["spotMultiplier"] == 1.0
        assert defaults["exportSpotMultiplier"] == 1.0

    def test_nordpool_official_suggests_no_adjustment(self):
        store = deepcopy(_PRE_EXISTING_STORE)
        ctrl = _make_discover_controller(store)
        integrations = self._integrations(nordpool_config_entry_id="entry-123")
        resp = self._run_discover(ctrl, integrations)
        assert resp.status_code == 200
        defaults = resp.json()["pricingDefaults"]
        assert defaults["spotMultiplier"] == 1.0
        assert defaults["exportSpotMultiplier"] == 1.0


# ===========================================================================
# POST /api/setup/complete — demo mode TOU reinitialization
# ===========================================================================


class TestSetupCompleteRejectsUnusableProvider:
    """POST /api/setup/complete must refuse a provider it cannot read prices
    from (#549).

    The reporter finished the wizard with provider=nordpool_official and an
    empty config_entry_id because Home Assistant had no Nordpool integration
    at all.  Every optimization cycle then aborted with "No price data
    available".  Persisting that config is a silent failure — reject it.
    """

    @pytest.mark.parametrize(
        ("provider", "overrides"),
        [
            ("nordpool_official", {"nordpoolConfigEntryId": ""}),
            ("nordpool_hacs", {"nordpoolEntity": ""}),
            ("entsoe", {"entsoeEntity": ""}),
            ("octopus", {"octopusImportTodayEntity": ""}),
        ],
    )
    def test_provider_without_its_required_config_is_rejected(
        self, complete_controller, provider, overrides
    ):
        payload = _full_wizard_payload(provider=provider, **overrides)

        resp = _client.post("/api/setup/complete", json=payload)

        assert resp.status_code == 400
        assert provider in resp.json()["detail"]
        complete_controller.settings_store.save_all.assert_not_called()

    def test_provider_with_its_required_config_is_accepted(self, complete_controller):
        payload = _full_wizard_payload(
            provider="nordpool_hacs", nordpoolEntity="sensor.nordpool_kwh_se4"
        )

        resp = _client.post("/api/setup/complete", json=payload)

        assert resp.status_code == 200


class TestSetupCompleteRejectsUnusableConsumptionStrategy:
    """POST /api/setup/complete must refuse a consumption strategy it cannot
    read a forecast from (#558).

    The reporter's system had consumption_strategy="sensor" with no
    48h_avg_grid_import entity. Every optimization run aborted, no schedule
    was ever stored, and the dashboard sat on "Initializing" forever. The
    frontend now hides that combination, but the API is what actually
    persists it, so the guarantee has to live here too.
    """

    def _strip_48h(self, payload: dict) -> dict:
        payload["sensors"]["shared"].pop("48h_avg_grid_import", None)
        return payload

    def test_sensor_strategy_without_its_sensor_is_rejected(self, complete_controller):
        payload = self._strip_48h(_full_wizard_payload(consumptionStrategy="sensor"))

        resp = _client.post("/api/setup/complete", json=payload)

        assert resp.status_code == 422
        assert "48h_avg_grid_import" in resp.json()["detail"]
        complete_controller.settings_store.save_all.assert_not_called()

    def test_sensor_strategy_with_its_sensor_is_accepted(self, complete_controller):
        resp = _client.post(
            "/api/setup/complete",
            json=_full_wizard_payload(consumptionStrategy="sensor"),
        )

        assert resp.status_code == 200

    @pytest.mark.parametrize(
        "strategy",
        ["fixed", "ha_statistics", "load_power_7d_avg", "influxdb_7d_avg"],
    )
    def test_other_strategies_do_not_need_that_sensor(
        self, complete_controller, strategy
    ):
        """Only "sensor" has no fallback. ha_statistics and load_power_7d_avg
        degrade to the fixed profile and report it, so rejecting them here
        would invent a failure the optimizer does not have. The legacy id
        ``influxdb_7d_avg`` is still accepted (normalised to
        ``load_power_7d_avg``)."""
        payload = self._strip_48h(_full_wizard_payload(consumptionStrategy=strategy))

        resp = _client.post("/api/setup/complete", json=payload)

        assert resp.status_code == 200

    def test_unknown_strategy_is_rejected(self, complete_controller):
        """An unrecognised value otherwise persists fine and only surfaces
        later, as a ValueError from _get_consumption_profile on every run."""
        payload = _full_wizard_payload(consumptionStrategy="bogus_strategy")

        resp = _client.post("/api/setup/complete", json=payload)

        assert resp.status_code == 422
        assert "bogus_strategy" in resp.json()["detail"]
        complete_controller.settings_store.save_all.assert_not_called()


class TestSetupCompleteDemoMode:
    """setup/complete must delegate demo mode changes to system.set_demo_mode."""

    def test_disabling_demo_calls_set_demo_mode_false(self, complete_controller):
        """demoMode=False in wizard payload must call set_demo_mode(False)."""
        payload = _full_wizard_payload(demoMode=False)
        _client.post("/api/setup/complete", json=payload)
        complete_controller.system.set_demo_mode.assert_called_once_with(False)

    def test_enabling_demo_calls_set_demo_mode_true(self, complete_controller):
        """demoMode=True in wizard payload must call set_demo_mode(True)."""
        payload = _full_wizard_payload(demoMode=True)
        _client.post("/api/setup/complete", json=payload)
        complete_controller.system.set_demo_mode.assert_called_once_with(True)

    def test_absent_demo_mode_does_not_call_set_demo_mode(self, complete_controller):
        """No demoMode in payload must NOT call set_demo_mode."""
        payload = _full_wizard_payload()  # no demoMode key
        _client.post("/api/setup/complete", json=payload)
        complete_controller.system.set_demo_mode.assert_not_called()


class TestSetupCompleteModelInvariantsNotPersisted:
    """The wizard's atomic save must not persist a value the settings model
    rejects -- the same save-then-validate order as PATCH /api/settings left
    an unstartable bess_settings.json behind (#917)."""

    def test_rejected_safety_margin_is_not_persisted(
        self, complete_controller: MagicMock, wire_real_settings_models: Callable
    ) -> None:
        _, home = wire_real_settings_models(complete_controller)
        before = deepcopy(complete_controller.settings_store.data)

        resp = _client.post(
            "/api/setup/complete",
            json=_full_wizard_payload(safetyMarginFactor=0),
        )

        assert resp.status_code == 422
        assert "safety_margin" in resp.json()["detail"]
        complete_controller.settings_store.save_all.assert_not_called()
        assert complete_controller.settings_store.data == before
        assert home.safety_margin == 1.0
        complete_controller.system.switch_inverter_platform.assert_not_called()
