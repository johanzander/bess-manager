"""Unified persistent settings store for BESS Manager.

All operational settings (battery, home, electricity_price, energy_provider,
growatt, sensors) are stored in /data/bess_settings.json, which is owned and
managed by this add-on.  InfluxDB credentials are the only settings that remain
in the HA Supervisor-controlled /data/options.json.

On first boot the store migrates existing settings from options.json so existing
users are not affected by the transition.
"""

import errno
import json
import logging
import os
import tempfile
from typing import Any

logger = logging.getLogger(__name__)

SETTINGS_PATH = "/data/bess_settings.json"

# Top-level sections that live in bess_settings.json (not options.json).
OWNED_SECTIONS = (
    "home",
    "battery",
    "electricity_price",
    "energy_provider",
    "growatt",
    "inverter",
    "sensors",
    "ai_analyst",
    "demo_mode",
    "force_mode",
    "dashboard",
)

# All valid inverter platform IDs.
VALID_PLATFORMS = (
    "growatt_server_min",
    "growatt_server_sph",
    "solax_modbus_growatt_min",
    "solax_modbus_growatt_sph",
    "solax_modbus_native",
    "solis_modbus",
    "huawei_solar_luna2000",
)

# Sensor keys that are shared across all platforms (not inverter-specific).
SHARED_SENSOR_KEYS = frozenset(
    {
        "solar_forecast_today",
        "solar_forecast_tomorrow",
        "48h_avg_grid_import",
        "consumption_overlay",
        "peak_shaving_month_peak",
        "current_l1",
        "current_l2",
        "current_l3",
        "discharge_inhibit",
        "weather_entity",
    }
)

# Control strategies for solax_modbus_growatt_min/solax_modbus_growatt_sph.
# GEN4 (solax_modbus_growatt_min) supports both; GEN3
# (solax_modbus_growatt_sph) has no working TOU path, so "vpp" is its only
# real choice (see issue #118).
VALID_CONTROL_MODES = ("tou", "vpp")

# The HA integration domain each platform's *vendor* service calls target.
# Only two platforms make any: huawei_solar.set_tou_periods and the
# growatt_server TOU/AC-charge services. Every other service call BESS makes
# infers its domain from the entity_id prefix (number vs input_number, switch
# vs select) — these two target a device, so there is no prefix to read.
# "" means the platform drives entities directly and calls no vendor service.
# Overridable per install via inverter.service_domain, for integrations that
# expose the same services under a different domain name (PR #412).
PLATFORM_SERVICE_DOMAIN = {
    "growatt_server_min": "growatt_server",
    "growatt_server_sph": "growatt_server",
    "solax_modbus_growatt_min": "",
    "solax_modbus_growatt_sph": "",
    "solax_modbus_native": "",
    "solis_modbus": "",
    "huawei_solar_luna2000": "huawei_solar",
}

# Sign convention for platforms exposing grid power as a single signed sensor
# instead of separate import/export entities. Unlike PLATFORM_SERVICE_DOMAIN,
# this is a fixed hardware/integration fact, not something an install can
# override — except for the platforms in GRID_POWER_POLARITY_OVERRIDABLE.
# "" (the default for any platform not listed) means the platform
# has no signed-shared-sensor split to perform — every other consumer reads
# import_power/export_power independently as always.
#
# "import_positive": positive raw value = importing from grid, negative = exporting.
# "export_positive": positive raw value = exporting to grid, negative = importing.
PLATFORM_GRID_POWER_POLARITY = {
    "solis_modbus": "import_positive",  # Grid Power Net register 33263/33264
    "huawei_solar_luna2000": "export_positive",  # power_meter_active_power (#438)
}

# Platforms whose grid sensor is whatever entity the user mapped, so the sign
# is the entity's, not the platform's: a Huawei EMMA feed-in sensor reads
# import-positive where the separate power meter is export-positive (#818).
# inverter.grid_power_polarity overrides the PLATFORM_GRID_POWER_POLARITY
# default for these; Solis stays a fixed register fact.
GRID_POWER_POLARITY_OVERRIDABLE = frozenset({"huawei_solar_luna2000"})
VALID_GRID_POWER_POLARITIES = ("import_positive", "export_positive")

# Same idea, one layer down: platforms exposing BATTERY power as a single
# signed register instead of separate charge/discharge entities (#542). Also a
# fixed integration fact, not install-overridable. "" (the default) means the
# platform publishes two real entities and needs no split.
#
# "charge_positive": positive raw value = charging, negative = discharging.
#
# Both listed platforms are charge_positive, verified against their register
# definitions:
#   solax_modbus           plugin_solax.py key="battery_power_charge",
#                          REGISTER_S16, register 0x16 — no discharge key
#                          exists anywhere in the integration.
#   huawei_solar_luna2000  huawei-solar-lib registers.py:1193,
#                          STORAGE_CHARGE_DISCHARGE_POWER: I32Register("W", 1,
#                          37765). Reg 37765 itself documents no sign, but its
#                          writable twin — reg 47321, "Battery charge and
#                          discharge power", same INT32/W/gain 1 — states the
#                          vendor convention in Huawei's SUN2000MA Modbus
#                          Interface Definitions (Issue 08, 2024-11-07):
#                          "> 0: charging; < 0: discharging". evcc's
#                          huawei-sun2000-hybrid template independently
#                          corroborates it, reading 37765 with scale: -1 to
#                          reach its own positive=discharging convention.
PLATFORM_BATTERY_POWER_POLARITY = {
    "solax_modbus_native": "charge_positive",
    "huawei_solar_luna2000": "charge_positive",
}

# The two sensor keys backed by each single signed entity, in
# (mapped_key, derived_key) order: the integration publishes only the first,
# and the second is pointed at the same entity so HAApiController's split can
# derive it. See apply_signed_pair_aliases.
_SIGNED_PAIRS = (
    (PLATFORM_GRID_POWER_POLARITY, "import_power", "export_power"),
    (
        PLATFORM_BATTERY_POWER_POLARITY,
        "battery_charge_power",
        "battery_discharge_power",
    ),
)


def apply_signed_pair_aliases(platform: str, sensors: dict) -> dict:
    """Point a single signed entity's missing counterpart key at that entity.

    Solis and Huawei publish grid power as one signed register, and native
    SolaX and Huawei publish battery power the same way (#475, #542). The
    split lives in HAApiController and is gated on BOTH keys resolving to the
    same entity, so the counterpart has to be mapped for it to fire at all.

    Which platforms are single-signed is a fixed integration fact — the
    polarity maps above — so the pairing is derived here, on every read of a
    per-platform sensor map, rather than only when discovery writes it. A
    settings file persisted before the pairing existed otherwise leaves the
    split silently off forever: charge power reads back negative while
    discharging and discharge power reads back None, with no error anywhere
    (#604). The legacy flat shape carries no platform, so it is not aliased —
    ``_migrate_schema`` converts it to the per-platform shape for every
    platform in ``VALID_PLATFORMS``, which is a superset of both polarity
    maps.

    An explicitly mapped counterpart is never overwritten — a user who mapped
    a real second entity keeps two independent readings, which is exactly what
    the split predicate's ``charge_entity == discharge_entity`` check honours.

    Mutates and returns ``sensors``.
    """
    for polarity_map, mapped_key, derived_key in _SIGNED_PAIRS:
        if not polarity_map.get(platform, ""):
            continue
        if sensors.get(mapped_key) and not sensors.get(derived_key):
            sensors[derived_key] = sensors[mapped_key]
    return sensors


def flatten_sensors(sensors: dict) -> dict:
    """Flatten a per-platform sensors dict into a flat sensor_key -> entity_id dict.

    Handles both storage shapes:
    - Legacy flat format (no "platform" key): returned as-is (string values only).
    - Per-platform format: {"platform": <id>, "shared": {...}, "<platform>": {...}}
      -> shared sensors merged with the active platform's sensors (platform wins
      on key collision).

    Shared module-level logic so both ``SettingsStore.get_active_sensors`` and
    any caller validating a not-yet-persisted payload (e.g. the setup wizard's
    ``sensors`` field, which is always in the per-platform shape) can flatten
    consistently instead of assuming the flat shape.
    """
    if not isinstance(sensors, dict):
        return {}

    # Legacy flat format (no "platform" key) — return as-is
    if "platform" not in sensors:
        return {k: v for k, v in sensors.items() if isinstance(v, str)}

    platform = sensors.get("platform", "")
    platform_sensors = sensors.get(platform, {})
    shared_sensors = sensors.get("shared", {})

    result = {}
    if isinstance(shared_sensors, dict):
        result.update(shared_sensors)
    if isinstance(platform_sensors, dict):
        result.update(platform_sensors)
    return apply_signed_pair_aliases(platform, result)


class SettingsStore:
    """Read/write /data/bess_settings.json with atomic writes.

    The in-memory representation mirrors the JSON structure exactly so callers
    can treat ``store.data`` as a plain dict.
    """

    def __init__(self) -> None:
        self.data: dict = {}
        self._use_direct_write: bool = False  # set after first EBUSY
        # Stored values load() could not use and replaced with a default, as
        # messages for the user. Reported on the dashboard by BESSController.
        self.replaced_values: list[str] = []

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def load(self, options: dict) -> None:
        """Load settings, migrating from options.json on first boot.

        Args:
            options: Full contents of /data/options.json (provided by HA
                     Supervisor).  Used only when bess_settings.json is absent
                     or empty (first-boot migration).
        """
        if os.path.exists(SETTINGS_PATH):
            loaded = self._read()
            if loaded:
                self.data = loaded
                logger.info(
                    "Loaded settings from %s (%d sections)",
                    SETTINGS_PATH,
                    len(self.data),
                )
                self._migrate_schema()
                # Always overlay sensors/discovery from options if bess_settings
                # has empty sensors (handles wizard flow after fresh migration).
                self._overlay_discovered(options)
                return

        # First boot: migrate from options.json
        logger.info("bess_settings.json absent or empty — migrating from options.json")
        self.data = self._migrate_from_options(options)
        self._migrate_schema()  # normalise any legacy field names copied from options.json
        self._write(self.data)
        logger.info(
            "Migration complete: wrote %d sections to %s",
            len(self.data),
            SETTINGS_PATH,
        )

    def get_section(self, name: str) -> dict:
        """Return a copy of a settings section dict.

        Args:
            name: Section key (e.g. 'battery', 'sensors').

        Returns:
            Dict copy of that section (empty dict if missing).
        """
        return dict(self.data.get(name, {}))

    def save_section(self, name: str, data: dict) -> None:
        """Persist a single section atomically.

        Args:
            name: Section key.
            data: New section contents (replaces existing).
        """
        self.data[name] = dict(data)
        self._write(self.data)
        logger.info("Saved settings section '%s'", name)

    def save_all(self, data: dict) -> None:
        """Replace all owned sections atomically.

        Args:
            data: Full settings dict (may contain only owned sections).
        """
        for section in OWNED_SECTIONS:
            if section in data:
                self.data[section] = dict(data[section])
        self._write(self.data)
        logger.info("Saved all settings to %s", SETTINGS_PATH)

    def get_service_domain(self) -> str:
        """Return the HA integration domain for this install's vendor service calls.

        ``inverter.service_domain`` is an override: when empty (the normal
        case, and the state of every install predating the field) the
        configured platform's standard domain from PLATFORM_SERVICE_DOMAIN
        applies. Returns "" for platforms that make no vendor service calls
        and for an unconfigured install.
        """
        inverter = self.data.get("inverter", {})
        override = str(inverter.get("service_domain", "") or "").strip()
        if override:
            return override
        return PLATFORM_SERVICE_DOMAIN.get(inverter.get("platform", ""), "")

    def get_grid_power_polarity(self) -> str:
        """Return the sign convention for this platform's grid power sensor.

        "" for platforms with separate import/export entities (no split
        needed) and for an unconfigured install. Fixed per platform —
        see PLATFORM_GRID_POWER_POLARITY — except on the platforms in
        GRID_POWER_POLARITY_OVERRIDABLE, where a non-empty
        ``inverter.grid_power_polarity`` wins (#818).
        """
        inverter = self.data.get("inverter", {})
        platform = inverter.get("platform", "")
        override: str = inverter.get("grid_power_polarity", "")
        if override and platform in GRID_POWER_POLARITY_OVERRIDABLE:
            if override not in VALID_GRID_POWER_POLARITIES:
                raise ValueError(
                    f"inverter.grid_power_polarity must be one of "
                    f"{VALID_GRID_POWER_POLARITIES}, got {override!r}"
                )
            return override
        return PLATFORM_GRID_POWER_POLARITY.get(platform, "")

    def get_battery_power_polarity(self) -> str:
        """Return the sign convention for this platform's battery power sensor.

        "" for platforms with separate charge/discharge entities (no split
        needed) and for an unconfigured install. Not user-overridable —
        see PLATFORM_BATTERY_POWER_POLARITY.
        """
        inverter = self.data.get("inverter", {})
        return PLATFORM_BATTERY_POWER_POLARITY.get(inverter.get("platform", ""), "")

    def get_active_sensors(self) -> dict:
        """Return a flat sensor dict merging the active platform's sensors with shared sensors.

        Internal consumers (scheduler, controllers) call this to get a flat
        dict of sensor_key → entity_id without needing to know about the
        per-platform storage structure.
        """
        return flatten_sensors(self.data.get("sensors", {}))

    def apply_discovered(
        self,
        sensor_map: dict,
        nordpool_area: str | None = None,
        nordpool_config_entry_id: str | None = None,
        growatt_device_id: str | None = None,
        huawei_device_id: str | None = None,
    ) -> None:
        """Merge auto-discovered values into the store and persist.

        Sensors: non-empty discovered values always overwrite existing ones so
        that re-running discovery can correct previously wrong entity IDs.
        Empty strings are ignored so that a partial discovery run does not
        erase sensors that were already configured.

        Nordpool area, config_entry_id, and Growatt/Huawei device_id are
        additive: they are only written when the field is currently empty.

        Args:
            sensor_map: Mapping of bess_sensor_key -> entity_id.
            nordpool_area: Nordpool price area (e.g. ``"SE4"``).
            nordpool_config_entry_id: HA config entry UUID for Nordpool.
            growatt_device_id: HA device registry ID for the Growatt device.
            huawei_device_id: HA device registry ID for the Huawei battery
                device.
        """
        sensors = dict(self.data.get("sensors", {}))

        # Per-platform format: route each sensor to the correct sub-dict
        if "platform" in sensors:
            platform = sensors.get("platform", "")
            for key, entity_id in sensor_map.items():
                if not entity_id:
                    continue
                if key in SHARED_SENSOR_KEYS:
                    shared = dict(sensors.get("shared", {}))
                    shared[key] = entity_id
                    sensors["shared"] = shared
                else:
                    plat_dict = dict(sensors.get(platform, {}))
                    plat_dict[key] = entity_id
                    sensors[platform] = plat_dict
        else:
            # Legacy flat format
            for key, entity_id in sensor_map.items():
                if entity_id:
                    sensors[key] = entity_id

        self.data["sensors"] = sensors

        # Nordpool area — always update when discovery provides a value
        if nordpool_area:
            price = dict(self.data.get("electricity_price", {}))
            price["area"] = nordpool_area
            self.data["electricity_price"] = price

        # Nordpool config_entry_id — always update when discovery provides a value
        # (previous guard blocked updates when a stale/mock value existed)
        if nordpool_config_entry_id:
            ep = dict(self.data.get("energy_provider", {}))
            nordpool_official = dict(ep.get("nordpool_official", {}))
            nordpool_official["config_entry_id"] = nordpool_config_entry_id
            ep["nordpool_official"] = nordpool_official
            self.data["energy_provider"] = ep

        # Growatt device_id — always update when discovery provides a value
        if growatt_device_id:
            growatt = dict(self.data.get("growatt", {}))
            growatt["device_id"] = growatt_device_id
            self.data["growatt"] = growatt

        # Huawei device_id — always update when discovery provides a value.
        # Stored in the generic "inverter" section's device_id field (the
        # current pattern for non-legacy platforms; growatt's own legacy
        # device_id is migrated into inverter.device_id by _migrate_schema).
        if huawei_device_id:
            inverter = dict(self.data.get("inverter", {}))
            inverter["device_id"] = huawei_device_id
            self.data["inverter"] = inverter

        self._write(self.data)
        logger.info("Persisted discovered config (%d sensors)", len(sensor_map))

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _read(self) -> dict:
        """Read bess_settings.json, returning empty dict on error."""
        try:
            with open(SETTINGS_PATH, encoding="utf-8") as f:
                return json.load(f)
        except OSError as e:
            logger.warning("Could not read %s: %s", SETTINGS_PATH, e)
            return {}

    def _write(self, data: dict) -> None:
        """Write data to bess_settings.json via a temp file.

        Attempts an atomic rename first.  Some container filesystems (overlayfs,
        CIFS) return EBUSY on rename — in that case fall back to a direct
        overwrite.  Once EBUSY is seen the fallback is used for all subsequent
        writes so the failing syscall is not retried every time.
        """
        data_dir = os.path.dirname(SETTINGS_PATH)
        tmp_path: str | None = None
        try:
            fd, tmp_path = tempfile.mkstemp(dir=data_dir, suffix=".json")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            if self._use_direct_write:
                self._copy_and_remove(tmp_path)
            else:
                try:
                    os.replace(tmp_path, SETTINGS_PATH)
                except OSError as e:
                    if e.errno != errno.EBUSY:
                        raise
                    logger.warning(
                        "os.replace EBUSY on %s — switching to direct write for all future saves",
                        SETTINGS_PATH,
                    )
                    self._use_direct_write = True
                    self._copy_and_remove(tmp_path)
        except OSError as e:
            logger.error("Failed to write %s: %s", SETTINGS_PATH, e)
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            raise

    def _copy_and_remove(self, tmp_path: str) -> None:
        """Overwrite SETTINGS_PATH with tmp_path content, then delete tmp_path."""
        with open(tmp_path, encoding="utf-8") as src:
            content = src.read()
        with open(SETTINGS_PATH, "w", encoding="utf-8") as dst:
            dst.write(content)
        os.unlink(tmp_path)

    @staticmethod
    def _migrate_from_options(options: dict) -> dict:
        """Extract owned sections from options.json into a settings dict.

        Falls back to bootstrap defaults (from core constants) when options
        contains no operational sections — i.e. on a fresh installation before
        the setup wizard has run.

        Args:
            options: Full /data/options.json contents.

        Returns:
            Dict containing only OWNED_SECTIONS extracted from options.
        """
        result: dict = {}
        for section in OWNED_SECTIONS:
            if section in options:
                result[section] = dict(options[section])

        if not result:
            result = SettingsStore._bootstrap_defaults()
            logger.info("No operational settings found — applying bootstrap defaults")

        return result

    @staticmethod
    def _bootstrap_defaults() -> dict:
        """Minimal default settings for first boot before the setup wizard runs.

        Values are sourced from core/bess/settings.py constants so there is a
        single source of truth.  The wizard overwrites these with the user's
        actual values.
        """
        from core.bess.settings import (
            ADDITIONAL_COSTS,
            BATTERY_CHARGE_CYCLE_COST,
            BATTERY_MAX_CHARGE_DISCHARGE_POWER_KW,
            BATTERY_MAX_SOC,
            BATTERY_MIN_SOC,
            BATTERY_STORAGE_SIZE_KWH,
            DEFAULT_AREA,
            DEFAULT_CURRENCY,
            EXPORT_SPOT_MULTIPLIER,
            FREE_IMPORT_PRICE,
            HOME_HOURLY_CONSUMPTION_KWH,
            HOUSE_MAX_FUSE_CURRENT_A,
            HOUSE_VOLTAGE_V,
            MARKUP_RATE,
            POWER_DOWN_EXPORT_KW,
            POWER_DOWN_EXPORT_MINUTES,
            SAFETY_MARGIN_FACTOR,
            SPOT_MULTIPLIER,
            TAX_REDUCTION,
            USE_ACTUAL_PRICE,
            VAT_MULTIPLIER,
        )

        return {
            "battery": {
                "total_capacity": BATTERY_STORAGE_SIZE_KWH,
                "min_soc": BATTERY_MIN_SOC,
                "max_soc": BATTERY_MAX_SOC,
                "max_charge_power_kw": BATTERY_MAX_CHARGE_DISCHARGE_POWER_KW,
                "max_discharge_power_kw": BATTERY_MAX_CHARGE_DISCHARGE_POWER_KW,
                "cycle_cost_per_kwh": BATTERY_CHARGE_CYCLE_COST,
            },
            "home": {
                "default_hourly": HOME_HOURLY_CONSUMPTION_KWH,
                "currency": DEFAULT_CURRENCY,
                "consumption_strategy": "fixed",
                "max_fuse_current": HOUSE_MAX_FUSE_CURRENT_A,
                "voltage": HOUSE_VOLTAGE_V,
                "safety_margin": SAFETY_MARGIN_FACTOR,
                "phase_count": 1,
                "power_monitoring_enabled": False,
                "fuse_limits_export": False,
            },
            "electricity_price": {
                "markup_rate": MARKUP_RATE,
                "vat_multiplier": VAT_MULTIPLIER,
                "additional_costs": ADDITIONAL_COSTS,
                "tax_reduction": TAX_REDUCTION,
                "area": DEFAULT_AREA,
                "spot_multiplier": SPOT_MULTIPLIER,
                "export_spot_multiplier": EXPORT_SPOT_MULTIPLIER,
                "use_actual_price": USE_ACTUAL_PRICE,
                "grid_tariff_hourly": [],
                "grid_tariff_summer_hourly": [],
            },
            "energy_provider": {
                "provider": "nordpool_official",
                "nordpool_official": {"config_entry_id": ""},
                "nordpool_hacs": {"entity": ""},
                "octopus": {
                    "free_import_price": FREE_IMPORT_PRICE,
                    "power_up_calendar_entity": "",
                    "power_down_enabled": False,
                    "power_down_calendar_entity": "",
                    "power_down_export_kw": POWER_DOWN_EXPORT_KW,
                    "power_down_export_minutes": POWER_DOWN_EXPORT_MINUTES,
                    "power_down_events_entity": "",
                },
                "entsoe": {"entity": ""},
                "price_forecast": {"entity": ""},
            },
            "growatt": {"device_id": ""},
            "inverter": {
                "platform": "",
                "device_id": "",
                "control_mode": "tou",
                "service_domain": "",
                "grid_power_polarity": "",
            },
            "sensors": {
                "platform": "",
                "growatt_server_min": {},
                "growatt_server_sph": {},
                "solax_modbus_growatt_min": {},
                "solax_modbus_growatt_sph": {},
                "solax_modbus_native": {},
                "shared": {},
            },
            "demo_mode": {"enabled": False},
            "force_mode": {"mode": None, "activated_at": None},
            "dashboard": {"show_force_mode": False},
        }

    def _migrate_schema(self) -> None:
        """Add missing keys and normalize field names introduced in newer schema versions.

        Called after loading bess_settings.json so that old files are silently
        upgraded in place.  Values are sourced from core constants so there is a
        single source of truth.
        """
        from core.bess.settings import (
            BATTERY_CHARGE_CYCLE_COST,
            BATTERY_DEFAULT_CHARGING_POWER_RATE,
            BATTERY_EFFICIENCY_CHARGE,
            BATTERY_EFFICIENCY_DISCHARGE,
            EXPORT_SPOT_MULTIPLIER,
            FREE_IMPORT_PRICE,
            INVERTER_AC_POWER_MARGIN,
            INVERTER_MAX_AC_POWER_KW,
            INVERTER_RATED_POWER_KW,
            POWER_DOWN_EXPORT_KW,
            POWER_DOWN_EXPORT_MINUTES,
            SPOT_MULTIPLIER,
            USE_ACTUAL_PRICE,
            is_usable_battery_efficiency,
        )

        changed = False

        battery = self.data.get("battery")
        if isinstance(battery, dict):
            # Rename: max_charge_discharge_power → max_charge_power_kw + max_discharge_power_kw
            if (
                "max_charge_discharge_power" in battery
                and "max_charge_power_kw" not in battery
            ):
                power = battery.pop("max_charge_discharge_power")
                battery["max_charge_power_kw"] = power
                battery["max_discharge_power_kw"] = power
                logger.info(
                    "Schema migration: renamed max_charge_discharge_power → max_charge_power_kw/max_discharge_power_kw = %s",
                    power,
                )
                changed = True

            # Rename: cycle_cost → cycle_cost_per_kwh
            if "cycle_cost" in battery and "cycle_cost_per_kwh" not in battery:
                battery["cycle_cost_per_kwh"] = battery.pop("cycle_cost")
                logger.info(
                    "Schema migration: renamed cycle_cost → cycle_cost_per_kwh = %s",
                    battery["cycle_cost_per_kwh"],
                )
                changed = True

            # Drop: min_action_profit_threshold.  The DP's profit-threshold
            # gate was removed in the Bellman-optimality guardrail refactor,
            # and the field is gone from BatterySettings.
            #
            # Not load-bearing for startup: build_system_settings() filters the
            # battery section to BATTERY_MODEL_ATTRS (derived from the
            # dataclass), so a leftover key is dropped there and never reaches
            # BatterySettings.update().  This strip is hygiene — bess_settings.json
            # is user-visible and hand-editable, and a key that silently does
            # nothing invites someone to tune it.
            if battery.pop("min_action_profit_threshold", None) is not None:
                logger.info(
                    "Schema migration: removed obsolete battery.min_action_profit_threshold"
                )
                changed = True

            # Add missing fields with defaults
            for key, default in (
                ("cycle_cost_per_kwh", BATTERY_CHARGE_CYCLE_COST),
                ("charging_power_rate", BATTERY_DEFAULT_CHARGING_POWER_RATE),
                ("efficiency_charge", BATTERY_EFFICIENCY_CHARGE),
                ("efficiency_discharge", BATTERY_EFFICIENCY_DISCHARGE),
                ("inverter_max_ac_power_kw", INVERTER_MAX_AC_POWER_KW),
                ("inverter_ac_power_margin", INVERTER_AC_POWER_MARGIN),
                ("inverter_rated_power_kw", INVERTER_RATED_POWER_KW),
            ):
                if key not in battery:
                    battery[key] = default
                    logger.info("Schema migration: added battery.%s = %s", key, default)
                    changed = True

            # The Battery form labelled these "%" but stored the number as
            # typed, so 97 was saved for 97 %. BatterySettings.update() rejects
            # that now, which would stop BESS from starting (#1010).
            for key, default in (
                ("efficiency_charge", BATTERY_EFFICIENCY_CHARGE),
                ("efficiency_discharge", BATTERY_EFFICIENCY_DISCHARGE),
            ):
                stored = battery[key]
                is_number = isinstance(stored, int | float)
                if is_number and is_usable_battery_efficiency(stored):
                    continue
                if is_number and is_usable_battery_efficiency(stored / 100):
                    battery[key] = stored / 100
                    logger.warning(
                        "Schema migration: battery.%s was saved as a percentage, %s → %s",
                        key,
                        stored,
                        battery[key],
                    )
                else:
                    battery[key] = default
                    message = (
                        f"The saved battery {key} ({stored}) is not a usable "
                        f"efficiency and was replaced with the default, "
                        f"{default:.0%}. Check it in Settings → Battery."
                    )
                    self.replaced_values.append(message)
                    logger.error("Schema migration: %s", message)
                changed = True

            if changed:
                self.data["battery"] = battery

        home = self.data.get("home")
        if isinstance(home, dict):
            # Rename: consumption → default_hourly  (matches HomeSettings attribute name)
            if "consumption" in home and "default_hourly" not in home:
                home["default_hourly"] = home.pop("consumption")
                logger.info(
                    "Schema migration: renamed home.consumption → home.default_hourly = %s",
                    home["default_hourly"],
                )
                changed = True

            # Rename: safety_margin_factor → safety_margin  (matches HomeSettings attribute name)
            if "safety_margin_factor" in home and "safety_margin" not in home:
                home["safety_margin"] = home.pop("safety_margin_factor")
                logger.info(
                    "Schema migration: renamed home.safety_margin_factor → home.safety_margin = %s",
                    home["safety_margin"],
                )
                changed = True

            if changed:
                self.data["home"] = home

        # --- electricity_price: spot_multiplier / export_spot_multiplier /
        #     use_actual_price / grid_tariff_hourly / grid_tariff_summer_hourly ---
        # Added after these fields were introduced on PriceSettings; without a
        # default, build_system_settings() would raise ValueError at startup
        # for any config written before this migration existed.
        price = self.data.get("electricity_price")
        if isinstance(price, dict):
            price_defaults: list[tuple[str, Any]] = [
                ("spot_multiplier", SPOT_MULTIPLIER),
                ("export_spot_multiplier", EXPORT_SPOT_MULTIPLIER),
                ("use_actual_price", USE_ACTUAL_PRICE),
                ("grid_tariff_hourly", []),
                ("grid_tariff_summer_hourly", []),
            ]
            for key, default in price_defaults:
                if key not in price:
                    price[key] = default
                    logger.info(
                        "Schema migration: added electricity_price.%s = %s",
                        key,
                        default,
                    )
                    changed = True

            if changed:
                self.data["electricity_price"] = price

        ep = self.data.get("energy_provider")
        if isinstance(ep, dict):
            # Migrate legacy "nordpool" key → "nordpool_hacs"
            nordpool = ep.get("nordpool")
            if isinstance(nordpool, dict):
                # Rename: today_entity + tomorrow_entity → entity (single sensor)
                if "today_entity" in nordpool and "entity" not in nordpool:
                    nordpool["entity"] = nordpool.pop("today_entity")
                    nordpool.pop("tomorrow_entity", None)
                    logger.info(
                        "Schema migration: renamed nordpool.today_entity → nordpool.entity = %s",
                        nordpool["entity"],
                    )
                ep["nordpool_hacs"] = nordpool
                del ep["nordpool"]
                if ep.get("provider") == "nordpool":
                    ep["provider"] = "nordpool_hacs"
                self.data["energy_provider"] = ep
                changed = True

            # Added with the price forecast (#927); BatterySystemManager reads it
            # strictly. An empty entity means no forecast.
            if "price_forecast" not in ep:
                ep["price_forecast"] = {"entity": ""}
                logger.info("Schema migration: added energy_provider.price_forecast")
                changed = True

            # Added with the Octoplus free-import overlay; BatterySystemManager
            # reads both strictly for the octopus provider. An empty calendar
            # entity means the overlay is not configured.
            octopus = ep.get("octopus")
            if isinstance(octopus, dict):
                octopus_defaults: tuple[tuple[str, float | str | bool], ...] = (
                    ("free_import_price", FREE_IMPORT_PRICE),
                    ("power_up_calendar_entity", ""),
                    ("power_down_enabled", False),
                    ("power_down_calendar_entity", ""),
                    ("power_down_export_kw", POWER_DOWN_EXPORT_KW),
                    ("power_down_export_minutes", POWER_DOWN_EXPORT_MINUTES),
                    ("power_down_events_entity", ""),
                )
                for octopus_key, octopus_default in octopus_defaults:
                    if octopus_key not in octopus:
                        octopus[octopus_key] = octopus_default
                        logger.info(
                            "Schema migration: added energy_provider.octopus.%s = %r",
                            octopus_key,
                            octopus_default,
                        )
                        changed = True

        growatt = self.data.get("growatt")
        if isinstance(growatt, dict):
            from api_conversion import LEGACY_INVERTER_PLATFORM_MAP

            old_type = growatt.get("inverter_type", "")
            inverter = dict(self.data.get("inverter", {}))
            if (
                old_type
                and not inverter.get("platform")
                and old_type in LEGACY_INVERTER_PLATFORM_MAP
            ):
                platform = LEGACY_INVERTER_PLATFORM_MAP[old_type]
                inverter["platform"] = platform
                if not inverter.get("device_id") and growatt.get("device_id"):
                    inverter["device_id"] = growatt["device_id"]
                self.data["inverter"] = inverter
                logger.info(
                    "Schema migration: growatt.inverter_type=%s → inverter.platform=%s",
                    old_type,
                    platform,
                )
                changed = True

        # Add missing inverter.control_mode. GEN3 (solax_modbus_growatt_sph)
        # has no working TOU path, so it defaults straight to "vpp" (see
        # issue #118); every other existing install defaults to "tou" so
        # nobody's working setup silently changes control strategy.
        inverter = self.data.get("inverter")
        if isinstance(inverter, dict) and "control_mode" not in inverter:
            inverter["control_mode"] = (
                "vpp"
                if inverter.get("platform") == "solax_modbus_growatt_sph"
                else "tou"
            )
            self.data["inverter"] = inverter
            logger.info(
                "Schema migration: added inverter.control_mode = %s",
                inverter["control_mode"],
            )
            changed = True

        # Migrate flat sensors → per-platform structure
        sensors = self.data.get("sensors")
        if isinstance(sensors, dict) and "platform" not in sensors:
            # Flat format — migrate to per-platform structure.
            # Determine the active platform from the inverter section.
            inverter = self.data.get("inverter", {})
            platform = inverter.get("platform", "")
            if platform and platform in VALID_PLATFORMS:
                new_sensors: dict = {"platform": platform}
                shared: dict = {}
                platform_dict: dict = {}
                for key, value in sensors.items():
                    if key in SHARED_SENSOR_KEYS:
                        shared[key] = value
                    else:
                        platform_dict[key] = value
                new_sensors[platform] = platform_dict
                new_sensors["shared"] = shared
                self.data["sensors"] = new_sensors
                logger.info(
                    "Schema migration: flat sensors → per-platform (%s: %d sensors, shared: %d)",
                    platform,
                    len(platform_dict),
                    len(shared),
                )
                changed = True

        # --- Huawei discharge-stop SOC repoint (existing installs) ---
        # battery_discharge_stop_soc used to be mapped to the grid-charge
        # cutoff register (storage_grid_charge_cutoff_state_of_charge) — a
        # reserve floor for grid charging, not the discharge floor BESS needs.
        # It now maps to storage_discharging_cutoff_capacity. Discovery only
        # re-runs from the wizard, never on startup, so an install persisted
        # with the old entity would keep writing the wrong register forever.
        # Clearing the stale mapping makes the health check report it missing,
        # which prompts a wizard re-scan that repoints it correctly. A mapping
        # already on the discharging-cutoff entity (or one a user renamed away
        # from the grid-charge-cutoff pattern) is left untouched.
        sensors = self.data.get("sensors")
        if isinstance(sensors, dict):
            huawei_sensors = sensors.get("huawei_solar_luna2000")
            if isinstance(huawei_sensors, dict):
                stale = huawei_sensors.get("battery_discharge_stop_soc", "")
                if isinstance(stale, str) and "grid_charge_cutoff" in stale:
                    del huawei_sensors["battery_discharge_stop_soc"]
                    logger.info(
                        "Schema migration: cleared stale Huawei "
                        "battery_discharge_stop_soc mapping %s (grid-charge "
                        "cutoff register); re-run discovery to repoint it to the "
                        "discharging cutoff capacity entity.",
                        stale,
                    )
                    changed = True

        # --- demo_mode section (added v9.5) ---
        if "demo_mode" not in self.data:
            self.data["demo_mode"] = {"enabled": False}
            changed = True

        # --- force_mode section (user override of the plan) ---
        if "force_mode" not in self.data:
            self.data["force_mode"] = {"mode": None, "activated_at": None}
            changed = True

        # --- dashboard section (what the Dashboard shows) ---
        if "dashboard" not in self.data:
            self.data["dashboard"] = {"show_force_mode": False}
            changed = True

        # --- ai_analyst: rewrite deprecated Claude 4.0 launch model IDs ---
        # claude-{sonnet,opus}-4-20250514 return 404 ahead of their 2026-06-15
        # retirement; rewrite persisted configs so existing users don't have to
        # touch Settings → System → AI Analyst manually.
        ai_analyst = self.data.get("ai_analyst")
        if isinstance(ai_analyst, dict):
            _AI_MODEL_RENAMES = {
                "claude-sonnet-4-20250514": "claude-sonnet-4-6",
                "claude-opus-4-20250514": "claude-opus-4-8",
            }
            current_model = ai_analyst.get("model")
            if current_model in _AI_MODEL_RENAMES:
                new_model = _AI_MODEL_RENAMES[current_model]
                ai_analyst["model"] = new_model
                logger.info(
                    "Schema migration: ai_analyst.model %s → %s (legacy ID retired)",
                    current_model,
                    new_model,
                )
                changed = True

        if changed:
            self._write(self.data)

    def _overlay_discovered(self, options: dict) -> None:
        """Apply legacy bess_discovered_config.json values if present.

        This handles the transition period where some users may have a
        bess_discovered_config.json written by the previous code.  Values are
        only applied when the corresponding field is empty in the store.
        """
        legacy_path = "/data/bess_discovered_config.json"
        if not os.path.exists(legacy_path):
            # Also check if sensors section from options should be merged
            # (e.g. wizard was never run but options has sensors)
            sensors_in_options = options.get("sensors", {})
            configured = sum(
                1 for v in sensors_in_options.values() if isinstance(v, str) and v
            )
            if configured > 0:
                active = self.get_active_sensors()
                own_configured = sum(1 for v in active.values() if v)
                if own_configured == 0:
                    logger.info(
                        "Overlaying %d sensors from options.json into store",
                        configured,
                    )
                    # Options has flat format — apply via apply_discovered which
                    # handles both flat and per-platform formats.
                    self.apply_discovered(sensor_map=sensors_in_options)
            return

        try:
            with open(legacy_path, encoding="utf-8") as f:
                discovered = json.load(f)
            logger.info("Applying legacy bess_discovered_config.json overlay")
            self.apply_discovered(
                sensor_map=discovered.get("sensors", {}),
                nordpool_area=discovered.get("nordpool_area"),
                nordpool_config_entry_id=discovered.get("nordpool_config_entry_id"),
                growatt_device_id=discovered.get("growatt_device_id"),
            )
        except (OSError, ValueError) as e:
            logger.warning("Could not apply legacy discovered config: %s", e)
