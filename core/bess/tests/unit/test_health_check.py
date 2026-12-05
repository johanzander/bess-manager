"""Regression tests for perform_health_check()/determine_health_status()'s
handling of required-but-unmapped sensors (see TODO.md "Health check silently
skips genuinely-required-but-unmapped sensors")."""

from typing import Any, ClassVar
from unittest.mock import MagicMock

import pytest
import requests

from core.bess.ha_api_controller import HomeAssistantAPIController
from core.bess.health_check import (
    determine_health_status,
    perform_health_check,
    run_system_health_checks,
)
from core.bess.runtime_failure_tracker import RuntimeFailureTracker
from core.bess.settings_store import SettingsStore


class _FakeController:
    """Minimal stand-in for a real inverter/sensor controller."""

    METHOD_SENSOR_MAP: ClassVar[dict] = {}

    def __init__(
        self, method_status: dict[str, str], method_values: dict | None = None
    ):
        self._method_status = method_status
        self._method_values = method_values or {}

    def validate_methods_sensors(self, method_list: list) -> list:
        return [
            {
                "name": method,
                "method_name": method,
                "sensor_key": method,
                "entity_id": None,
                "status": self._method_status[method],
            }
            for method in method_list
        ]

    def get_battery_soc(self):
        return self._method_values.get("get_battery_soc", 50.0)

    def get_grid_power(self):
        return self._method_values.get("get_grid_power")

    def get_load_consumption_lifetime(self):
        return self._method_values.get("get_load_consumption_lifetime")


def test_determine_health_status_errors_on_required_sensor_marked_skipped():
    """One required sensor works and one required sensor is unmapped
    (SKIPPED). The unmapped one must not be silently excluded from the
    required-total count just because its status happens to be SKIPPED —
    otherwise the working sensor alone makes required_working==required_total
    and the missing required sensor goes unreported."""
    results = [
        {"method_name": "get_battery_soc", "status": "OK"},
        {"method_name": "get_grid_power", "status": "SKIPPED"},
    ]

    status = determine_health_status(
        results,
        working_sensors=1,
        required_methods=["get_battery_soc", "get_grid_power"],
    )

    assert status == "ERROR"


def test_perform_health_check_errors_when_required_sensor_is_unmapped():
    """perform_health_check(is_required=True, ...) must report ERROR, not OK,
    when one required sensor works but another required sensor is entirely
    unmapped (not_configured) and genuinely has no value to report."""
    controller = _FakeController(
        {"get_battery_soc": "ok", "get_grid_power": "not_configured"}
    )

    result = perform_health_check(
        component_name="Battery Monitoring",
        description="test",
        is_required=True,
        controller=controller,
        all_methods=["get_battery_soc", "get_grid_power"],
    )

    assert result["status"] == "ERROR"


def test_perform_health_check_ok_when_required_sensor_unmapped_but_derivable():
    """A required sensor whose primary mapping is not_configured can still
    succeed via an internal fallback (e.g. get_load_consumption_lifetime
    deriving from solar + grid sensors on platforms with no direct load
    register, such as solax_modbus_native or solis_modbus). The pre-check's
    "not_configured" verdict on the primary mapping must not short-circuit
    into a false ERROR when the method itself returns a real value."""
    controller = _FakeController(
        {"get_battery_soc": "ok", "get_load_consumption_lifetime": "not_configured"},
        method_values={"get_load_consumption_lifetime": 12.3},
    )

    result = perform_health_check(
        component_name="Energy Monitoring",
        description="test",
        is_required=True,
        controller=controller,
        all_methods=["get_battery_soc", "get_load_consumption_lifetime"],
    )

    assert result["status"] == "OK"


def test_perform_health_check_still_skips_unmapped_optional_sensor():
    """Optional (is_required=False) unmapped sensors keep reporting OK —
    only required sensors should escalate to ERROR."""
    controller = _FakeController({"get_battery_soc": "not_configured"})

    result = perform_health_check(
        component_name="Optional Component",
        description="test",
        is_required=False,
        controller=controller,
        all_methods=["get_battery_soc"],
    )

    assert result["status"] == "OK"


def test_perform_health_check_ok_when_required_sensor_configured_and_working():
    controller = _FakeController({"get_battery_soc": "ok"})

    result = perform_health_check(
        component_name="Battery Monitoring",
        description="test",
        is_required=True,
        controller=controller,
        all_methods=["get_battery_soc"],
    )

    assert result["status"] == "OK"


def test_run_system_health_checks_omits_influxdb_historical_data_component() -> None:
    """The InfluxDB historical-data probe was removed once the read path moved
    to HA Recorder (#722): a torn-down InfluxDB add-on is now the expected
    post-migration state, so probing it only produced a misleading warning.
    run_system_health_checks() must no longer emit that component at all."""
    system_manager = MagicMock()
    system_manager._price_manager.check_health.return_value = []
    system_manager._inverter_controller.check_health.return_value = []
    system_manager.sensor_collector.check_health.return_value = []
    system_manager._power_monitor = None
    system_manager._controller.sensors.get.return_value = None
    system_manager._runtime_failure_tracker.get_failure_stats.return_value = {}

    result = run_system_health_checks(system_manager)

    component_names = [component["name"] for component in result["checks"]]
    assert "Historical Data Access" not in component_names


def _power_monitoring_component(
    *, enabled: bool, guard_supported: bool, monitor: object | None
) -> dict[str, Any]:
    system_manager = MagicMock()
    system_manager._price_manager.check_health.return_value = []
    system_manager._inverter_controller.check_health.return_value = []
    system_manager.sensor_collector.check_health.return_value = []
    system_manager._controller.sensors.get.return_value = None
    system_manager._runtime_failure_tracker.get_failure_stats.return_value = {}
    system_manager.home_settings.power_monitoring_enabled = enabled
    system_manager.realtime_fuse_guard_supported = guard_supported
    system_manager._power_monitor = monitor

    result = run_system_health_checks(system_manager)
    (component,) = [c for c in result["checks"] if c["name"] == "Power Monitoring"]
    return dict(component)


def test_power_monitoring_explains_planning_only_without_a_dashboard_warning() -> None:
    """#901: fuse protection enabled on a platform without per-period
    charge-rate control (Growatt VPP, SPH, SolaX, Huawei, Solis) gets only the
    day-ahead planning cap. Health must say so -- not "Disabled", which
    contradicts the user's setting.

    #911: but it is a fixed property of the platform, not a fault, so it must
    not be WARNING: every WARNING component reaches the dashboard banner,
    which showed it on every page open as a "sensor configuration" problem.
    The Fuse Protection card in Settings carries the actionable warning."""
    component = _power_monitoring_component(
        enabled=True, guard_supported=False, monitor=None
    )
    assert component["status"] == "OK"
    (check,) = component["checks"]
    assert check["status"] == "OK"
    assert "Planning-only" in check["message"]
    assert "Disabled" not in check["message"]
    # The System Health page renders any `error` in red as "Error: ...".
    assert "error" not in check


def test_power_monitoring_reports_planning_only_even_if_a_monitor_object_exists() -> (
    None
):
    """Health follows the platform capability, not the monitor object's
    existence: a monitor adjust_charging_power never calls protects nothing."""
    monitor = MagicMock()
    component = _power_monitoring_component(
        enabled=True, guard_supported=False, monitor=monitor
    )
    assert "Planning-only" in component["checks"][0]["message"]
    monitor.check_health.assert_not_called()


def test_power_monitoring_reports_disabled_when_user_turned_it_off() -> None:
    component = _power_monitoring_component(
        enabled=False, guard_supported=False, monitor=None
    )
    assert component["status"] == "OK"
    assert "Disabled" in component["checks"][0]["error"]


def test_power_monitoring_reports_the_monitor_when_the_guard_runs() -> None:
    monitor = MagicMock()
    monitor.check_health.return_value = [
        {"name": "Power Monitoring", "status": "OK", "checks": []}
    ]
    component = _power_monitoring_component(
        enabled=True, guard_supported=True, monitor=monitor
    )
    monitor.check_health.assert_called_once()
    assert component["status"] == "OK"


# ── Battery Control reflects rejected control writes (#953) ──────────────────


def _ha_controller() -> HomeAssistantAPIController:
    store = SettingsStore()
    store.data["sensors"] = {}
    ctrl = HomeAssistantAPIController(
        ha_url="http://ha.local:8123",
        token="test-token",
        settings_store=store,
        service_domain="growatt_server",
    )
    ctrl.max_attempts = 1
    ctrl.retry_base_delay = 0
    ctrl.failure_tracker = RuntimeFailureTracker()
    return ctrl


def _post_rejects(ctrl: HomeAssistantAPIController) -> None:
    post = MagicMock(side_effect=requests.HTTPError("500 Server Error"))
    post.__name__ = "post"
    ctrl.session.post = post  # type: ignore[method-assign]


def _post_accepts(ctrl: HomeAssistantAPIController) -> None:
    resp = MagicMock()
    resp.status_code = 200
    resp.content = b""
    resp.headers = {"content-type": "text/plain"}
    post = MagicMock(return_value=resp)
    post.__name__ = "post"
    ctrl.session.post = post  # type: ignore[method-assign]


def _battery_control(ctrl: HomeAssistantAPIController) -> dict[str, Any]:
    """Run the real aggregator over a platform whose own probes all pass --
    the #948 shape: every entity read worked, so Battery Control said OK."""
    system_manager = MagicMock()
    system_manager._controller = ctrl
    system_manager._runtime_failure_tracker = ctrl.failure_tracker
    system_manager._price_manager.check_health.return_value = []
    system_manager._inverter_controller.check_health.return_value = [
        {
            "name": "Battery Control",
            "description": "Controls battery charging and discharging schedule",
            "required": True,
            "status": "OK",
            "checks": [{"name": "Charge Stop SOC", "status": "OK"}],
        }
    ]
    system_manager.sensor_collector.check_health.return_value = []
    system_manager._power_monitor = None
    system_manager.home_settings.power_monitoring_enabled = False

    result = run_system_health_checks(system_manager)
    (component,) = [c for c in result["checks"] if c["name"] == "Battery Control"]
    return dict(component)


def test_rejected_tou_write_turns_battery_control_error_until_a_write_lands() -> None:
    """#948/#953: HA rejected every update_time_segment for days while health
    said OK, because Battery Control only probed entity reads."""
    ctrl = _ha_controller()
    _post_rejects(ctrl)
    with pytest.raises(requests.HTTPError):
        ctrl._service_call_with_retry("growatt_server", "update_time_segment")

    component = _battery_control(ctrl)
    assert component["status"] == "ERROR"
    assert any(
        c["status"] == "ERROR" and "500 Server Error" in c["error"]
        for c in component["checks"]
    )

    _post_accepts(ctrl)
    ctrl._service_call_with_retry("growatt_server", "update_time_segment")

    assert _battery_control(ctrl)["status"] == "OK"


def test_rejected_select_write_turns_battery_control_error() -> None:
    """The modbus/SolaX/Solis/Huawei schedules are written through select,
    time and button entities, which are control writes too."""
    ctrl = _ha_controller()
    _post_rejects(ctrl)
    with pytest.raises(requests.HTTPError):
        ctrl._service_call_with_retry(
            "select", "select_option", entity_id="select.tou_mode", option="x"
        )

    assert _battery_control(ctrl)["status"] == "ERROR"


def test_failed_price_fetch_leaves_battery_control_ok() -> None:
    ctrl = _ha_controller()
    _post_rejects(ctrl)
    with pytest.raises(requests.HTTPError):
        ctrl._service_call_with_retry("nordpool", "get_prices_for_date")

    assert _battery_control(ctrl)["status"] == "OK"
