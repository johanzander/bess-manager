"""Core configuration values and types for BESS using dataclasses.

IMPORTANT: This file contains DEFAULT VALUES only.

The values in this file serve as:
1. Settings for unit tests and development
2. Internal algorithm parameters not exposed to users

All user-facing settings should be configured and overridden via config.yaml:
- Battery settings (capacity, power, cycle_cost)
- Electricity price settings (area, markup_rate, vat_multiplier, additional_costs, tax_reduction)
- Home settings (consumption, voltage, fuse_current, safety_margin_factor)

For production configuration, all user-facing values must be properly configured in config.yaml.
"""

import copy
import math
import operator
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, fields
from datetime import datetime
from typing import Any

from .time_utils import INTERVAL_MINUTES
from .vpp_load_tracking import VPP_LOAD_TRACKING_TICK_SECONDS

# Price settings defaults
DEFAULT_AREA = ""
MARKUP_RATE = 0.08  # per kWh in configured currency
VAT_MULTIPLIER = 1.25  # 25% VAT
ADDITIONAL_COSTS = (
    0.773  # grid transfer + energy tax incl. VAT, e.g. E.ON: (0.2584 + 0.3600) x 1.25
)
TAX_REDUCTION = (
    0.1988  # export compensation (Nätnytta) per kWh, e.g. E.ON: 0.1988 SEK/kWh
)
SPOT_MULTIPLIER = 1.0  # multiplicative factor on spot (1.0 = no adjustment)
EXPORT_SPOT_MULTIPLIER = 1.0  # multiplicative factor on spot for sell price
EXPORT_VAT_MULTIPLIER = 1.0
EXPORT_ADDITIONAL_COSTS = 0.0
USE_ACTUAL_PRICE = False  # Use raw Nordpool spot prices or include markup, VAT, etc.
# Time-of-day grid tariff (#861): 24 hourly per-kWh fees incl. VAT, added to the
# buy price on top of ADDITIONAL_COSTS. Empty = no time-of-day tariff. When a
# summer profile is also set it replaces the year-round one in these months.
GRID_TARIFF_HOURS = 24
GRID_TARIFF_SUMMER_MONTHS = frozenset(range(4, 10))  # April..September
FREE_IMPORT_PRICE = 0.0  # buy price during an Octoplus free power window
FREE_IMPORT_CAP_KWH = 16.0  # Weekend Happy Hour allowance; not modelled by the DP
POWER_DOWN_EXPORT_KW = 1.0  # Octoplus Power Down export pulse rate
POWER_DOWN_EXPORT_MINUTES = 15  # Octoplus Power Down export pulse duration

# Battery settings defaults
BATTERY_STORAGE_SIZE_KWH = 30.0
BATTERY_MIN_SOC = 10  # percentage
BATTERY_MAX_SOC = 100  # percentage
BATTERY_MAX_CHARGE_DISCHARGE_POWER_KW = 15.0
BATTERY_CHARGE_CYCLE_COST = 0.40  # per kWh excl. VAT
BATTERY_DEFAULT_CHARGING_POWER_RATE = 40  # percentage
BATTERY_EFFICIENCY_CHARGE = 0.97  # Mix of solar (98%) and grid (95%) charging
BATTERY_EFFICIENCY_DISCHARGE = 0.95  # DC-AC conversion losses
INVERTER_MAX_AC_POWER_KW = 0.0  # total inverter AC output cap; 0 = unconstrained
INVERTER_AC_POWER_MARGIN = 0.05  # model-side haircut on the AC cap (0-1)
# Inverter rated power (kW): Growatt GEN3's VPP percent base (#976).
# 0 = not configured, which GEN3 refuses to run on.
INVERTER_RATED_POWER_KW = 0.0

# Default LFP temperature derating curve: (temp_celsius, charge_rate_percent)
# Based on LFP battery characteristics (Battery University, manufacturer data)
DEFAULT_TEMPERATURE_DERATING_CURVE: list[tuple[float, float]] = [
    (
        -1.0,
        20.0,
    ),  # Below 0°C: heavily limited (battery heaters may allow some charging)
    (0.0, 20.0),  # At 0°C: heavily limited
    (5.0, 50.0),  # At 5°C: significant derating
    (10.0, 80.0),  # At 10°C: mild derating
    (15.0, 100.0),  # At 15°C+: full rate
]

# Consumption settings defaults
HOME_HOURLY_CONSUMPTION_KWH = 4.6
MIN_CONSUMPTION = 0.1

# Home electrical defaults
HOUSE_MAX_FUSE_CURRENT_A = 25  # Maximum fuse current in amperes
HOUSE_VOLTAGE_V = 230  # Line voltage
SAFETY_MARGIN_FACTOR = 1.0  # Safety margin for power calculations (100%)
# Safe to use 1.0 based on fuse trip characteristics:
# - 108% load: many hours before trip
# - 128% load: 15min-2hrs before trip
# - We monitor every 5min, so 100% is safe

# Currency defaults
DEFAULT_CURRENCY = "SEK"  # Default currency for price display (override in config.yaml)

# BATTERY_CHARGE_CYCLE_COST is denominated in SEK. It approximates battery
# wear cost per kWh cycled, so it must be re-based per currency rather than
# reused as-is for non-Swedish installs.
CYCLE_COST_BY_CURRENCY: dict[str, float] = {
    "SEK": BATTERY_CHARGE_CYCLE_COST,
    "EUR": 0.035,
    "GBP": 0.031,
}


def validate_grid_tariff(year_round: list[float], summer: list[float]) -> None:
    """Reject a grid tariff profile the buy-price calculation cannot apply.

    Each profile is empty (unset) or exactly GRID_TARIFF_HOURS values. A summer
    profile only splits the year-round one into seasons, so it needs one.

    Raises:
        ValueError: If a profile has the wrong length, or a summer profile is
            set without a year-round profile.
    """
    for name, profile in (
        ("grid_tariff_hourly", year_round),
        ("grid_tariff_summer_hourly", summer),
    ):
        if profile and len(profile) != GRID_TARIFF_HOURS:
            raise ValueError(
                f"{name} must have {GRID_TARIFF_HOURS} hourly values, "
                f"got {len(profile)}"
            )
    if summer and not year_round:
        raise ValueError(
            "grid_tariff_summer_hourly requires grid_tariff_hourly "
            "(the winter / year-round profile)"
        )


@dataclass(frozen=True)
class PriceAdjustmentWindow:
    """A local-time price adjustment with an optional month filter."""

    start: str
    end: str
    spot_factor: float = 0.0
    amount: float = 0.0
    op: str = "any"
    threshold: float = 0.0
    months: tuple[int, ...] = ()


_PRICE_ADJUSTMENT_WINDOW_FIELDS = {
    "start",
    "end",
    "spot_factor",
    "amount",
    "op",
    "threshold",
    "months",
}
# The one list of window operators: parsing accepts exactly these keys, and
# PriceManager compares the spot price with the function stored under each.
PRICE_ADJUSTMENT_WINDOW_OPERATORS: dict[str, Callable[[float, float], bool]] = {
    "any": lambda _price, _threshold: True,
    "gt": operator.gt,
    "ge": operator.ge,
    "eq": operator.eq,
    "lt": operator.lt,
    "le": operator.le,
}


def _validate_window_time(value: Any, field: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9]{2}:[0-9]{2}", value) is None:
        raise ValueError(f"{field} must be a valid HH:MM time")
    try:
        parsed_time = datetime.strptime(value, "%H:%M")
    except ValueError as exc:
        raise ValueError(f"{field} must be a valid HH:MM time") from exc
    if parsed_time.minute % INTERVAL_MINUTES:
        raise ValueError(f"{field} must be on a quarter hour")
    return value


def _validate_price_number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a finite number")
    try:
        numeric_value = float(value)
    except OverflowError as exc:
        raise ValueError(f"{field} must be a finite number") from exc
    if not math.isfinite(numeric_value):
        raise ValueError(f"{field} must be a finite number")
    return numeric_value


def parse_price_adjustment_windows(
    value: Any, field: str = "export_time_windows"
) -> list[PriceAdjustmentWindow]:
    """Validate and parse stored/API price-window dictionaries."""
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a list")

    windows: list[PriceAdjustmentWindow] = []
    for index, window in enumerate(value):
        path = f"{field}[{index}]"
        if not isinstance(window, Mapping):
            raise ValueError(f"{path} must be an object")

        unknown_fields = window.keys() - _PRICE_ADJUSTMENT_WINDOW_FIELDS
        if unknown_fields:
            field_name = sorted(unknown_fields, key=str)[0]
            raise ValueError(f"{path}.{field_name} is not a supported field")

        for field_name in ("start", "end"):
            if field_name not in window:
                raise ValueError(f"{path}.{field_name} is required")

        start = _validate_window_time(window["start"], f"{path}.start")
        end = _validate_window_time(window["end"], f"{path}.end")
        op = window.get("op", "any")
        if not isinstance(op, str) or op not in PRICE_ADJUSTMENT_WINDOW_OPERATORS:
            raise ValueError(
                f"{path}.op must be one of "
                f"{', '.join(sorted(PRICE_ADJUSTMENT_WINDOW_OPERATORS))}"
            )

        months = window.get("months", [])
        if not isinstance(months, list) or any(
            type(month) is not int or not 1 <= month <= 12 for month in months
        ):
            raise ValueError(f"{path}.months must be a list of integers from 1 to 12")

        windows.append(
            PriceAdjustmentWindow(
                start=start,
                end=end,
                spot_factor=_validate_price_number(
                    window.get("spot_factor", 0.0), f"{path}.spot_factor"
                ),
                amount=_validate_price_number(
                    window.get("amount", 0.0), f"{path}.amount"
                ),
                op=op,
                threshold=_validate_price_number(
                    window.get("threshold", 0.0), f"{path}.threshold"
                ),
                months=tuple(months),
            )
        )

    return windows


PRICE_SETTINGS_WINDOW_FIELDS = ("import_time_windows", "export_time_windows")


@dataclass
class PriceSettings:
    """Price settings for electricity costs."""

    area: str = DEFAULT_AREA
    markup_rate: float = MARKUP_RATE
    vat_multiplier: float = VAT_MULTIPLIER
    additional_costs: float = ADDITIONAL_COSTS
    tax_reduction: float = TAX_REDUCTION
    spot_multiplier: float = SPOT_MULTIPLIER
    export_spot_multiplier: float = EXPORT_SPOT_MULTIPLIER
    export_vat_multiplier: float = EXPORT_VAT_MULTIPLIER
    export_additional_costs: float = EXPORT_ADDITIONAL_COSTS
    export_time_windows: list[PriceAdjustmentWindow] = field(default_factory=list)
    import_time_windows: list[PriceAdjustmentWindow] = field(default_factory=list)
    use_actual_price: bool = USE_ACTUAL_PRICE
    grid_tariff_hourly: list[float] = field(default_factory=list)
    grid_tariff_summer_hourly: list[float] = field(default_factory=list)

    def update(self, **kwargs: Any) -> None:
        """Update settings from a snake_case dict — the store's native format.

        Does not translate camelCase: both the startup and PATCH paths pass
        snake_case store field names directly. CamelCase API payloads are
        converted to snake_case in the API layer before reaching here
        (issue #197).
        """
        valid_fields = {f.name for f in fields(self)}
        for key in kwargs:
            if key not in valid_fields:
                raise AttributeError(f"PriceSettings has no attribute '{key}'")

        normalized_values = kwargs.copy()
        for field_name in ("export_vat_multiplier", "export_additional_costs"):
            if field_name in normalized_values:
                normalized_values[field_name] = _validate_price_number(
                    normalized_values[field_name], field_name
                )
        if (
            "export_vat_multiplier" in normalized_values
            and normalized_values["export_vat_multiplier"] < 1.0
        ):
            raise ValueError(
                "export_vat_multiplier must be at least 1.0 (VAT cannot be negative)"
            )
        for field_name in PRICE_SETTINGS_WINDOW_FIELDS:
            if field_name in normalized_values:
                normalized_values[field_name] = parse_price_adjustment_windows(
                    normalized_values[field_name], field_name
                )

        for key, value in normalized_values.items():
            setattr(self, key, value)
        validate_grid_tariff(self.grid_tariff_hourly, self.grid_tariff_summer_hourly)


@dataclass
class BatterySettings:
    """Battery settings with canonical snake_case names only."""

    total_capacity: float = BATTERY_STORAGE_SIZE_KWH
    min_soc: float = BATTERY_MIN_SOC  # percentage
    max_soc: float = BATTERY_MAX_SOC  # percentage
    max_charge_power_kw: float = BATTERY_MAX_CHARGE_DISCHARGE_POWER_KW
    max_discharge_power_kw: float = BATTERY_MAX_CHARGE_DISCHARGE_POWER_KW
    charging_power_rate: float = BATTERY_DEFAULT_CHARGING_POWER_RATE
    cycle_cost_per_kwh: float = BATTERY_CHARGE_CYCLE_COST
    efficiency_charge: float = BATTERY_EFFICIENCY_CHARGE
    efficiency_discharge: float = BATTERY_EFFICIENCY_DISCHARGE
    inverter_max_ac_power_kw: float = INVERTER_MAX_AC_POWER_KW
    inverter_ac_power_margin: float = INVERTER_AC_POWER_MARGIN
    # The inverter's rated power (#976). Growatt GEN3 (SPH) applies a VPP
    # percentage to this, not to the battery's limit as GEN4 does, so GEN3
    # refuses to run without it. Unused elsewhere. 0 = not configured.
    inverter_rated_power_kw: float = INVERTER_RATED_POWER_KW
    # PV export-limit curtailment (issue #269) — opt-in, requires a grid
    # CT/smart meter and a platform with supports_export_limit_control.
    export_curtailment_enabled: bool = False
    export_curtailment_price_floor: float = 0.0
    # VPP load tracking (#520) -- opt-in, Growatt VPP control mode only.
    # Requires a resolvable local load sensor; opting in without one is a
    # configuration error surfaced in health, never a quiet fall back to
    # #413's release behaviour. See core/bess/vpp_load_tracking.py.
    vpp_load_tracking_enabled: bool = False
    vpp_load_tracking_tick_seconds: int = VPP_LOAD_TRACKING_TICK_SECONDS
    reserved_capacity: float = field(init=False)
    min_soe_kwh: float = field(init=False)
    max_soe_kwh: float = field(init=False)

    def __post_init__(self):
        if self.total_capacity <= 0:
            raise ValueError(
                f"total_capacity must be positive, got {self.total_capacity}"
            )
        if self.inverter_max_ac_power_kw < 0:
            raise ValueError(
                f"inverter_max_ac_power_kw must be >= 0 (0 disables the AC cap), "
                f"got {self.inverter_max_ac_power_kw}"
            )
        if self.inverter_rated_power_kw < 0:
            raise ValueError(
                f"inverter_rated_power_kw must be >= 0 (0 = not configured), "
                f"got {self.inverter_rated_power_kw}"
            )
        if not 0 <= self.inverter_ac_power_margin < 1:
            raise ValueError(
                f"inverter_ac_power_margin must be in [0, 1), "
                f"got {self.inverter_ac_power_margin}"
            )
        self.min_soe_kwh = self.total_capacity * self.min_soc / 100.0
        self.max_soe_kwh = self.total_capacity * self.max_soc / 100.0
        self.reserved_capacity = self.min_soe_kwh

    def should_curtail_export(self, grid_exported: float, sell_price: float) -> bool:
        """Core export-limit curtailment condition (#269).

        Single source of truth shared by the DP's planning-time
        decision.curtailed (#501, dp_battery_algorithm's _create_period_data)
        and BSM's execution-time gate (_apply_period_schedule) — the two must
        never diverge, or the UI's Curtailed display desyncs from actual
        inverter behavior. Callers apply their own outer gates (the DP's
        capability-aware export_curtailment_active, BSM's
        export_curtailment_enabled + release latch).
        """
        return grid_exported > 0 and sell_price < self.export_curtailment_price_floor

    def update(self, **kwargs: Any) -> None:
        """Update settings from a snake_case dict — the store's native format.

        Does not translate camelCase: both the startup and PATCH paths pass
        snake_case store field names directly. CamelCase API payloads are
        converted to snake_case in the API layer before reaching here
        (issue #197, mirrored to Battery/Home in #219).
        """
        valid_fields = {f.name for f in fields(self)}
        for key, value in kwargs.items():
            if key not in valid_fields:
                raise AttributeError(f"BatterySettings has no attribute '{key}'")
            setattr(self, key, value)

        self.__post_init__()

    def from_ha_config(self, config: dict) -> "BatterySettings":
        if "battery" in config:
            battery_config = config["battery"]
            self.total_capacity = battery_config.get(
                "total_capacity", BATTERY_STORAGE_SIZE_KWH
            )
            self.max_charge_power_kw = battery_config.get(
                "max_charge_power_kw", BATTERY_MAX_CHARGE_DISCHARGE_POWER_KW
            )
            self.max_discharge_power_kw = battery_config.get(
                "max_discharge_power_kw", BATTERY_MAX_CHARGE_DISCHARGE_POWER_KW
            )
            self.cycle_cost_per_kwh = battery_config.get(
                "cycle_cost_per_kwh", BATTERY_CHARGE_CYCLE_COST
            )
            self.__post_init__()
        return self


# Consumption-strategy ids that have been renamed. The old id is accepted
# from persisted settings and API payloads and mapped to the current one so
# existing installs keep working without a settings migration.
_CONSUMPTION_STRATEGY_ALIASES = {"influxdb_7d_avg": "load_power_7d_avg"}


def canonicalize_consumption_strategy(value: str) -> str:
    """Map a legacy consumption-strategy id to its current name."""
    return _CONSUMPTION_STRATEGY_ALIASES.get(value, value)


@dataclass
class HomeSettings:
    """Home electrical settings."""

    max_fuse_current: int = HOUSE_MAX_FUSE_CURRENT_A
    voltage: int = HOUSE_VOLTAGE_V
    safety_margin: float = SAFETY_MARGIN_FACTOR
    phase_count: int = 3
    default_hourly: float = HOME_HOURLY_CONSUMPTION_KWH
    min_valid: float = MIN_CONSUMPTION
    currency: str = DEFAULT_CURRENCY
    consumption_strategy: str = "fixed"
    power_monitoring_enabled: bool = False
    # Also cap grid export at the fuse limit (#910). Opt-in: some users set
    # the fuse fields to a grid operator's import-only limit and export above it.
    fuse_limits_export: bool = False
    managed_load_sensors: list[str] = field(default_factory=list)

    def __post_init__(self):
        assert self.phase_count in (
            1,
            3,
        ), f"phase_count must be 1 or 3, got {self.phase_count}"
        if self.power_monitoring_enabled:
            if self.max_fuse_current <= 0:
                raise ValueError(
                    f"max_fuse_current must be positive when power_monitoring_enabled, "
                    f"got {self.max_fuse_current}"
                )
            if self.voltage <= 0:
                raise ValueError(
                    f"voltage must be positive when power_monitoring_enabled, "
                    f"got {self.voltage}"
                )
            if self.safety_margin <= 0:
                raise ValueError(
                    f"safety_margin must be positive when power_monitoring_enabled, "
                    f"got {self.safety_margin}"
                )

    def update(self, **kwargs: Any) -> None:
        """Update settings from a snake_case dict — the store's native format.

        Does not translate camelCase: both the startup and PATCH paths pass
        snake_case store field names directly. CamelCase API payloads are
        converted to snake_case in the API layer before reaching here
        (issue #197, mirrored to Battery/Home in #219).
        """
        valid_fields = {f.name for f in fields(self)}
        for key, value in kwargs.items():
            if key not in valid_fields:
                raise AttributeError(f"HomeSettings has no attribute '{key}'")
            if key == "consumption_strategy":
                value = canonicalize_consumption_strategy(value)
            setattr(self, key, value)
        self.__post_init__()

    def from_ha_config(self, config: dict) -> "HomeSettings":
        """Create instance from Home Assistant add-on config."""
        if "home" in config:
            home_config = config["home"]
            self.max_fuse_current = home_config.get(
                "max_fuse_current", HOUSE_MAX_FUSE_CURRENT_A
            )
            self.voltage = home_config.get("voltage", HOUSE_VOLTAGE_V)
            self.safety_margin = home_config.get(
                "safety_margin_factor", SAFETY_MARGIN_FACTOR
            )
            self.phase_count = home_config.get("phase_count", 3)
            self.default_hourly = config["home"].get(
                "consumption", HOME_HOURLY_CONSUMPTION_KWH
            )
            self.currency = config["home"].get("currency", DEFAULT_CURRENCY)
            self.consumption_strategy = canonicalize_consumption_strategy(
                home_config.get("consumption_strategy", "fixed")
            )
            self.power_monitoring_enabled = home_config["power_monitoring_enabled"]
            self.__post_init__()
        return self


def check_settings_update(
    current: BatterySettings | HomeSettings | PriceSettings, updates: dict[str, Any]
) -> None:
    """Raise exactly what ``current.update(**updates)`` would raise, without
    modifying ``current``.

    Lets a caller reject an update before persisting it. The invariants stay
    declared only in the model; this runs them on a copy.
    A value persisted before being checked survives the rejection and makes
    every later startup fail on the same invariant (#917).
    """
    copy.deepcopy(current).update(**updates)


@dataclass
class PeakShavingSettings:
    """Settings for a generic peak-shaving grid-import cap during a configured window.

    Issue #96, Option B: unlike a modeled capacity/demand tariff
    (effektavgift), this makes no attempt to model the tariff itself -- it
    caps grid import during a user-configured window, reusing the DP's
    existing fuse-derived `import_cap_kwh` mechanism (#429), which already
    both blocks grid-charging and forces discharge to cover load whenever a
    candidate's grid import would exceed the cap.

    Disabled by default -- most users are not on a capacity/demand tariff.
    """

    enabled: bool = False
    start_time: str = "07:00"
    end_time: str = "20:00"
    days: list[int] = field(default_factory=lambda: [0, 1, 2, 3, 4])
    max_import_kw: float = 0.0
    # No time-of-day window: the cap applies from 00:00 to 24:00 on `days`
    # (a tariff that bills every quarter-hour, e.g. the Flemish one).
    all_day: bool = False
    # Level below which a peak costs nothing under the user's tariff (2.5 kW on
    # the Flemish capacity tariff). Only used when a month-peak entity is
    # configured; see `peak_shaving_import_cap_per_period`.
    floor_kw: float = 0.0

    def from_ha_config(self, config: dict) -> "PeakShavingSettings":
        """Load from add-on config."""
        home_config = config.get("home", {})
        peak_shaving_config = home_config.get("peak_shaving", {})
        if peak_shaving_config:
            self.enabled = peak_shaving_config.get("enabled", False)
            self.start_time = peak_shaving_config.get("start_time", "07:00")
            self.end_time = peak_shaving_config.get("end_time", "20:00")
            self.days = peak_shaving_config.get("days", [0, 1, 2, 3, 4])
            self.max_import_kw = peak_shaving_config.get("max_import_kw", 0.0)
            self.all_day = peak_shaving_config.get("all_day", False)
            self.floor_kw = peak_shaving_config.get("floor_kw", 0.0)
        return self


@dataclass(frozen=True)
class MonthPeak:
    """The highest import power already recorded in a calendar month.

    `month` is "YYYY-MM" in local time -- the month the reading belongs to, so
    a horizon that crosses into the next month does not plan against a peak
    that has reset.
    """

    month: str
    kw: float


def peak_shaving_import_cap_per_period(
    peak_shaving: PeakShavingSettings,
    timestamps: list[str],
    dt: float,
    month_peak: MonthPeak | None = None,
) -> list[float | None] | None:
    """Per-period grid-import energy cap (kWh) for a peak-shaving window.

    `timestamps` are local "YYYY-MM-DD HH:MM" strings, one per period --
    the same format `PriceManager` already produces for every price entry.
    A period outside the configured window/days gets `None` (no additional
    constraint); one inside it gets `max_import_kw * dt`, which
    `optimize_battery_schedule` combines with the fuse-derived cap via
    `min()` (#429) -- so this only ever tightens the constraint, never
    loosens it.

    With `month_peak` (a capacity tariff billed on the month's highest
    import), importing below the month's existing peak -- or below the
    tariff's free `floor_kw` -- costs nothing, while importing above it raises
    the bill. The cap is then `min(max_import_kw, max(floor_kw, peak))`, with
    `max_import_kw` still the hard ceiling. Periods in a later month than the
    reading get `floor_kw`, because the peak resets on the 1st.

    Returns None when disabled, matching `_get_temperature_derated_charge_limits`'s
    convention for an inactive per-period constraint.

    Handles an overnight window (`start_time > end_time`, e.g. "22:00" to
    "06:00"): the portion after midnight is attributed to the day the
    window *started* on, one calendar day earlier, so `days` selects the
    window's start day consistently regardless of which side of midnight a
    given period falls on. With `all_day` the window times are ignored and
    only `days` selects periods.
    """
    if not peak_shaving.enabled:
        return None
    caps: list[float | None] = []
    overnight = peak_shaving.start_time > peak_shaving.end_time
    for ts in timestamps:
        local_dt = datetime.strptime(ts, "%Y-%m-%d %H:%M")
        time_str = local_dt.strftime("%H:%M")
        if peak_shaving.all_day:
            in_time_window = True
            window_day = local_dt.weekday()
        elif not overnight:
            in_time_window = peak_shaving.start_time <= time_str < peak_shaving.end_time
            window_day = local_dt.weekday()
        elif time_str >= peak_shaving.start_time:
            in_time_window = True
            window_day = local_dt.weekday()
        elif time_str < peak_shaving.end_time:
            in_time_window = True
            window_day = (local_dt.weekday() - 1) % 7
        else:
            in_time_window = False
            window_day = local_dt.weekday()
        in_window = in_time_window and window_day in peak_shaving.days
        if not in_window:
            caps.append(None)
            continue
        cap_kw = peak_shaving.max_import_kw
        if month_peak is not None:
            peak_kw = month_peak.kw if ts[:7] == month_peak.month else 0.0
            cap_kw = min(cap_kw, max(peak_shaving.floor_kw, peak_kw))
        caps.append(cap_kw * dt)
    return caps


@dataclass
class TemperatureDeratingSettings:
    """Settings for temperature-based charge power derating.

    When enabled, the optimizer reduces max charge power based on forecasted
    outdoor temperature. This is important for batteries installed outdoors
    where cold temperatures reduce LFP charging capacity.

    Disabled by default since most batteries are installed indoors.
    """

    enabled: bool = False
    weather_entity: str = ""
    derating_curve: list[tuple[float, float]] = field(
        default_factory=lambda: list(DEFAULT_TEMPERATURE_DERATING_CURVE)
    )

    def from_ha_config(self, config: dict) -> "TemperatureDeratingSettings":
        """Load from add-on config."""
        battery_config = config.get("battery", {})
        derating_config = battery_config.get("temperature_derating", {})
        if derating_config:
            self.enabled = derating_config.get("enabled", False)
            self.weather_entity = derating_config.get("weather_entity", "")
            raw_curve = derating_config.get("derating_curve")
            if raw_curve:
                self.derating_curve = [
                    (float(point[0]), float(point[1])) for point in raw_curve
                ]
                self.derating_curve.sort(key=lambda p: p[0])
        return self


def interpolate_derating(temperature: float, curve: list[tuple[float, float]]) -> float:
    """Interpolate the derating curve to get charge rate percentage for a temperature.

    Args:
        temperature: Outdoor temperature in Celsius.
        curve: Sorted list of (temp_celsius, charge_rate_pct) points.

    Returns:
        Charge rate as a percentage (0-100).
    """
    if not curve:
        return 100.0

    # Below lowest point: use lowest point's value
    if temperature <= curve[0][0]:
        return curve[0][1]

    # Above highest point: use highest point's value
    if temperature >= curve[-1][0]:
        return curve[-1][1]

    # Find the two bracketing points and linearly interpolate
    for i in range(len(curve) - 1):
        t_low, rate_low = curve[i]
        t_high, rate_high = curve[i + 1]
        if t_low <= temperature <= t_high:
            fraction = (temperature - t_low) / (t_high - t_low)
            return rate_low + fraction * (rate_high - rate_low)

    return 100.0


def apply_temperature_derating(
    max_charge_power_kw: float,
    temperatures: list[float],
    derating_curve: list[tuple[float, float]],
) -> list[float]:
    """Calculate per-period max charge power based on temperature forecast.

    Args:
        max_charge_power_kw: Nominal max charge power in kW.
        temperatures: List of forecasted temperatures (one per period).
        derating_curve: Sorted list of (temp_celsius, charge_rate_pct) points.

    Returns:
        List of effective max charge power values (kW), one per period.
    """
    return [
        max_charge_power_kw * interpolate_derating(temp, derating_curve) / 100.0
        for temp in temperatures
    ]
