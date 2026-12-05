import logging
import math
from datetime import datetime

from .ha_api_controller import CONTROL_WRITE_FAILURE_CATEGORIES
from .runtime_failure_tracker import RuntimeFailure

logger = logging.getLogger(__name__)


def describe_failing_checks(component: dict) -> str:
    """Summarize the sub-check(s) that made a health-check component unhealthy.

    Returns e.g. "Battery Charging Power Rate
    (number.growatt_battery_charging_power_rate)", joining multiple failing
    sub-checks with "; ". Empty string if none are identifiable.
    """
    failing = [
        check
        for check in component.get("checks", [])
        if check.get("status") not in ("OK", None)
    ]
    parts = []
    for check in failing:
        entity_id = check.get("entity_id")
        parts.append(f"{check['name']} ({entity_id})" if entity_id else check["name"])
    return "; ".join(parts)


def resolve_component_device(
    component: dict, entity_to_device: dict, device_names: dict
) -> str:
    """Resolve the underlying device a health component reports about.

    Failing sub-checks resolve first (mirroring ``describe_failing_checks``'s
    ``status not in ("OK", None)`` filter): a component's checks span several
    underlying devices — e.g. Energy Monitoring reads smart-meter, PV-inverter
    and battery sensors — so a healthy first entry must not win over a failing
    one. If no failing sub-check carries a resolvable ``entity_id``, fall back
    to any resolvable sub-check; if none resolves (the component is not
    sensor-backed, or the registry maps are unavailable), fall back to the
    component's own name — unresolvable components group under that name,
    which is a data limit rather than a workaround.
    """
    checks = component.get("checks", [])
    failing = [check for check in checks if check.get("status") not in ("OK", None)]
    for check in failing:
        entity_id = check.get("entity_id")
        if entity_id and entity_id != "Not mapped":
            device_id = entity_to_device.get(entity_id)
            if device_id:
                return str(device_names.get(device_id, device_id))
    for check in checks:
        entity_id = check.get("entity_id")
        if entity_id and entity_id != "Not mapped":
            device_id = entity_to_device.get(entity_id)
            if device_id:
                return str(device_names.get(device_id, device_id))
    return str(component["name"])


def group_components_by_device(
    components: list[dict],
    entity_to_device: dict | None = None,
    device_names: dict | None = None,
) -> list[dict]:
    """Bucket health components by the underlying device they report about.

    Returns one dict per distinct device: ``device`` (the label), ordered
    ``component_names``, and each member's ``statuses``. Collapses the
    per-component banner spam from a single-device outage into one line per
    device; ``None`` registry maps are treated as empty so the helpers stay
    usable when the registry is unreachable.
    """
    entity_to_device = entity_to_device or {}
    device_names = device_names or {}
    groups: dict[str, dict] = {}
    for component in components:
        device = resolve_component_device(component, entity_to_device, device_names)
        group = groups.setdefault(
            device, {"device": device, "component_names": [], "statuses": []}
        )
        group["component_names"].append(component["name"])
        group["statuses"].append(component.get("status"))
    return list(groups.values())


def format_sensor_value_with_unit(value, method_name: str, controller) -> str:
    """Format sensor value with appropriate unit based on METHOD_SENSOR_MAP.

    Args:
        value: Raw sensor value
        method_name: Method name to look up unit info
        controller: Controller with METHOD_SENSOR_MAP

    Returns:
        Formatted string with unit (e.g., "20.0 %", "3.5 kWh")
    """
    if value is None:
        return "N/A"

    # Handle string values (like "List with 24 values")
    if isinstance(value, str):
        return value

    # Handle boolean values
    if isinstance(value, bool):
        return "Enabled" if value else "Disabled"

    # For numeric values, get unit from METHOD_SENSOR_MAP
    try:
        sensor_info = controller.METHOD_SENSOR_MAP.get(method_name, {})
        unit = sensor_info.get("unit", "")

        if isinstance(value, int | float):
            # Get precision from METHOD_SENSOR_MAP (centralized formatting rules)
            precision = sensor_info.get("precision", 2)  # Default to 2 decimal places

            # Use precision from sensor map with thousands separators
            formatted = f"{value:,.{precision}f}"
        else:
            formatted = str(value)

        return f"{formatted} {unit}" if unit else formatted

    except Exception:
        # Fallback if unit lookup fails
        return str(value)


def determine_health_status(
    health_check_results: list,
    working_sensors: int,
    required_methods: list[str],
) -> str:
    """Determine health check status based on required vs optional sensors.

    Args:
        health_check_results: List of health check results (after method calls)
        working_sensors: Count of working sensors (unused, kept for compatibility)
        required_methods: List of method names that are required.
            Methods not in this list are treated as optional.

    Returns:
        Status string: "OK", "WARNING", or "ERROR"
    """

    # Count required vs optional sensors that are actually working
    required_working = 0
    required_total = 0
    optional_working = 0
    optional_total = 0

    for check_result in health_check_results:
        method_name = check_result.get("method_name", "unknown")

        # Intentionally unconfigured sensors don't count toward health —
        # unless they're required, in which case being unmapped is itself
        # the failure and must count against required_total.
        if (
            check_result.get("status") == "SKIPPED"
            and method_name not in required_methods
        ):
            continue

        # A sensor is working if it has status "OK" after method call testing
        is_working = check_result.get("status") == "OK"

        if method_name in required_methods:
            required_total += 1
            if is_working:
                required_working += 1
        else:
            optional_total += 1
            if is_working:
                optional_working += 1

    # ERROR if required methods were specified but none are configured at all
    if required_methods and required_total == 0:
        return "ERROR"

    # ERROR if not all required sensors are working
    # WARNING if any optional sensor is not working
    # OK if all sensors are working
    if required_working < required_total:
        return "ERROR"
    elif optional_working < optional_total:
        return "WARNING"
    else:
        return "OK"


def perform_health_check(
    component_name: str,
    description: str,
    is_required: bool,
    controller,
    all_methods: list[str],
    required_methods: list[str] | None = None,
    empty_list_is_ok: set[str] | None = None,
) -> dict:
    """Generic health check function that can be used by any component.

    Severity is derived from ``is_required``:
    - ``is_required=True``  → all methods are required → failure → ERROR
    - ``is_required=False`` → all methods are optional  → failure → WARNING

    Args:
        component_name: Name of the component being checked
        description: Description of what the component does
        is_required: Whether this component is required for system operation.
            Also controls severity: required components show ERROR on failure,
            optional components show WARNING.
        controller: The controller instance with validate_methods_sensors method
        all_methods: List of all method names this component uses
        required_methods: Subset of ``all_methods`` that is required, for
            components where only some methods are load-bearing. Only
            meaningful with ``is_required=True``; defaults to all of them.
            Energy Prediction uses this: under the ``sensor`` consumption
            strategy the consumption sensor is mandatory while the solar
            forecast stays genuinely optional (#558).

    Returns:
        Health check result dictionary
    """
    if is_required:
        required_methods = (
            all_methods if required_methods is None else list(required_methods)
        )
        # A required method that is not also checked is never returned by
        # validate_methods_sensors, so required_total stays 0 and the
        # "specified but none configured" branch below reports ERROR for
        # something that was never looked at.
        unchecked = set(required_methods) - set(all_methods)
        if unchecked:
            raise ValueError(
                f"required_methods {sorted(unchecked)} are not in all_methods "
                f"for component '{component_name}'"
            )
    else:
        required_methods = []
    health_check = {
        "name": component_name,
        "description": description,
        "required": is_required,
        "status": "UNKNOWN",
        "checks": [],
        "last_run": datetime.now().isoformat(),
    }

    # Get sensor diagnostics for all methods
    sensor_diagnostics = controller.validate_methods_sensors(all_methods)
    working_sensors = 0

    for method_info in sensor_diagnostics:
        check_result = {
            "name": method_info.get("name", method_info.get("method_name", "Unknown")),
            "key": method_info.get("sensor_key", method_info.get("method_name")),
            "method_name": method_info.get("method_name"),
            "entity_id": method_info.get("entity_id", "Not mapped"),
            "status": "UNKNOWN",
            "rawValue": None,
            "displayValue": "N/A",
            "error": None,
        }

        method_name = method_info.get("method_name")
        if (
            method_info["status"] == "not_configured"
            and method_name not in required_methods
        ):
            # Sensor intentionally not configured by user — skip silently
            check_result.update(
                {
                    "status": "SKIPPED",
                    "error": "Not configured",
                    "displayValue": "Not configured",
                }
            )
            health_check["checks"].append(check_result)
            continue

        if method_info["status"] == "ok" or method_info["status"] == "not_configured":
            # A required method whose primary sensor mapping is missing may
            # still succeed: some methods (e.g. get_load_consumption_lifetime)
            # derive their value from other sensors when the direct one isn't
            # configured, so the pre-check's "not_configured" verdict on the
            # primary sensor doesn't necessarily mean the method itself fails.
            # Test the actual method
            try:
                method = getattr(controller, method_info["method_name"])
                value = method()

                # Handle different return types
                if isinstance(value, list):
                    # Handle list values (like predictions)
                    if len(value) == 0:
                        # For most list sensors an empty reading means the
                        # source produced nothing and something is wrong. For
                        # a few it is the normal answer — the consumption
                        # overlay declares nothing on an ordinary day — so
                        # those are named by the caller rather than warned on.
                        empty_is_fine = (
                            empty_list_is_ok is not None
                            and method_name in empty_list_is_ok
                        )
                        check_result.update(
                            {
                                "status": "OK" if empty_is_fine else "WARNING",
                                "error": None if empty_is_fine else "Empty list",
                                "rawValue": value,
                                "displayValue": (
                                    "None declared" if empty_is_fine else "Empty list"
                                ),
                            }
                        )
                    else:
                        nan_count = sum(
                            1 for v in value if isinstance(v, float) and math.isnan(v)
                        )
                        if nan_count == 0:
                            display_value = f"List with {len(value)} values"
                            check_result.update(
                                {
                                    "status": "OK",
                                    "rawValue": value,
                                    "displayValue": display_value,
                                }
                            )
                            working_sensors += 1
                        else:
                            check_result.update(
                                {
                                    "status": "WARNING",
                                    "error": f"List contains {nan_count}/{len(value)} NaN values",
                                    "rawValue": value,
                                    "displayValue": "Contains NaN",
                                }
                            )
                elif value is not None:
                    if isinstance(value, int | float) and math.isnan(value):
                        check_result.update(
                            {
                                "status": "WARNING",
                                "error": "Sensor returns NaN value",
                                "rawValue": value,
                                "displayValue": "NaN",
                            }
                        )
                    elif value >= 0:
                        display_value = format_sensor_value_with_unit(
                            value, method_info.get("method_name"), controller
                        )
                        check_result.update(
                            {
                                "status": "OK",
                                "rawValue": value,
                                "displayValue": display_value,
                            }
                        )
                        working_sensors += 1
                    else:
                        # Negative values might be valid for some sensors (e.g., discharge power)
                        display_value = format_sensor_value_with_unit(
                            value, method_info.get("method_name"), controller
                        )
                        check_result.update(
                            {
                                "status": "OK",
                                "rawValue": value,
                                "displayValue": display_value,
                            }
                        )
                        working_sensors += 1
                else:
                    check_result.update(
                        {
                            "status": "WARNING",
                            "error": "Method returned None",
                            "rawValue": None,
                            "displayValue": "N/A",
                        }
                    )
            except Exception as e:
                check_result.update(
                    {
                        "status": "ERROR",
                        "error": f"Method call failed: {e!s}",
                        "rawValue": None,
                        "displayValue": "N/A",
                    }
                )
        else:
            # Distinguish between temporarily unavailable and truly broken
            if method_info["status"] in ("entity_unavailable",):
                check_result.update(
                    {
                        "status": "WARNING",
                        "error": method_info.get("error", "Entity unavailable"),
                        "rawValue": None,
                        "displayValue": "Unavailable",
                    }
                )
            else:
                check_result.update(
                    {
                        "status": "ERROR",
                        "error": method_info.get("error", "Unknown error"),
                        "rawValue": None,
                        "displayValue": "N/A",
                    }
                )
        health_check["checks"].append(check_result)

    # Determine overall status using the generic method
    status = determine_health_status(
        health_check["checks"], working_sensors, required_methods
    )
    health_check["status"] = status

    return health_check


def _control_write_check(active_failures: list[RuntimeFailure]) -> dict:
    """Battery Control sub-check: are the inverter's control writes landing?

    A failure stays active until the next successful write to the same target
    (or a user dismissal), so this reports writes failing now, not ones that
    failed once and have since recovered.
    """
    failing = [
        f for f in active_failures if f.category in CONTROL_WRITE_FAILURE_CATEGORIES
    ]
    check = {"name": "Control Writes", "entity_id": None}
    if not failing:
        return {**check, "status": "OK", "message": "Writes accepted"}
    latest = max(failing, key=lambda f: f.timestamp)
    count = sum(f.occurrence_count for f in failing)
    return {
        **check,
        "status": "ERROR",
        "error": (
            f"{count} rejected write(s), last at "
            f"{latest.timestamp:%Y-%m-%d %H:%M}: {latest.operation} - "
            f"{latest.error_message}"
        ),
    }


def run_system_health_checks(system_manager):
    """Run all health checks across the system.

    Args:
        system_manager: BatterySystemManager instance

    Returns:
        dict: Complete health check results
    """
    all_component_checks = []

    # Collect health check results from each component in priority order
    # All health check methods consistently return lists

    # 1. Price Manager (Electricity Price) - fundamental input for optimization
    price_checks = system_manager._price_manager.check_health()
    all_component_checks.extend(price_checks)

    # 2. Inverter Controller (Battery Control) - core control system
    inverter_checks = system_manager._inverter_controller.check_health(
        system_manager._controller
    )
    # A platform's own probes are reads, and reads can pass while HA rejects
    # every write (#948). Whether writes land is observed once, in the HA write
    # path, for every platform -- so it is judged here, not in each controller.
    write_check = _control_write_check(
        system_manager._runtime_failure_tracker.get_active_failures()
    )
    for component in inverter_checks:
        component["checks"].append(write_check)
        if write_check["status"] == "ERROR":
            component["status"] = "ERROR"
    all_component_checks.extend(inverter_checks)

    # 3. & 4. SensorCollector (Battery Monitoring + Energy Monitoring) - operational sensors
    active_consumption_strategy = system_manager.home_settings.consumption_strategy
    sensor_collector_health = system_manager.sensor_collector.check_health(
        active_consumption_strategy
    )
    all_component_checks.extend(sensor_collector_health)

    # 5. Power Monitor (Power Monitoring) - real-time power flow tracking
    if (
        system_manager.home_settings.power_monitoring_enabled
        and not system_manager.realtime_fuse_guard_supported
    ):
        # Enabled, but the platform cannot throttle the charge rate (#901):
        # only the DP's planning cap protects the fuse, and it plans against
        # forecast load. Say so here rather than "Disabled". OK, not WARNING:
        # it is a fixed platform property, not a fault, and every WARNING
        # component reaches the dashboard banner on every page open (#911).
        # The Fuse Protection card in Settings carries the warning.
        unavailable = (
            "Planning-only. Real-time fuse protection is unavailable on this inverter "
            "platform/control mode (no charge-rate control). Only the "
            "day-ahead schedule keeps grid import under the fuse, against "
            "forecast load — lower the Safety Margin in Settings → Home to "
            "leave headroom for load the forecast misses."
        )
        power_checks = [
            {
                "name": "Power Monitoring",
                "description": "Monitors home power consumption and adapts battery charging",
                "required": False,
                "status": "OK",
                "checks": [
                    {
                        "name": "Power Monitor Status",
                        "entity_id": None,
                        "status": "OK",
                        # message, not error: the System Health page renders
                        # `error` a second time in red as "Error: ...".
                        "message": unavailable,
                    }
                ],
                "last_run": datetime.now().isoformat(),
            }
        ]
    elif system_manager._power_monitor is not None:
        power_checks = system_manager._power_monitor.check_health()
    else:
        power_checks = [
            {
                "name": "Power Monitoring",
                "description": "Monitors home power consumption and adapts battery charging",
                "required": False,
                "status": "OK",
                "checks": [
                    {
                        "name": "Power Monitor Status",
                        "entity_id": None,
                        "status": "OK",
                        "error": "Disabled — enable power monitoring in Settings → Home",
                    }
                ],
                "last_run": datetime.now().isoformat(),
            }
        ]
    all_component_checks.extend(power_checks)

    # 6. Discharge Control (EV charger integration) — optional, only checked when configured
    if system_manager._controller.sensors.get("discharge_inhibit"):
        discharge_check = perform_health_check(
            component_name="Discharge Control",
            description="Prevents battery discharge while EV is charging",
            is_required=False,
            controller=system_manager._controller,
            all_methods=["get_discharge_inhibit_active"],
        )
        all_component_checks.append(discharge_check)

    # Failure statistics from runtime tracker
    failure_stats = system_manager._runtime_failure_tracker.get_failure_stats()

    # Wrap results with metadata
    return {
        "timestamp": datetime.now().isoformat(),
        "system_mode": "demo" if system_manager._controller.test_mode else "normal",
        "checks": all_component_checks,
        "failure_stats": failure_stats,
    }
