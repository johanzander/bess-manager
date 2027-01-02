"""
Complete replacement for battery_system.py that preserves ALL functionality.

"""

import copy
import json
import logging
import os
import threading
import traceback
from concurrent.futures import Future
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any, ClassVar

import requests

from . import time_utils
from .calendar_windows import CalendarWindow
from .consumption_overlay import (
    apply_overlay,
    declared_vs_measured_hourly,
    period_starts_from,
)
from .daily_view_builder import DailyView, DailyViewBuilder
from .daily_view_store import DailyViewStore
from .dp_battery_algorithm import (
    OptimizationResult,
    optimize_battery_schedule,
    print_optimization_results,
)
from .dp_schedule import DPSchedule
from .energy_balance import (
    LOAD_BALANCE_COUNTERS,
    derive_load_consumption_stats,
    statistic_start,
)
from .entsoe_source import EntsoeSource
from .exceptions import (
    ConsumptionOverlayError,
    HAStatisticsUnavailableError,
    HistoricalDataUnavailableError,
    ManagedLoadsError,
    PeakShavingSensorError,
    SystemConfigurationError,
)
from .execution_model import PlatformCapabilities
from .force_mode import (
    FORCE_MODE_REBUILD_FAILURE,
    apply_force_mode,
    forced_intent,
    forced_period_action_kwh,
)
from .growatt_min_controller import GrowattMinController
from .growatt_sph_controller import GrowattSphController
from .ha_api_controller import HomeAssistantAPIController
from .ha_recorder_helper import get_power_sensor_data_batch
from .health_check import (
    resolve_component_device,
    run_system_health_checks,
)
from .health_recovery_tracker import HealthRecovery, HealthRecoveryTracker
from .historical_data_store import HistoricalDataStore
from .huawei_controller import HuaweiController
from .inverter_controller import InverterController
from .managed_loads import subtract_managed_loads
from .models import (
    ConsumptionBreakdown,
    DecisionData,
    EconomicData,
    EconomicSummary,
    PeriodData,
    apply_export_curtailment_to_period_data,
    infer_intent_from_flows,
)
from .octopus_energy_source import OctopusEnergySource
from .official_nordpool_source import OfficialNordpoolSource
from .performance_hindsight import (
    HindsightModel,
    PerformanceAnalysis,
    PeriodKind,
    analyze_period,
    available_periods,
    opening_row_marker,
    period_days,
)
from .period_target import (
    ApplyTrigger,
    LiveInputs,
    PendingFailure,
    PeriodTarget,
    commanded_rates,
    derive_period_target,
)
from .power_down_outcome import PowerDownSessionOutcome, match_rewarded_octopoints
from .power_monitor import HomePowerMonitor
from .prediction_snapshot import PredictionSnapshotStore, _period_data_from_dict
from .price_manager import HomeAssistantSource, PriceManager, PriceSource
from .runtime_failure_tracker import RuntimeFailureTracker
from .schedule_store import ScheduleStore
from .sensor_collector import SensorCollector
from .settings import (
    FREE_IMPORT_CAP_KWH,
    FREE_IMPORT_PRICE,
    BatterySettings,
    HomeSettings,
    MonthPeak,
    PeakShavingSettings,
    PriceSettings,
    TemperatureDeratingSettings,
    apply_temperature_derating,
    peak_shaving_import_cap_per_period,
)
from .solax_controller import SolaxController
from .solax_modbus_growatt_controller import (
    SolaxModbusGrowattController,
    SolaxModbusGrowattSphController,
)
from .solis_modbus_controller import SolisModbusController
from .terminal_value import TerminalValueCurve, calculate_terminal_curve
from .time_utils import (
    PERIODS_PER_DAY_NORMAL,
    expand_wall_clock_profile,
    format_period,
    get_period_count,
    period_index_to_timestamp,
)
from .weather import fetch_temperature_forecast

logger = logging.getLogger(__name__)

# Two quarter-hourly runs: one missed cycle is tolerated, a stuck planner is not.
OPTIMIZER_RUN_MAX_AGE = timedelta(minutes=30)

# _backfill_power_down_octopoints: Octopoints settle over days, not minutes,
# and every check reads one HA entity state, so a per-hour cadence is ample
# and forty times cheaper than checking on every 15-minute tick.
_POWER_DOWN_OCTOPOINTS_CHECK_INTERVAL = timedelta(hours=1)
# How many of the most recent persisted DailyViewStore days to re-check for
# an unresolved (None) rewarded_octopoints record. Octopus settles within
# days of a session, not weeks, so this comfortably covers the lag while
# keeping the per-check disk cost bounded regardless of install age.
_POWER_DOWN_OCTOPOINTS_LOOKBACK_DAYS = 14
# Stands in for a recorder statistic_id when the ha_statistics load history is
# derived from the lifetime counters, so logs and the debug export say so.
DERIVED_LOAD_STATISTIC_ID = "derived:lifetime_energy_balance"

# Hours of the day that must carry data for the ha_statistics profile to be
# used; fewer, and the forecast falls back to the fixed profile.
HA_STATISTICS_MIN_HOURS = 12


def ha_statistics_quarterly_profile(
    stats: list[dict], tz: tzinfo
) -> tuple[list[float], int]:
    """Hour-of-day trimmed-mean consumption profile, as 96 quarter-hour values.

    Returns ``(profile, hours_with_data)``. The caller owns what to do when
    too few hours carry data, because only it knows which sensor to name in
    the error -- the transformation itself has no opinion.

    Module-level so ``scripts/knee_oracle.py`` can rebuild the exact profile
    production fed the DP from a debug bundle's captured statistics, rather
    than from a second implementation of the trimming rule. That distinction
    is load-bearing for the oracle: scoring the terminal knee (#602/#687)
    against metered actuals only measures anything if the forecast side is
    the forecast production actually held.

    The trimmed mean drops the min and max at >=5 samples (max only at >=3)
    for outlier robustness -- an EV charge or a one-off boiler cycle should
    not become the household's baseline. Note this makes it a *central*
    estimate, which is the right target for predicting a day's cost and the
    wrong one for sizing an overnight reserve, whose loss is asymmetric
    (see #381). Hours with no samples stay 0.0 and are not counted in
    ``hours_with_data``.
    """
    hourly_buckets: dict[int, list[float]] = {h: [] for h in range(24)}
    for entry in stats:
        change = entry.get("change")
        if change is None:
            continue
        start_val = entry.get("start")
        if start_val is None:
            continue
        try:
            if isinstance(start_val, (int, float)):
                # HA returns millisecond epoch timestamps
                ts = start_val / 1000 if start_val > 1e12 else start_val
                dt = datetime.fromtimestamp(ts, tz=UTC).astimezone(tz)
            else:
                dt = datetime.fromisoformat(str(start_val)).astimezone(tz)
            hourly_buckets[dt.hour].append(float(change))
        except (ValueError, TypeError, OverflowError):
            continue

    hourly_avg = [0.0] * 24
    hours_with_data = 0
    for hour in range(24):
        values = hourly_buckets[hour]
        if values:
            if len(values) >= 5:
                trimmed = sorted(values)[1:-1]  # drop min and max
            elif len(values) >= 3:
                trimmed = sorted(values)[:-1]  # drop max only
            else:
                trimmed = values
            hourly_avg[hour] = sum(trimmed) / len(trimmed)
            hours_with_data += 1

    quarterly_profile: list[float] = []
    for hour_kwh in hourly_avg:
        quarterly_profile.extend([hour_kwh / 4.0] * 4)
    return quarterly_profile, hours_with_data


def _stop_retrying(view: DailyView) -> DailyView | None:
    """Clear a saved day's pending closing quarter; None if it has none."""
    if not view.finalization_pending:
        return None
    return replace(view, finalization_pending=False)


def _same_instant(a: datetime, b: datetime) -> bool:
    """Equal as instants. Zoned datetimes sharing a ZoneInfo compare by wall
    time and ignore `fold`, so the two passes of the repeated autumn hour
    would otherwise compare equal."""
    return a.astimezone(UTC) == b.astimezone(UTC)


class BatterySystemManager:
    """
    Complete replacement for the original BatterySystemManager.

    This implementation:
    - Preserves ALL original functionality
    - Maintains the exact same API and interface
    - Implements proper component separation
    - Fixes all broken functionality in minimal implementations
    - Can be used as a drop-in replacement
    """

    def __init__(
        self,
        controller: HomeAssistantAPIController | None = None,
        price_source: PriceSource | None = None,
        energy_provider_config: dict | None = None,
        addon_options: dict | None = None,
    ):
        """Initialize with same interface as original BatterySystemManager."""

        # Initialize settings (preserve original defaults)
        self.battery_settings = BatterySettings()
        self.home_settings = HomeSettings()
        self.price_settings = PriceSettings()
        self._energy_provider_config = energy_provider_config or {}

        # Initialize temperature derating (opt-in, disabled by default)
        self.temperature_derating = TemperatureDeratingSettings()
        self.temperature_derating.from_ha_config(addon_options or {})

        # Initialize peak-shaving (opt-in, disabled by default; issue #96)
        self.peak_shaving = PeakShavingSettings()
        self.peak_shaving.from_ha_config(addon_options or {})

        # Store controller reference
        self._controller = controller

        # Initialize core data stores with proper component separation
        self.historical_store = HistoricalDataStore(self.battery_settings)
        self.schedule_store = ScheduleStore()
        self.prediction_snapshot_store = PredictionSnapshotStore()
        self.daily_view_store = DailyViewStore()

        # Initialize specialized components
        self.sensor_collector = SensorCollector(controller, self.battery_settings)

        # Initialize view builder
        self.daily_view_builder = DailyViewBuilder(
            self.historical_store,
            self.schedule_store,
            self.battery_settings,
        )

        # Resolve initial inverter platform from config.
        # On a fresh install no inverter platform is configured yet — the
        # controller stays None until the user completes the setup wizard.
        self.inverter_platform: str | None = self._resolve_initial_platform(
            addon_options or {}
        )
        self.control_mode: str = self._resolve_control_mode(
            addon_options or {}, self.inverter_platform
        )
        self._inverter_controller: InverterController | None = (
            self._create_inverter_controller()
        )

        # Initialize price manager
        if not price_source:
            price_source = self._create_price_source(controller)

        self._price_manager = PriceManager(
            price_source=price_source,
            markup_rate=self.price_settings.markup_rate,
            vat_multiplier=self.price_settings.vat_multiplier,
            additional_costs=self.price_settings.additional_costs,
            tax_reduction=self.price_settings.tax_reduction,
            area=self.price_settings.area,
            spot_multiplier=self.price_settings.spot_multiplier,
            export_spot_multiplier=self.price_settings.export_spot_multiplier,
            grid_tariff_hourly=self.price_settings.grid_tariff_hourly,
            grid_tariff_summer_hourly=self.price_settings.grid_tariff_summer_hourly,
            free_import_price=self._configured_free_import_price(),
            free_import_window_source=self._fetch_free_import_windows,
            power_down_window_source=self._fetch_power_down_windows,
        )
        self._free_import_cap_warned: set[CalendarWindow] = set()

        # Power Down session outcome records for today, seeded from disk on
        # restart by _load_today_from_disk. Appended by
        # _record_power_down_session_outcomes as sessions end; cleared only
        # at the midnight rollover in _handle_special_cases (DailyViewStore
        # keeps every earlier day forever).
        self._power_down_session_outcomes: list[PowerDownSessionOutcome] = []
        # Rate-limits the Octopoints backfill's HA entity read -- see
        # _backfill_power_down_octopoints.
        self._power_down_octopoints_last_checked: datetime | None = None

        # Initialize monitors (created in start() if controller available)
        self._power_monitor = None

        # Current schedule tracking
        self._current_schedule = None
        self._initial_soc_pct = None  # SOC at midnight (%), set at period 0

        # Per-period hardware control (#952, architecture.md → Hardware
        # Control). One lock serialises every write of a period's controls;
        # the minute tick compares with the last *attempted* target so a
        # failed write is retried by the timed retries, not every minute.
        self._control_lock = threading.Lock()
        self._last_attempted: PeriodTarget | None = None
        self._last_applied: PeriodTarget | None = None
        self._pending_failure: PendingFailure | None = None
        # A missing plan is reported once per period, not once per minute.
        self._no_plan_reported_for: datetime | None = None

        # Export-limit curtailment state (#269) — tracks whether the hardware
        # is currently curtailed so release can fire even on a period whose
        # own plan doesn't call for export (see _apply_period_schedule).
        self._export_limit_curtailed: bool = False

        # User force mode (core/bess/force_mode.py); None follows the plan.
        self._force_mode: str | None = None
        # Serialises schedule updates: the scheduler and API-triggered replans
        # run them on different threads, and a cycle that read a force mode
        # before it was cleared must not write its schedule after the replan's.
        self._schedule_update_lock = threading.Lock()

        # When the last optimization ran, where its horizon starts and what it
        # was given -- what a best-start question (#978) is answered from.
        self._last_optimizer_run: tuple[datetime, datetime, dict[str, Any]] | None = (
            None
        )

        # Consumption forecast cache. Only used for the 'load_power_7d_avg'
        # and 'ha_statistics' strategies, whose value is a window of full
        # calendar days ending at today's midnight and so provably can't
        # change intraday — the cache is invalidated on date rollover, not
        # a clock-based TTL (see issue #395). 'sensor'/'fixed' read a cheap,
        # continuously-updating source and always fetch fresh, same as
        # solar's controller.get_solar_forecast() every quarterly run.
        self._consumption_predictions: list[float] | None = None
        self._consumption_predictions_date: date | None = None

        # Critical sensor failure tracking for graceful degradation
        self._critical_sensor_failures = []

        # Hardware write retry: when a write fails, force re-apply next cycle
        self._hardware_write_pending = False

        # Scheduler reference for one-shot retry jobs (set via set_scheduler)
        self._scheduler = None

        # Performance analyses, keyed by everything they read (see
        # analyze_performance). The API calls in from its threadpool.
        self._performance_cache: dict[tuple, PerformanceAnalysis] = {}
        # Analyses being computed, so a second request for the same key waits
        # for the first instead of repeating it. Both guarded by the lock,
        # which is never held while an analysis runs.
        self._performance_pending: dict[tuple, Future[PerformanceAnalysis]] = {}
        self._performance_cache_lock = threading.Lock()

        self._runtime_failure_tracker = RuntimeFailureTracker()
        self._closing_quarter_expiry_checked_on: date | None = None
        # ha_statistics load history derived from the lifetime counters, cached
        # per [today-7, today) window and counter entities:
        # ((start, end, entity_ids), stats, source_stats).
        self._derived_load_history: (
            tuple[
                tuple[datetime, datetime, tuple[str, ...]],
                list[dict],
                dict[str, list[dict]],
            ]
            | None
        ) = None
        self._health_recovery_tracker = HealthRecoveryTracker()
        self._health_failing_since: dict[str, datetime] = {}
        self._sustained_health_failures: set[str] = set()

        # Historical-data-incomplete warning dismissal, keyed to the day and
        # the exact set of missing hours so a new gap (or the same gap
        # recurring on a later day) still surfaces the banner.
        self._dismissed_historical_warning_signature: (
            tuple[str, tuple[int, ...]] | None
        ) = None

        # Inject failure tracker into controller if available
        if self._controller:
            self._controller.failure_tracker = self._runtime_failure_tracker

        logger.debug("BatterySystemManager initialized")

    def set_scheduler(self, scheduler):
        """Set the APScheduler instance for one-shot retry jobs."""
        self._scheduler = scheduler

    @property
    def is_configured(self) -> bool:
        """True when the system has a valid inverter platform and can operate."""
        return self._inverter_controller is not None

    @property
    def controller(self) -> HomeAssistantAPIController:
        """Get the Home Assistant controller."""
        if self._controller is None:
            raise RuntimeError("Controller not initialized - system not started")
        return self._controller

    VALID_PLATFORMS: ClassVar[set[str]] = {
        "growatt_server_min",
        "growatt_server_sph",
        "solax_modbus_growatt_min",
        "solax_modbus_growatt_sph",
        "solax_modbus_native",
        "solis_modbus",
        "huawei_solar_luna2000",
    }

    @staticmethod
    def _resolve_initial_platform(options: dict) -> str | None:
        """Determine inverter platform from startup config.

        ``inverter.platform`` is the source of truth; installs predating it are
        rewritten by ``SettingsStore._migrate_schema()`` before this runs.
        Returns None on a fresh install.
        """
        platform = options.get("inverter", {}).get("platform")
        if not platform:
            logger.info(
                "No inverter platform configured — "
                "system will start in unconfigured mode"
            )
            return None

        assert platform in BatterySystemManager.VALID_PLATFORMS, (
            f"Unknown inverter platform '{platform}', "
            f"expected one of {sorted(BatterySystemManager.VALID_PLATFORMS)}"
        )
        return platform

    VALID_CONTROL_MODES: ClassVar[set[str]] = {"tou", "vpp"}

    # A day whose closing quarter the recorder still cannot supply after this
    # many days is reported once and left as recorded: the recorder has most
    # likely purged it, and every retry re-reads the day's file.
    CLOSING_QUARTER_RETRY_DAYS: ClassVar[int] = 3

    # Performance analyses are CPU-heavy and their inputs rarely change.
    PERFORMANCE_CACHE_SIZE: ClassVar[int] = 32
    # Completed periods an undated request tries, newest first.
    PERFORMANCE_UNDATED_CANDIDATES: ClassVar[int] = 4

    # Strategies whose forecast is a window of full calendar days ending at
    # today's midnight — the value can't change intraday, so it's cached
    # until the date rolls over instead of refetched every quarterly cycle.
    _DATE_CACHED_CONSUMPTION_STRATEGIES: ClassVar[set[str]] = {
        "load_power_7d_avg",
        "ha_statistics",
    }

    @staticmethod
    def _resolve_control_mode(options: dict, platform: str | None) -> str:
        """Determine control_mode for solax_modbus_growatt_min/_sph platforms.

        GEN3 (solax_modbus_growatt_sph) has no working TOU path — it always
        runs "vpp" regardless of what's stored. GEN4 (solax_modbus_growatt_min)
        reads ``inverter.control_mode``, defaulting to "tou" (existing
        behaviour, unchanged for current installs). Other platforms don't use
        this setting at all; it's returned as "tou" but ignored by their
        controllers.
        """
        if platform == "solax_modbus_growatt_sph":
            return "vpp"
        mode = options.get("inverter", {}).get("control_mode", "tou")
        assert mode in BatterySystemManager.VALID_CONTROL_MODES, (
            f"Unknown control_mode '{mode}', "
            f"expected one of {sorted(BatterySystemManager.VALID_CONTROL_MODES)}"
        )
        return mode

    @property
    def _supports_charge_rate_control(self) -> bool:
        if not self._inverter_controller:
            return False
        return self._inverter_controller.supports_charge_rate_control

    @property
    def realtime_fuse_guard_supported(self) -> bool:
        """Can the real-time fuse guard (`HomePowerMonitor`) run here?

        It protects the fuse by throttling the per-period charge rate, so it
        needs a platform that has one. Without it, fuse protection is only
        the DP's planning cap, which works on forecast load (#901). The single
        declaration the monitor's lifecycle, the health check and the
        Settings page all derive from.
        """
        return self._supports_charge_rate_control

    @classmethod
    def realtime_fuse_guard_supported_for(cls, inverter: dict) -> bool:
        """`realtime_fuse_guard_supported` for an ``inverter`` settings section
        that is not running yet (setup wizard, a settings save being
        validated). Reads the same controller capability.
        """
        platform = inverter.get("platform")
        if not platform:
            return False
        controller = cls._build_inverter_controller(
            platform,
            cls._resolve_control_mode({"inverter": inverter}, platform),
            BatterySettings(),
        )
        return controller.supports_charge_rate_control

    def _sync_power_monitor(self) -> None:
        """Make the monitor exist exactly when fuse protection is enabled and
        `realtime_fuse_guard_supported` holds.

        Called wherever either side can change (startup, home settings, a
        control-mode or platform switch), so a monitor never outlives its
        capability -- adjust_charging_power would never call it, while the
        health check would still report it running.
        """
        enabled = self.home_settings.power_monitoring_enabled
        if not (enabled and self.realtime_fuse_guard_supported):
            self._power_monitor = None
            if enabled and self._inverter_controller is not None:
                logger.warning(
                    "Fuse protection is enabled, but %s cannot throttle the "
                    "charge rate in real time: only the day-ahead schedule "
                    "keeps grid import under the fuse, against forecast load. "
                    "Lower the Safety Margin to leave headroom for load the "
                    "forecast misses.",
                    type(self._inverter_controller).__name__,
                )
            return
        if self._power_monitor is None and self._controller is not None:
            self._power_monitor = HomePowerMonitor(
                self._controller,
                home_settings=self.home_settings,
                battery_settings=self.battery_settings,
            )

    @property
    def platform_capabilities(self) -> PlatformCapabilities:
        """What the active platform can express (Phase 4a, D2).

        The single place these facts are read off the controller, so the
        planner and the hardware-write path cannot answer the same question
        two different ways -- the drift shape #282/#497/#511/#537 are all
        instances of. Without a controller the defaults describe the
        TOU-register platform the DP has always assumed, which is what the
        pre-4a `discharge_resolution_kw=None` meant.
        """
        if self._inverter_controller is None:
            return PlatformCapabilities()
        return PlatformCapabilities.from_controller(
            self._inverter_controller, self.battery_settings
        )

    @property
    def export_curtailment_active(self) -> bool:
        """Whether export curtailment is actually in effect for planning.

        Capability-aware, not just the raw user setting (#459 review):
        planning for curtailment on a platform that can't actually do it
        makes outcomes worse than leaving the feature off (see
        optimize_battery_schedule's export_curtailment_active docstring).
        Entity misconfiguration on a supported platform is a separate,
        self-correcting case surfaced by the runtime failure banner in
        _apply_period_schedule, not checked here.
        """
        return (
            self.battery_settings.export_curtailment_enabled
            and self._inverter_controller is not None
            and self._inverter_controller.supports_export_limit_control
        )

    def _create_inverter_controller(self) -> InverterController | None:
        """Create an inverter controller for ``self.inverter_platform``.

        Returns None when no platform is configured (fresh install).
        """
        if not self.inverter_platform:
            return None
        return self._build_inverter_controller(
            self.inverter_platform, self.control_mode, self.battery_settings
        )

    @staticmethod
    def _build_inverter_controller(
        platform: str, control_mode: str, battery_settings: BatterySettings
    ) -> InverterController:
        """Build the controller that runs ``platform`` in ``control_mode``."""
        if platform == "growatt_server_sph":
            return GrowattSphController(battery_settings=battery_settings)
        if platform == "solax_modbus_native":
            return SolaxController(battery_settings=battery_settings)
        if platform == "solis_modbus":
            return SolisModbusController(battery_settings=battery_settings)
        if platform == "huawei_solar_luna2000":
            return HuaweiController(battery_settings=battery_settings)
        if platform == "solax_modbus_growatt_sph":
            return SolaxModbusGrowattSphController(battery_settings=battery_settings)
        if platform == "solax_modbus_growatt_min":
            return SolaxModbusGrowattController(
                battery_settings=battery_settings, control_mode=control_mode
            )
        return GrowattMinController(battery_settings=battery_settings)

    def switch_inverter_platform(self, platform: str) -> None:
        """Switch the inverter controller to a different platform at runtime.

        Called when the user changes the inverter platform in Settings.
        Recreates the inverter controller if the platform actually changed.

        Args:
            platform: Target platform string (one of VALID_PLATFORMS)

        Raises:
            SystemConfigurationError: If platform is not a recognised value.
        """
        if platform not in self.VALID_PLATFORMS:
            raise SystemConfigurationError(
                message=f"Unknown inverter platform '{platform}', "
                f"expected one of {sorted(self.VALID_PLATFORMS)}"
            )

        if platform == self.inverter_platform:
            return

        logger.info(
            "Switching inverter platform: %s → %s",
            self.inverter_platform,
            platform,
        )

        if self._inverter_controller is not None:
            self._inverter_controller.leave_control_mode(self._controller)
        self.inverter_platform = platform
        self.control_mode = self._resolve_control_mode({}, platform)
        self._inverter_controller = self._create_inverter_controller()
        logger.info(
            "Inverter controller recreated: %s",
            type(self._inverter_controller).__name__,
        )
        self._sync_power_monitor()
        self._drop_unsupported_force_mode()

    def switch_control_mode(self, control_mode: str) -> None:
        """Switch control_mode (tou/vpp) for the current Growatt-modbus platform.

        Only meaningful for ``solax_modbus_growatt_min`` (GEN4) — GEN3
        (``solax_modbus_growatt_sph``) always runs "vpp" and rejects any
        other value, since it has no working TOU path.

        Args:
            control_mode: "tou" or "vpp"

        Raises:
            SystemConfigurationError: If control_mode is invalid, or the
                current platform doesn't use this setting.
        """
        if control_mode not in self.VALID_CONTROL_MODES:
            raise SystemConfigurationError(
                message=f"Unknown control_mode '{control_mode}', "
                f"expected one of {sorted(self.VALID_CONTROL_MODES)}"
            )
        if self.inverter_platform not in (
            "solax_modbus_growatt_min",
            "solax_modbus_growatt_sph",
        ):
            raise SystemConfigurationError(
                message=f"control_mode is not applicable to platform "
                f"'{self.inverter_platform}'"
            )
        if (
            self.inverter_platform == "solax_modbus_growatt_sph"
            and control_mode != "vpp"
        ):
            raise SystemConfigurationError(
                message="solax_modbus_growatt_sph (GEN3) has no working TOU "
                "path — control_mode must be 'vpp'"
            )

        if control_mode == self.control_mode:
            return

        logger.info(
            "Switching Growatt-modbus control_mode: %s -> %s",
            self.control_mode,
            control_mode,
        )
        self._inverter_controller.leave_control_mode(self._controller)
        self.control_mode = control_mode
        self._inverter_controller = self._create_inverter_controller()
        logger.info(
            "Inverter controller recreated: %s",
            type(self._inverter_controller).__name__,
        )
        self._sync_power_monitor()
        self._drop_unsupported_force_mode()

    def _configured_free_import_price(self) -> float:
        """Buy price during an Octoplus free-import window.

        Only the Octopus provider exposes the setting; every other provider
        prices a window at the documented default.
        """
        config = self._energy_provider_config
        if config.get("provider") != "octopus":
            return FREE_IMPORT_PRICE
        return float(config["octopus"]["free_import_price"])

    def _fetch_free_import_windows(
        self, start: datetime, end: datetime
    ) -> list[CalendarWindow]:
        """Read the Octoplus free-import windows for PriceManager's refresh.

        Only the Octopus provider has a power-up calendar; no configured
        calendar means no windows, exactly as before the feature. Each
        fetched list is checked against the free allowance
        (_warn_on_free_allowance_overrun).
        """
        if self._controller is None:
            raise SystemConfigurationError(
                message="Cannot read free import windows without a Home Assistant controller"
            )
        config = self._energy_provider_config
        if config.get("provider") != "octopus":
            return []
        calendar_entity = config["octopus"]["power_up_calendar_entity"]
        if not calendar_entity:
            return []
        windows = self._controller.get_calendar_windows(calendar_entity, start, end)
        self._warn_on_free_allowance_overrun(windows)
        return windows

    def _warn_on_free_allowance_overrun(self, windows: list[CalendarWindow]) -> None:
        """Warn once per window this install could import past the free allowance in.

        A Weekend Happy Hour is free only up to 16 kWh, which the DP does not
        model (it has no tiered price), so the plan treats all of it as free.
        """
        home = self.home_settings
        max_import_kw = home.max_fuse_current * home.voltage * home.phase_count / 1000
        for window in windows:
            window_hours = (window.end - window.start).total_seconds() / 3600
            if (
                max_import_kw * window_hours > FREE_IMPORT_CAP_KWH
                and window not in self._free_import_cap_warned
            ):
                self._free_import_cap_warned.add(window)
                logger.warning(
                    "Free import window %s - %s: this grid connection can import "
                    "%.1f kWh, above the %.0f kWh free allowance; the plan treats "
                    "all of it as free",
                    window.start.isoformat(),
                    window.end.isoformat(),
                    max_import_kw * window_hours,
                    FREE_IMPORT_CAP_KWH,
                )

    def _fetch_power_down_windows(
        self, start: datetime, end: datetime
    ) -> list[CalendarWindow]:
        """Read the Octoplus Power Down joined-session windows for PriceManager's refresh.

        Only the Octopus provider has a power-down calendar, and only when the
        feature is enabled and a calendar is configured -- checked here, before
        touching the controller, so a disabled feature never issues an HA call.
        """
        config = self._energy_provider_config
        if config.get("provider") != "octopus":
            return []
        octopus_config = config["octopus"]
        if not octopus_config["power_down_enabled"]:
            return []
        calendar_entity = octopus_config["power_down_calendar_entity"]
        if not calendar_entity:
            return []
        if self._controller is None:
            raise SystemConfigurationError(
                message="Cannot read Power Down session windows without a Home Assistant controller"
            )
        return self._controller.get_calendar_windows(calendar_entity, start, end)

    def _create_price_source(self, controller) -> PriceSource:
        """Create the appropriate price source based on energy_provider config.

        Supports four price providers:
        - "nordpool_hacs": Custom Nordpool sensor component (HACS)
        - "nordpool_official": Official HA Nordpool integration via service calls
        - "octopus": Octopus Energy Agile tariff via HA event entities
        - "entsoe": ENTSO-e Transparency Platform sensor (e.g. Belpex)

        Args:
            controller: HomeAssistantAPIController instance

        Returns:
            Configured PriceSource instance
        """
        config = self._energy_provider_config
        provider = config["provider"]

        if provider == "octopus":
            octopus_config = config["octopus"]
            price_source = OctopusEnergySource(
                ha_controller=controller,
                import_today_entity=octopus_config["import_today_entity"],
                import_tomorrow_entity=octopus_config["import_tomorrow_entity"],
                export_today_entity=octopus_config["export_today_entity"],
                export_tomorrow_entity=octopus_config["export_tomorrow_entity"],
            )
            logger.info("Using Octopus Energy Agile tariff price source")
            return price_source

        if provider == "nordpool_official":
            nordpool_official_config = config["nordpool_official"]
            config_entry_id = nordpool_official_config["config_entry_id"]
            price_source = OfficialNordpoolSource(
                controller,
                config_entry_id,
                area=self.price_settings.area,
            )
            logger.info("Using official Home Assistant Nordpool integration")
            return price_source

        if provider == "nordpool_hacs":
            hacs_config = config["nordpool_hacs"]
            logger.info("Using HACS custom Nordpool sensor integration")
            return HomeAssistantSource(
                controller,
                entity=hacs_config["entity"],
            )

        if provider == "entsoe":
            entsoe_config = config["entsoe"]
            logger.info("Using ENTSO-e Transparency Platform price source")
            return EntsoeSource(
                ha_controller=controller,
                entity=entsoe_config["entity"],
            )

        raise SystemConfigurationError(
            message=f"Unknown energy provider: {provider!r}. Must be 'nordpool_hacs', 'nordpool_official', 'octopus', or 'entsoe'."
        )

    def start(self, status_callback=None) -> None:
        """Start the system - preserves original functionality.

        On a fresh install where no inverter is configured the system starts
        in an unconfigured state.  The web UI is still reachable so the user
        can complete the setup wizard, which will call
        ``switch_inverter_platform()`` to finish initialization.

        Args:
            status_callback: Optional callable(str) invoked with a human-readable
                description before each startup step, for live UI progress.
        """

        def _status(msg: str) -> None:
            if status_callback:
                status_callback(msg)

        if not self.is_configured:
            logger.info(
                "System is unconfigured — skipping hardware initialization. "
                "Complete the setup wizard to begin operation."
            )
            return

        try:
            if self._controller:
                # Warm the price cache once, synchronously, before the first
                # optimization runs — the quarterly cycle reads cache-only and
                # never fetches on the scheduler thread (#709). The recurring
                # refresh is a dedicated scheduler job (app.py).
                _status("Fetching electricity prices...")
                self._price_manager.refresh_cache()

                self._sync_power_monitor()

                # Run health check before we start using sensors
                _status("Checking sensor health...")
                self._run_health_check()

                # Initialize schedule from inverter before SOC sync so cached
                # periods are available (required for SPH write-back)
                _status("Reading inverter schedule...")
                self._initialize_tou_schedule_from_inverter()

                # Write initial hardware config (SOC limits, legacy slot cleanup, etc.)
                _status("Syncing battery limits...")
                try:
                    self._inverter_controller.initialize_hardware(self._controller)
                except Exception as e:
                    logger.warning(
                        "Could not complete hardware initialization at startup "
                        "(inverter may be temporarily unreachable): %s. "
                        "Inverter will retain its current settings. System startup will continue.",
                        e,
                    )

                # Initialize historical data - using improved sensor collector
                _status("Fetching historical data...")
                self._fetch_and_initialize_historical_data(
                    status_callback=status_callback
                )

                # Fetch predictions
                _status("Almost there — fetching predictions...")
                self._fetch_predictions()

            self.log_system_startup()
            logger.info("BatterySystemManager started successfully")

        except Exception as e:
            logger.error(f"Failed to start BatterySystemManager: {e}")
            raise

    def set_demo_mode(self, enabled: bool) -> None:
        """Switch between demo and live mode.

        Sets the HA controller's test mode flag. When going live, mirrors the
        startup sequence: read current inverter state first (required by some
        controllers before they can write SOC limits), then run hardware init.
        """
        self._controller.set_test_mode(enabled)
        if not enabled and self._inverter_controller is not None:
            try:
                self._initialize_tou_schedule_from_inverter()
                self._inverter_controller.initialize_hardware(self._controller)
            except Exception as e:
                logger.warning(
                    "Could not complete hardware initialization on transition to live "
                    "(inverter may be temporarily unreachable): %s. "
                    "Inverter will retain its current settings.",
                    e,
                )

    @property
    def supported_force_modes(self) -> frozenset[str]:
        """Force modes the configured inverter platform can execute (none
        without one)."""
        if self._inverter_controller is None:
            return frozenset()
        return self._inverter_controller.SUPPORTED_FORCE_MODES

    @property
    def recent_optimizer_run(self) -> tuple[datetime, dict[str, Any]] | None:
        """Horizon start and inputs of the last optimization, or None when it is
        too old to describe the battery and prices as they are now."""
        last_run = self._last_optimizer_run
        if last_run is None:
            return None
        ran_at, horizon_start, optimizer_inputs = last_run
        if time_utils.now() - ran_at > OPTIMIZER_RUN_MAX_AGE:
            return None
        return horizon_start, optimizer_inputs

    @property
    def schedule_write_pending(self) -> bool:
        """Whether the last TOU / period-list write failed and waits for the
        next cycle -- the inverter still holds the schedule before it."""
        return self._hardware_write_pending

    @property
    def force_mode(self) -> str | None:
        """The active force mode, or None while the plan is followed."""
        return self._force_mode

    def set_force_mode(self, mode: str | None) -> None:
        """Hold the inverter in ``mode`` until cleared with None, overriding the plan.

        The optimizer keeps planning; only what is commanded follows the
        override. The period write reads the mode at each reconcile, so a
        caller that wants it on the inverter now reconciles the current period
        (`ApplyTrigger.FORCE_MODE`); the TOU / period-list sync follows at the
        next schedule update.

        Raises:
            SystemConfigurationError: ``mode`` is not one the configured
                inverter platform supports.
        """
        if mode is not None and mode not in self.supported_force_modes:
            raise SystemConfigurationError(
                message=(
                    f"Force mode '{mode}' is not supported on inverter platform "
                    f"'{self.inverter_platform}'; supported: "
                    f"{sorted(self.supported_force_modes)}"
                )
            )
        if mode == self._force_mode:
            return
        if mode is None:
            logger.warning(
                "FORCE MODE CLEARED (was %s): returning to the optimizer's plan",
                self._force_mode,
            )
        else:
            logger.warning(
                "FORCE MODE SET: %s -- overriding the optimizer's plan until cleared",
                mode,
            )
        self._force_mode = mode

    def _drop_unsupported_force_mode(self) -> None:
        """Clear a force mode the current inverter platform cannot execute.

        Reached when the platform changes under an active override. The mode
        is dropped rather than kept, because commanding it would no longer
        mean what the user asked for, and the drop is recorded so the
        dashboard says so instead of the override silently vanishing.
        """
        if self._force_mode is None or self._force_mode in self.supported_force_modes:
            return
        dropped = self._force_mode
        self._force_mode = None
        self._runtime_failure_tracker.record_failure(
            category="force_mode",
            operation=f"Force mode {dropped} cleared",
            error=SystemConfigurationError(
                message=(
                    f"Force mode '{dropped}' is not supported on inverter "
                    f"platform '{self.inverter_platform}'"
                )
            ),
        )
        logger.error(
            "FORCE MODE CLEARED: %s is not supported on inverter platform '%s'",
            dropped,
            self.inverter_platform,
        )

    def reinitialize_historical_data(self) -> None:
        """Re-run the historical recorder backfill.

        Called after the setup wizard configures sensors so that today's
        history is available for the first optimization run.
        Re-resolves sensor entity IDs first (they were empty at startup
        before the wizard ran), then clears and refills the historical store.
        """
        logger.info("Re-initializing historical data after wizard setup")
        self.sensor_collector.re_resolve_sensors()
        self.historical_store.clear()
        self._fetch_and_initialize_historical_data()

    def update_battery_schedule(self, prepare_next_day: bool = False) -> bool:
        """Main schedule update method for quarterly resolution.

        One update runs at a time; a call made while another is running waits
        for it, so the later call's view of the settings is what is commanded.
        The period is read once the wait is over: it may have crossed a quarter.
        """
        with self._schedule_update_lock:
            return self._update_battery_schedule(
                time_utils.timestamp_to_period_index(time_utils.now()),
                prepare_next_day,
            )

    def _update_battery_schedule(
        self, current_period: int, prepare_next_day: bool = False
    ) -> bool:
        if not self.is_configured:
            logger.warning(
                "update_battery_schedule called on unconfigured system — skipping"
            )
            return False

        # Input validation (no upper bound due to DST transitions)
        if current_period < 0:
            logger.error("Invalid period: %d (must be non-negative)", current_period)
            raise SystemConfigurationError(
                message=f"Invalid period: {current_period} (must be non-negative)"
            )

        if prepare_next_day:
            logger.info(
                "Preparing schedule for next day at period %d (%s)",
                current_period,
                format_period(current_period),
            )
        else:
            logger.info(
                "Updating battery schedule for period %d (%s)",
                current_period,
                format_period(current_period),
            )

        is_first_run = self._current_schedule is None
        # Read once: an API call may change the mode while this cycle runs.
        force_mode = self._force_mode

        try:
            # Handle special cases (midnight, next day prep)
            self._handle_special_cases(current_period, prepare_next_day, is_first_run)

            # Get price data
            prices, price_entries = self._get_price_data(prepare_next_day)
            if not prices:
                logger.warning("Schedule update aborted: No price data available")
                return False

            # Update energy data for completed period
            self._update_energy_data(current_period, is_first_run, prepare_next_day)

            # Get current battery state
            current_soc = self._get_current_battery_soc()
            if current_soc is None:
                logger.error("Failed to get battery SOC")
                return False

            # Gather optimization data
            optimization_data_result = self._gather_optimization_data(
                current_period, current_soc, prepare_next_day, len(prices)
            )

            if optimization_data_result is None:
                logger.error("Failed to gather optimization data")
                return False

            optimization_period, optimization_data = optimization_data_result

            # Run optimization using DP algorithm
            optimization_result = self._run_optimization(
                optimization_period,
                optimization_data,
                prices,
                price_entries,
                prepare_next_day,
            )

            if optimization_result is None:
                logger.error("Failed to optimize battery schedule")
                return False

            # Capture the full-horizon economic summary before
            # _create_updated_schedule rescopes result.economic_summary to
            # today-only in place (see _create_updated_schedule). The DP
            # results table logs the full extended horizon, so the Summary
            # block must come from the full-horizon summary, not the
            # today-scoped one — otherwise table and Summary silently
            # disagree in the same log block.
            full_horizon_summary = optimization_result.economic_summary

            # Create new schedule
            temp_schedule = self._create_updated_schedule(
                optimization_period,
                optimization_result,
                prices,
                optimization_data,
                is_first_run,
                prepare_next_day,
            )

            if temp_schedule is None:
                logger.error("Failed to create updated schedule")
                return False

            if force_mode is not None:
                forced_from = 0 if prepare_next_day else current_period
                temp_schedule = apply_force_mode(
                    temp_schedule,
                    force_mode,
                    forced_from,
                    self.battery_settings,
                    self.home_settings,
                    self.platform_capabilities,
                    home_consumption=optimization_data["full_consumption"],
                    solar_production=optimization_data["full_solar"],
                )
                logger.warning(
                    "FORCE MODE ACTIVE: %s from period %d -- the inverter follows "
                    "the override, not the optimizer's plan",
                    force_mode,
                    forced_from,
                )

            # Determine if we should apply the new schedule
            should_apply, reason = self._should_apply_schedule(
                is_first_run,
                current_period,
                prepare_next_day,
                optimization_period,
                temp_schedule,
            )

            # Apply schedule if needed
            if should_apply:
                self._apply_schedule(
                    current_period,
                    temp_schedule,
                    reason,
                    prepare_next_day,
                )
            else:
                # Update display data even when nothing changes on hardware.
                # Applied TOU/VPP state on self._inverter_controller is left
                # untouched — there's only ever one instance now (#369), so
                # there's nothing to carry forward or swap in. current_schedule
                # IS refreshed here (unlike TOU/VPP state) for the display
                # paths that read it. The per-period hardware write reads the
                # schedule store by period start, not these arrays (#952).
                # Nothing in the plan changed, but the inverter may still have
                # lost a segment we programmed or restored one we did not
                # (issue #551). Since #554 the write path is skipped on cycles
                # like this one, so without re-asserting here nothing would
                # look at the inverter again until the plan itself changed.
                # A no-op on platforms that rewrite everything anyway, and a
                # no-op here too when the inverter already agrees.
                if self._controller is not None and not prepare_next_day:
                    try:
                        self._inverter_controller.reconcile_hardware(
                            self._controller, current_period
                        )
                    except Exception as e:
                        # Same handling as a failed apply: record it so the
                        # next cycle retries, and let the optimization stand —
                        # it needs no inverter at all.
                        self._hardware_write_pending = True
                        logger.error(
                            "Could not re-assert the schedule on the inverter: "
                            "%s — will retry next cycle",
                            e,
                        )

                self._current_schedule = temp_schedule
                self._inverter_controller.strategic_intents = (
                    temp_schedule.strategic_intents
                )
                self._inverter_controller.current_schedule = temp_schedule

            # Capture prediction snapshot after schedule is applied
            if not prepare_next_day:
                self._capture_prediction_snapshot(
                    optimization_period=optimization_period,
                    optimization_result=optimization_result,
                )

            # Apply current period settings
            if not prepare_next_day:
                period_applied = self._apply_period_schedule(current_period)
                logger.info(
                    "Applied period settings for period %d (%s)",
                    current_period,
                    format_period(current_period),
                )
                if period_applied:
                    self._dismiss_superseded_rebuild_failure()

            # Log the applied schedule tables and the DP results table only
            # when the schedule actually changed. On quiet keep cycles both
            # are byte-identical to what was already logged, and re-dumping
            # them every 15 minutes is what grew the daily log to 2.3MB.
            if should_apply:
                # Reaching here means prices were non-empty (guarded above),
                # and prices are derived from price_entries — so it is safe.
                assert price_entries is not None
                remaining_entries = price_entries[optimization_period:]
                buy_prices, sell_prices = self._extract_buy_sell_prices(
                    remaining_entries
                )
                print_optimization_results(
                    optimization_result,
                    buy_prices,
                    sell_prices,
                    economic_summary=full_horizon_summary,
                )
                self.log_battery_schedule(current_period)

            return True

        except Exception as e:
            logger.error(f"Failed to update battery schedule: {e}")
            return False

    def log_battery_schedule(self, current_period: int) -> None:
        """Log the current battery schedule."""
        if not self.is_configured:
            return
        if not self._current_schedule:
            logger.warning("No current schedule available for reporting")
            return

        # Log Growatt TOU schedule and detailed schedule
        self._inverter_controller.log_current_TOU_schedule(
            "=== GROWATT TOU SCHEDULE ==="
        )
        self._inverter_controller.log_detailed_schedule(
            "=== GROWATT DETAILED SCHEDULE ==="
        )

    def _capture_prediction_snapshot(
        self,
        optimization_period: int,
        optimization_result: OptimizationResult,
    ) -> None:
        """Capture snapshot of predictions and actuals using DailyView.

        Args:
            optimization_period: Period when optimization ran (0-95)
            optimization_result: Result from DP optimization
        """
        try:
            # Build daily view (merges actuals + predictions), then attach
            # today's Power Down session outcomes -- DailyViewBuilder only
            # merges period data, it doesn't know about this feature.
            daily_view = replace(
                self.daily_view_builder.build_daily_view(
                    optimization_period, self.export_curtailment_active
                ),
                power_down_sessions=self._power_down_session_outcomes,
            )

            # Get current Growatt schedule
            growatt_schedule = self._inverter_controller.tou_intervals.copy()

            # Store snapshot
            self.prediction_snapshot_store.store_snapshot(
                snapshot_timestamp=time_utils.now(),
                optimization_period=optimization_period,
                daily_view=daily_view,
                growatt_schedule=growatt_schedule,
                predicted_daily_savings=(
                    optimization_result.economic_summary.grid_to_battery_solar_savings
                    if optimization_result.economic_summary
                    else 0.0
                ),
            )

            logger.debug(
                "Captured prediction snapshot at period %d with %d TOU intervals",
                optimization_period,
                len(growatt_schedule),
            )

        except Exception as e:
            logger.warning(f"Failed to capture prediction snapshot: {e}")

    def _initialize_tou_schedule_from_inverter(self) -> None:
        """Initialize schedule from current inverter settings."""
        try:
            logger.info("Reading current TOU schedule from inverter")

            if self._controller is None:
                logger.error(
                    "Controller is not available for reading inverter segments"
                )
                return

            current_hour = time_utils.now().hour
            self._inverter_controller.read_and_initialize_from_hardware(
                self._controller, current_hour
            )

        except Exception as e:
            logger.error(f"Failed to read current inverter schedule: {e}")

    def _load_historical_seed(self, current_period: int) -> bool:
        """Seed the historical store from BESS_HISTORICAL_SEED_FILE if set.

        Returns True if seeding succeeded and the recorder backfill should be skipped.
        """
        seed_file = os.environ.get("BESS_HISTORICAL_SEED_FILE", "")
        if not seed_file:
            return False

        try:
            with open(seed_file, encoding="utf-8") as f:
                periods: list = json.load(f)
        except Exception as e:
            logger.warning("Failed to load historical seed file '%s': %s", seed_file, e)
            return False

        loaded = 0
        for entry in periods:
            if entry is None:
                continue
            try:
                period_data = _period_data_from_dict(entry)
                if period_data.period < current_period:
                    self.historical_store.record_period(period_data.period, period_data)
                    loaded += 1
            except Exception as e:
                logger.warning("Skipping malformed seed period: %s", e)

        logger.info("Historical seed loaded: %d periods from '%s'", loaded, seed_file)
        return loaded > 0

    def _load_today_from_disk(self, current_period: int) -> None:
        """Seed historical_store and power-down outcomes from today's persisted DailyView, if any.

        Only periods marked data_source == "actual" are trusted as real
        recovered data. Periods the file marked "predicted" or "missing"
        (e.g. a period a scheduler tick never got around to recording, see
        issue #403) are deliberately left unseeded so the recorder backfill
        that runs after this can still attempt them.

        Power Down session outcomes are restored verbatim: they are already
        final records of ended sessions (see
        _record_power_down_session_outcomes), not periods to re-derive.
        """
        view = self.daily_view_store.load_day(time_utils.today())
        if view is None:
            return

        self._power_down_session_outcomes = list(view.power_down_sessions)

        seeded = 0
        for period_data in view.periods:
            if period_data.data_source != "actual":
                continue
            if not 0 <= period_data.period < current_period:
                continue
            try:
                self.historical_store.record_period(period_data.period, period_data)
                seeded += 1
            except ValueError as e:
                logger.warning(
                    "Could not seed period %d from disk: %s", period_data.period, e
                )

        if seeded:
            logger.info("Seeded %d period(s) from today's persisted file", seeded)

    def _fetch_and_initialize_historical_data(self, status_callback=None) -> None:
        """Fetch and initialize historical data using quarterly resolution."""
        try:
            now = time_utils.now()
            current_period = time_utils.timestamp_to_period_index(now)

            logger.info(
                f"Fetching historical data - current period: {current_period} ({format_period(current_period)})"
            )

            if current_period > 0 and self._load_historical_seed(current_period):
                self.sensor_collector.warm_readings_cache()
                return

            if current_period > 0:
                self._load_today_from_disk(current_period)

            if current_period > 0:
                # Get prices once for all periods (fetch outside loop to avoid repeated API calls)
                try:
                    buy_prices, sell_prices = self.price_manager.get_available_prices()
                except Exception as e:
                    logger.warning(f"Could not get prices for historical data: {e}")
                    buy_prices, sell_prices = [], []

                # Collect quarterly data for all completed periods
                for period in range(0, current_period):
                    # Report progress at each hour boundary (every 4th period)
                    if status_callback and period % 4 == 0:
                        hour = period // 4
                        total_hours = current_period // 4
                        status_callback(
                            f"Fetching historical data ({hour}/{total_hours}h)..."
                        )
                    if self.historical_store.get_period(period) is not None:
                        continue
                    try:
                        # Collect cumulative sensor readings at period boundary (calculate deltas for energy flows)
                        period_energy_data = self.sensor_collector.collect_energy_data(
                            period
                        )

                        # Calculate economic data using pre-fetched prices
                        if period < len(buy_prices):
                            buy_price = buy_prices[period]
                            sell_price = sell_prices[period]

                            # Calculate battery cycle cost based on actual charging
                            battery_cycle_cost_sek = (
                                period_energy_data.battery_charged
                                * self.battery_settings.cycle_cost_per_kwh
                            )

                            # Use standard economic calculation from EconomicData
                            economic_data = EconomicData.from_energy_data(
                                energy_data=period_energy_data,
                                buy_price=buy_price,
                                sell_price=sell_price,
                                battery_cycle_cost=battery_cycle_cost_sek,
                            )
                        else:
                            # Period beyond available prices
                            economic_data = EconomicData(
                                buy_price=0.0, sell_price=0.0, hourly_savings=0.0
                            )

                        # Store period data with both planned and observed intents
                        # Get DP-planned intent (authoritative) if available
                        planned_intent = self._commanded_intent_for_period(period)
                        # Infer observed intent from actual flows
                        battery_power = period_energy_data.battery_net_change
                        observed = infer_intent_from_flows(
                            battery_power, period_energy_data
                        )

                        period_data = PeriodData(
                            period=period,  # For backward compatibility, still called 'hour'
                            energy=period_energy_data,
                            timestamp=time_utils.now(),
                            data_source="actual",
                            economic=economic_data,
                            decision=DecisionData(
                                strategic_intent=planned_intent or "IDLE",
                                observed_intent=observed,
                            ),
                        )
                        self.historical_store.record_period(period, period_data)

                        logger.debug(
                            f"Stored period {period} ({format_period(period)}): Solar={period_energy_data.solar_production:.3f} kWh, "
                            f"SOC={period_energy_data.battery_soe_start:.1f}%→{period_energy_data.battery_soe_end:.1f}%"
                        )

                    except HistoricalDataUnavailableError as e:
                        # Expected on a cold start before the recorder has
                        # history for this period (fresh install part-way
                        # through the day, or recorder retention shorter than
                        # the gap). The period stays predicted and fills in
                        # once data exists — not a warning-level event.
                        logger.debug(
                            f"No recorder history yet for period {period} "
                            f"({format_period(period)}): {e}"
                        )
                    except Exception as e:
                        logger.warning(
                            f"Failed to collect/store data for period {period} ({format_period(period)}): {e}"
                        )

                # Verify storage using period-based API
                completed_periods = [
                    p
                    for p in range(current_period)
                    if self.historical_store.get_period(p) is not None
                ]

                if completed_periods:
                    # Show the time range covered (start of first period to end of last period)
                    first_period = completed_periods[0]
                    last_period = completed_periods[-1]
                    # Last period END time is 15 minutes after its start
                    last_period_end = last_period + 1
                    logger.info(
                        f"Historical store now contains {len(completed_periods)} periods: "
                        f"{format_period(first_period)} to {format_period(last_period_end)}"
                    )
                else:
                    logger.info("No periods stored in historical store")
            else:
                logger.info("No completed periods, no historical data to fetch")

        except Exception as e:
            logger.error(f"Failed to initialize historical data: {e}")

    def _fetch_predictions(self) -> None:
        """Fetch the consumption forecast and store it.

        Solar has no cache to warm here — _gather_optimization_data fetches
        it live via controller.get_solar_forecast() on every quarterly run.
        """
        try:
            if self._controller is None:
                logger.warning("Cannot fetch predictions: controller is not available")
                return

            consumption_predictions = self._get_consumption_profile()

            # Store the predictions (this was missing!)
            if consumption_predictions:
                self._consumption_predictions = consumption_predictions
                self._consumption_predictions_date = time_utils.today()
                logger.debug(
                    "Fetched consumption predictions: %s",
                    [round(value, 1) for value in consumption_predictions],
                )
            else:
                logger.warning(
                    "Invalid consumption predictions format, keeping defaults"
                )

        except Exception as e:
            logger.warning(f"Failed to fetch predictions: {e}")

        # Parallel evaluation: compare HA statistics forecast with primary strategy
        strategy = self.home_settings.consumption_strategy
        if strategy != "ha_statistics" and self._consumption_predictions:
            try:
                ha_stats_forecast = self._get_ha_statistics_forecast()
                primary_total = sum(self._consumption_predictions)
                ha_stats_total = sum(ha_stats_forecast)
                logger.info(
                    "Consumption forecast comparison — %s: %.1f kWh/day, "
                    "ha_statistics: %.1f kWh/day",
                    strategy,
                    primary_total,
                    ha_stats_total,
                )
                for label, period in [
                    ("02:00", 8),
                    ("08:00", 32),
                    ("14:00", 56),
                    ("20:00", 80),
                ]:
                    primary_val = sum(
                        self._consumption_predictions[period : period + 4]
                    )
                    ha_stats_val = sum(ha_stats_forecast[period : period + 4])
                    logger.info(
                        "  %s — %s: %.2f kWh/h, ha_statistics: %.2f kWh/h",
                        label,
                        strategy,
                        primary_val,
                        ha_stats_val,
                    )
            except Exception as e:
                logger.debug("HA statistics comparison unavailable: %s", e)

    def get_consumption_forecast_comparison(self) -> dict:
        """Return forecasts from ALL available strategies plus actual consumption.

        Returns:
            Dict with keys: active_strategy, strategies, actual_hourly,
            actual_hours_available. Each strategy entry has: name, forecast
            (96 floats or None), total_kwh, available, error, is_active.
            actual_hourly is a 24-element list (kWh per hour, None for
            hours without complete actual data).
        """
        active_strategy = self.home_settings.consumption_strategy
        strategy_names = ["sensor", "fixed", "load_power_7d_avg", "ha_statistics"]
        results = []

        for name in strategy_names:
            entry: dict = {
                "name": name,
                "forecast": None,
                "total_kwh": None,
                "available": False,
                "error": None,
                "is_active": name == active_strategy,
            }
            try:
                if name == "sensor":
                    forecast = self.controller.get_estimated_consumption()
                elif name == "fixed":
                    quarterly = self.home_settings.default_hourly / 4.0
                    forecast = [quarterly] * 96
                elif name == "load_power_7d_avg":
                    forecast = self._get_load_power_7d_avg_forecast()
                elif name == "ha_statistics":
                    forecast = self._get_ha_statistics_forecast()
                else:
                    continue

                entry["forecast"] = forecast
                entry["total_kwh"] = sum(forecast)
                entry["available"] = True
            except Exception as e:
                entry["error"] = str(e)

            results.append(entry)

        # Get today's actual consumption from the daily view
        actual_hourly: list[float | None] = [None] * 24
        actual_hours = 0
        try:
            daily_view = self.get_current_daily_view()
            for hour in range(24):
                base = hour * 4
                # Only include hours where all 4 quarter-periods have actual data
                periods = [
                    daily_view.periods[base + q]
                    for q in range(4)
                    if base + q < len(daily_view.periods)
                ]
                if len(periods) == 4 and all(
                    p.data_source == "actual" for p in periods
                ):
                    actual_hourly[hour] = sum(
                        p.energy.home_consumption for p in periods
                    )
                    actual_hours += 1
        except Exception as e:
            logger.warning("Failed to fetch actual consumption data: %s", e)

        return {
            "active_strategy": active_strategy,
            "strategies": results,
            "actual_hourly": actual_hourly,
            "actual_hours_available": actual_hours,
        }

    def _apply_consumption_overlay(
        self,
        consumption_predictions: list[float],
        period_count: int,
        prepare_next_day: bool,
    ) -> tuple[list[float], list[bool] | None]:
        """Compose the user's declared consumption changes onto the forecast.

        Args:
            consumption_predictions: The forecast as the configured strategy
                produced it, already extended to cover the horizon.
            period_count: Periods in the horizon.
            prepare_next_day: Whether this horizon starts at tomorrow 00:00
                rather than today 00:00 — which day index 0 refers to.

        Returns:
            The composed forecast, or the input unchanged when no overlay
            entity is configured or its blocks are malformed (the latter is
            recorded as a runtime failure); and the per-period discharge
            block from ``grid_only`` blocks (#936), or None when no
            ``grid_only`` block touches the horizon.

        """
        try:
            blocks = self.controller.get_consumption_overlay_blocks()
        except ConsumptionOverlayError as e:
            # Not a silent fallback: the failure goes on the dashboard and the
            # log at ERROR, so the user knows their declared changes are being
            # ignored. Raising instead would let one bad render of an external
            # feed (e.g. a heat-pump planner) freeze battery planning at the
            # last good schedule.
            logger.error(
                "Planned consumption changes are unusable, planning without them: %s",
                e,
            )
            self._runtime_failure_tracker.record_failure_once(
                category="CONSUMPTION_OVERLAY",
                operation=(
                    "Planned consumption changes entity could not be read — "
                    "they are being ignored until the template is fixed"
                ),
                error=e,
            )
            return consumption_predictions, None
        self._runtime_failure_tracker.dismiss_by_category("CONSUMPTION_OVERLAY")

        if not blocks:
            # Nothing declared today. Dismiss any stale clamp warning first —
            # deleting the offending block is the obvious way a user expects
            # to clear it, and returning before the dismiss below made that
            # impossible.
            self._runtime_failure_tracker.dismiss_by_category(
                "CONSUMPTION_OVERLAY_CLAMPED"
            )
            return consumption_predictions, None

        first_period = (
            time_utils.get_period_count(time_utils.today()) if prepare_next_day else 0
        )
        period_starts = period_starts_from(
            time_utils.period_index_to_timestamp(first_period), period_count
        )

        result = apply_overlay(
            consumption_predictions[:period_count], period_starts, blocks
        )

        logger.info(
            "Applied planned consumption changes: %d entr(y/ies), %.1f kWh net over the horizon",
            len(blocks),
            sum(result.values) - sum(consumption_predictions[:period_count]),
        )

        if result.clamped_periods:
            logger.warning(
                "Planned consumption changes subtracted more than the forecast held in "
                "%d period(s); those were clamped to zero",
                result.clamped_periods,
            )
            self._runtime_failure_tracker.record_failure_once(
                category="CONSUMPTION_OVERLAY_CLAMPED",
                operation=(
                    f"Planned consumption changes clamped {result.clamped_periods} "
                    f"period(s) to zero — a subtract block removes more "
                    f"load than the forecast contains"
                ),
                error=ValueError("overlay subtraction exceeded base forecast"),
            )
        else:
            self._runtime_failure_tracker.dismiss_by_category(
                "CONSUMPTION_OVERLAY_CLAMPED"
            )

        if not any(result.discharge_blocked):
            return result.values, None
        logger.info(
            "Planned consumption changes: battery discharge blocked in %d "
            "grid-only period(s)",
            sum(result.discharge_blocked),
        )
        return result.values, result.discharge_blocked

    def _power_down_export_targets(
        self, period_count: int, prepare_next_day: bool
    ) -> tuple[list[float] | None, list[float | None] | None]:
        """Per-period Octoplus Power Down export targets and session import caps.

        Turns joined Power Down session windows (PriceManager.get_power_down_windows(),
        never applied to prices -- see its docstring) into the two optimizer
        inputs built together here because both come from the same
        session-to-period mapping:

        - export target (kWh, min_grid_export_kwh_per_period): placed on the
          first remaining whole periods of each session, rolled over against
          realized export so far;
        - session import cap (kWh, session_import_cap_kwh_per_period): 0.0 on
          every remaining period of a session still in the horizon, so the DP
          plans no grid import there. "Constrain, don't raise" (#429) still
          lets an empty battery import the load it must.

        Placement and rollover rule: each call recomputes from scratch. For a
        session's periods that fall before "now" (only possible when
        ``prepare_next_day`` is False -- a next-day horizon is entirely
        future), realized ``grid_exported`` is summed from
        ``historical_store``. The shortfall (target minus realized, floored at
        zero) is spread evenly over the first
        ``max(1, ceil(minutes/15) - completed_periods)`` of the session's
        still-remaining periods -- fewer if the session has fewer left, and
        none if the shortfall is already zero. Completed session periods
        shrink the placement count whether or not they met their own share:
        a 30-minute pulse whose first (of two) periods delivered exactly its
        0.25 kWh share puts the remaining 0.25 kWh on the next period alone,
        not spread back over two -- stretching the pulse to a lower sustained
        rate over more periods would defeat "export at the configured power
        for the configured duration." The ``max(1, ...)`` floor is what lets
        a first-period miss put the *entire* target on the very next period
        instead of vanishing once completed periods reach the configured
        count. A session that has fully ended before this horizon is
        ignored; the import cap is applied to every remaining period
        regardless of whether a target is still owed.

        Args:
            period_count: Periods in the horizon.
            prepare_next_day: Whether this horizon starts at tomorrow 00:00
                rather than today 00:00 -- which day index 0 refers to.

        Returns:
            (export_targets, session_import_caps), each `period_count` long,
            or (None, None) when the feature is off, the provider isn't
            Octopus, no calendar is configured, or no session touches this
            horizon.

        Raises:
            SystemConfigurationError: power_down_export_minutes is not a
                multiple of 15 in 15..60.
        """
        config = self._energy_provider_config
        if config.get("provider") != "octopus":
            return None, None
        octopus_config = config["octopus"]
        if not octopus_config["power_down_enabled"]:
            return None, None
        if not octopus_config["power_down_calendar_entity"]:
            return None, None

        export_minutes = int(octopus_config["power_down_export_minutes"])
        if export_minutes % 15 != 0 or not 15 <= export_minutes <= 60:
            raise SystemConfigurationError(
                message=(
                    "energy_provider.octopus.power_down_export_minutes must be "
                    f"a multiple of 15 between 15 and 60, got {export_minutes}"
                )
            )
        periods_needed = export_minutes // 15
        export_kw = float(octopus_config["power_down_export_kw"])
        target_kwh = export_kw * 0.25 * periods_needed

        windows = self._price_manager.get_power_down_windows()
        if not windows:
            return None, None

        # Period 0 of this horizon is tomorrow 00:00 when preparing the next
        # day's plan, today 00:00 otherwise -- the same offset
        # _add_timestamps_to_period_data uses in the opposite direction.
        day_offset = (
            time_utils.get_period_count(time_utils.today()) if prepare_next_day else 0
        )
        current_period = (
            None if prepare_next_day else time_utils.get_current_period_index()
        )

        export_targets = [0.0] * period_count
        session_import_caps: list[float | None] = [None] * period_count
        session_found = False

        for window in windows:
            try:
                abs_start = time_utils.timestamp_to_period_index(window.start)
                abs_end = time_utils.timestamp_to_period_index(window.end)
            except ValueError:
                # Outside today/tomorrow entirely -- not reachable from this
                # horizon, whichever day it starts on.
                continue
            session_periods = [
                p
                for p in range(abs_start - day_offset, abs_end - day_offset)
                if 0 <= p < period_count
            ]
            if not session_periods:
                continue
            session_found = True
            for p in session_periods:
                session_import_caps[p] = 0.0

            if current_period is None:
                # prepare_next_day: the whole session is still ahead of
                # tonight's plan, so there is nothing to roll over.
                remaining_periods = session_periods
                target_kwh_remaining = target_kwh
                placement_count = periods_needed
            else:
                remaining_periods = [p for p in session_periods if p >= current_period]
                completed_periods = [p for p in session_periods if p < current_period]
                realized_export = 0.0
                for p in completed_periods:
                    record = self.historical_store.get_period(p)
                    if record is not None:
                        realized_export += record.energy.grid_exported
                target_kwh_remaining = max(0.0, target_kwh - realized_export)
                # A completed period counts against the pulse duration
                # whether or not it met its own share -- otherwise a
                # partially-met early slot would spread the shortfall back
                # over more periods than configured, stretching the pulse to
                # a lower sustained rate instead of keeping it at the
                # configured power. The max(1, ...) floor is what still lets
                # a fully-missed first slot put the whole target on the very
                # next period once completed_periods reaches periods_needed.
                placement_count = max(1, periods_needed - len(completed_periods))

            if not remaining_periods or target_kwh_remaining <= 0:
                continue
            placement = remaining_periods[:placement_count]
            per_period = target_kwh_remaining / len(placement)
            for p in placement:
                export_targets[p] += per_period

        if not session_found:
            return None, None
        return export_targets, session_import_caps

    def _get_consumption_forecast(self, target_date: date) -> list[float]:
        """The configured strategy's consumption forecast for ``target_date``.

        One entry per real period of that day (92, 96 or 100), kWh each.
        """
        return expand_wall_clock_profile(self._get_consumption_profile(), target_date)

    def _get_consumption_profile(self) -> list[float]:
        """Get the consumption profile of a wall-clock day for the configured strategy.

        Dispatches to the appropriate data source based on
        home_settings.consumption_strategy. The profile is a shape, not a
        particular day: ``_get_consumption_forecast`` lays it over a real day.

        Returns:
            List of 96 float values (kWh per 15-minute wall-clock quarter-hour).
        """
        strategy = self.home_settings.consumption_strategy

        if strategy == "sensor":
            return self.controller.get_estimated_consumption()

        if strategy == "fixed":
            quarterly = self.home_settings.default_hourly / 4.0
            return [quarterly] * PERIODS_PER_DAY_NORMAL

        if strategy == "load_power_7d_avg":
            return self._get_load_power_7d_avg_forecast()

        if strategy == "ha_statistics":
            # Data-insufficiency or missing-sensor errors are handled the same
            # way: fall back to fixed until the situation resolves.
            try:
                result = self._get_ha_statistics_forecast()
                self._runtime_failure_tracker.dismiss_by_category(
                    "HA_STATISTICS_FALLBACK"
                )
                return result
            except (HAStatisticsUnavailableError, ManagedLoadsError) as e:
                quarterly = self.home_settings.default_hourly / 4.0
                logger.warning(
                    "HA statistics unavailable (%s), falling back to fixed "
                    "profile (%.1f kWh/h) until sufficient data accumulates",
                    e,
                    self.home_settings.default_hourly,
                )
                if not self._runtime_failure_tracker.has_active_failure(
                    "HA_STATISTICS_FALLBACK"
                ):
                    self._runtime_failure_tracker.record_failure(
                        category="HA_STATISTICS_FALLBACK",
                        operation=(
                            "Consumption forecast using HA Statistics — "
                            "falling back to fixed profile until HA "
                            "accumulates sufficient data"
                        ),
                        error=e,
                    )
                return [quarterly] * PERIODS_PER_DAY_NORMAL

        raise ValueError(f"Unknown consumption_strategy: '{strategy}'")

    def _get_load_power_7d_avg_forecast(self) -> list[float]:
        """Consumption forecast: 7-day average of the local_load_power sensor.

        Reads the past 7 days of the local_load_power sensor from Home
        Assistant's recorder and returns the 96-value weekly average profile
        (kWh per wall-clock quarter-hour). The recorder counts a day's periods
        in elapsed time, so each is mapped to the wall-clock quarter it starts
        in: the repeated hour of a fall-back day is averaged, and the hour a
        spring-forward day skips is averaged over the days that have it.
        """
        if self._controller is None:
            raise ValueError("load_power_7d_avg strategy requires a controller")
        target_sensor = self._controller.sensors.get("local_load_power", "")
        if not target_sensor:
            raise ValueError(
                "load_power_7d_avg strategy requires 'local_load_power' sensor configured"
            )

        # Strip 'sensor.' prefix if present — the recorder helper re-adds it
        if target_sensor.startswith("sensor."):
            target_sensor = target_sensor[len("sensor.") :]

        today = time_utils.today()
        day_profiles: list[list[float | None]] = []

        for days_back in range(1, 8):
            target_date = today - timedelta(days=days_back)
            result = get_power_sensor_data_batch(
                self._controller, [target_sensor], target_date
            )

            if result["status"] != "success":
                logger.warning(
                    "Failed to fetch power data for %s: %s",
                    target_date,
                    result.get("message", "unknown error"),
                )
                continue

            period_data = result["data"]
            sensor_key = f"sensor.{target_sensor}"
            # Readings per wall-clock quarter; None marks a quarter the day
            # does not have. A quarter it has but the recorder lacks counts as
            # 0.0, as before.
            quarters: list[list[float] | None] = [None] * 96
            for period in range(time_utils.get_period_count(target_date)):
                quarter = time_utils.wall_clock_quarter(target_date, period)
                found = quarters[quarter]
                if found is None:
                    found = quarters[quarter] = []
                if sensor_key in period_data.get(period, {}):
                    found.append(period_data[period][sensor_key])
            quarters_found = sum(1 for found in quarters if found)

            if quarters_found >= 48:  # At least half a day of data
                profile: list[float | None] = []
                for found in quarters:
                    if found is None:
                        profile.append(None)
                    else:
                        profile.append(sum(found) / len(found) if found else 0.0)
                day_profiles.append(profile)
                logger.debug("Got %d quarters for %s", quarters_found, target_date)

        if not day_profiles:
            raise ValueError(
                "load_power_7d_avg strategy: no valid recorder history found "
                f"for the past 7 days of sensor '{target_sensor}'"
            )

        # Average each quarter across the valid days that have it
        avg_profile: list[float] = []
        for quarter in range(96):
            values = [v for p in day_profiles if (v := p[quarter]) is not None]
            avg_profile.append(sum(values) / len(values) if values else 0.0)

        total_kwh = sum(avg_profile)
        logger.info(
            "Recorder 7-day average load profile: %.1f kWh/day from %d days of data",
            total_kwh,
            len(day_profiles),
        )

        return avg_profile

    def _fetch_recorder_change_stats(
        self, entity_id: str, start_dt: datetime, end_dt: datetime
    ) -> tuple[str, list[dict]]:
        """Fetch one entity's raw hourly 'change' statistics for [start_dt, end_dt).

        Shared by the main load-consumption sensor and each managed-load
        sensor in _fetch_ha_statistics_raw — both are HA Recorder long-term
        statistics reads with the same discovery fallback.

        Returns:
            (statistic_id, stats) — stats is the raw HA Recorder list of
            {"start": ..., "change": ...} entries, or [] if none exist.
        """
        if not entity_id.startswith("sensor."):
            entity_id = f"sensor.{entity_id}"

        # Try direct entity_id first, then discover the correct statistic_id
        # (external integrations may register statistics under a different ID)
        statistic_id = entity_id
        result = self._controller.get_statistics_during_period(
            statistic_ids=[statistic_id],
            start_time=start_dt.isoformat(),
            end_time=end_dt.isoformat(),
            period="hour",
            types=["change"],
        )
        stats = result.get(statistic_id, [])
        if not stats:
            discovered_id = self._controller.find_statistic_id(entity_id)
            if discovered_id and discovered_id != statistic_id:
                logger.info(
                    "Statistic ID for %s is %s (differs from entity_id)",
                    entity_id,
                    discovered_id,
                )
                statistic_id = discovered_id
                result = self._controller.get_statistics_during_period(
                    statistic_ids=[statistic_id],
                    start_time=start_dt.isoformat(),
                    end_time=end_dt.isoformat(),
                    period="hour",
                    types=["change"],
                )
                stats = result.get(statistic_id, [])

        return statistic_id, stats

    def _fetch_load_consumption_stats(
        self, start_dt: datetime, end_dt: datetime
    ) -> tuple[str, list[dict], dict[str, list[dict]]]:
        """Fetch hourly house-load 'change' statistics for [start_dt, end_dt).

        Reads the mapped ``lifetime_load_consumption`` sensor when it has
        history for at least ``HA_STATISTICS_MIN_HOURS`` hours of the day.
        Otherwise — unmapped, or mapped with too little history (newly mapped,
        or misconfigured; the latter is reported on the dashboard) —
        derives the history from the five lifetime counters every platform
        maps (``LOAD_BALANCE_COUNTERS``), whose recorder history already
        exists. That matches ``get_load_consumption_lifetime``, which derives
        when the sensor is absent or unreadable.

        The derived history is cached per window and counter entities: the
        window is [today-7, today), fixed for the whole day, and the
        side-by-side comparison fetches it on every prediction run even for
        users on another strategy. A window missing its last hour (fetched
        before HA compiled it) is not cached.

        Returns:
            (statistic_id, stats, source_stats) — statistic_id is the load
            sensor's, or ``DERIVED_LOAD_STATISTIC_ID`` for the derived
            history. source_stats maps each counter's recorder statistic_id
            to its raw entries when derived ({} when read from the sensor),
            so a debug export can let a replay derive the history again.

        Raises:
            HAStatisticsUnavailableError: no load sensor history and a counter
                is unmapped, or a counter has no statistics in the window.
        """
        controller = self.controller
        load_sensor_problem = ""
        if controller.is_sensor_configured("lifetime_load_consumption"):
            target_sensor, _ = controller._resolve_entity_id(
                "lifetime_load_consumption"
            )
            statistic_id, stats = self._fetch_recorder_change_stats(
                target_sensor, start_dt, end_dt
            )
            _, hours_with_data = ha_statistics_quarterly_profile(
                stats, time_utils.TIMEZONE
            )
            if hours_with_data >= HA_STATISTICS_MIN_HOURS:
                self._runtime_failure_tracker.dismiss_by_category(
                    "HA_STATISTICS_LOAD_SENSOR"
                )
                return statistic_id, stats, {}
            load_sensor_problem = (
                f"the mapped load sensor {target_sensor} (statistic_id: "
                f"{statistic_id}) has only {hours_with_data}/24 hours of "
                f"recorder history in the past 7 days"
            )
        else:
            self._runtime_failure_tracker.dismiss_by_category(
                "HA_STATISTICS_LOAD_SENSOR"
            )

        unmapped = [
            key
            for key in LOAD_BALANCE_COUNTERS
            if not controller.is_sensor_configured(key)
        ]
        if unmapped:
            needed = (
                f"{load_sensor_problem}, and all five lifetime counters are "
                f"needed to derive it"
                if load_sensor_problem
                else (
                    "ha_statistics needs either the 'lifetime_load_consumption' "
                    "sensor or all five lifetime counters to derive it from"
                )
            )
            raise HAStatisticsUnavailableError(
                f"{needed}; unmapped: {', '.join(unmapped)}"
            )

        entity_ids = {
            key: controller._resolve_entity_id(key)[0] for key in LOAD_BALANCE_COUNTERS
        }
        cache_key = (start_dt, end_dt, tuple(entity_ids.values()))
        if (
            self._derived_load_history is not None
            and self._derived_load_history[0] == cache_key
        ):
            _, cached_stats, cached_source = self._derived_load_history
            if load_sensor_problem:
                self._report_unusable_load_sensor(load_sensor_problem)
            return DERIVED_LOAD_STATISTIC_ID, cached_stats, cached_source

        counter_stats: dict[str, list[dict]] = {}
        source_stats: dict[str, list[dict]] = {}
        for key, entity_id in entity_ids.items():
            statistic_id, stats = self._fetch_recorder_change_stats(
                entity_id, start_dt, end_dt
            )
            if not stats:
                cause = f"{load_sensor_problem}; " if load_sensor_problem else ""
                raise HAStatisticsUnavailableError(
                    f"{cause}Cannot derive load history: no statistics data "
                    f"returned for {key} ({statistic_id}) in the past 7 days"
                )
            counter_stats[key] = stats
            source_stats[statistic_id] = stats

        stats, incomplete_hours, clamped_hours = derive_load_consumption_stats(
            counter_stats
        )
        if incomplete_hours or clamped_hours:
            logger.warning(
                "Derived load history: %d hour(s) skipped (missing from a "
                "counter), %d negative hour(s) carried into a neighbouring hour, "
                "%d hour(s) used",
                incomplete_hours,
                clamped_hours,
                len(stats),
            )
        if not stats:
            raise HAStatisticsUnavailableError(
                "Cannot derive load history: the lifetime counters share no "
                "hour of statistics in the past 7 days"
            )
        # Cache only a complete window: a fetch just after midnight, before
        # HA compiled the last hour, would otherwise keep that gap all day.
        last_hour = end_dt - timedelta(hours=1)
        if statistic_start(stats[-1]["start"]) >= last_hour:
            self._derived_load_history = (cache_key, stats, source_stats)
        # Only now: the report says the history was derived from the counters.
        if load_sensor_problem:
            self._report_unusable_load_sensor(load_sensor_problem)
        return DERIVED_LOAD_STATISTIC_ID, stats, source_stats

    def _report_unusable_load_sensor(self, problem: str) -> None:
        """Report a mapped load sensor ha_statistics can't use.

        Only when ha_statistics is the active strategy is this a failure: it
        is logged at ERROR and shown on the dashboard, as continuing on the
        derived history requires (rules.md). The side-by-side comparison also
        reaches here for users on another strategy, for whom the sensor's
        recorder history does not matter — there it is logged and any earlier
        report is cleared.
        """
        if self.home_settings.consumption_strategy != "ha_statistics":
            logger.info(
                "ha_statistics comparison: %s — deriving the load history from "
                "the lifetime counters",
                problem,
            )
            self._runtime_failure_tracker.dismiss_by_category(
                "HA_STATISTICS_LOAD_SENSOR"
            )
            return
        # Logged once, when first recorded: every forecast call re-checks.
        if self._runtime_failure_tracker.has_active_failure(
            "HA_STATISTICS_LOAD_SENSOR"
        ):
            return
        logger.error(
            "ha_statistics: %s — deriving the load history from the lifetime "
            "counters",
            problem,
        )
        self._runtime_failure_tracker.record_failure(
            category="HA_STATISTICS_LOAD_SENSOR",
            operation=(
                "Consumption forecast using HA Statistics — mapped load sensor "
                "unusable, load history derived from the lifetime counters"
            ),
            error=HAStatisticsUnavailableError(problem),
        )

    def _fetch_ha_statistics_raw(
        self,
    ) -> tuple[str, list[dict], dict[str, list[dict]]]:
        """Resolve the load-consumption statistic_id and fetch its raw 7-day stats.

        Shared by _get_ha_statistics_forecast (which reduces this to a
        time-of-day profile) and get_ha_statistics_for_debug_export (which
        exports it verbatim for exact-fidelity mock replay).

        If managed_load_sensors is configured, each one's own 7-day stats are
        fetched the same way and subtracted before returning — the residual
        is what both callers see, so the debug export stays consistent with
        what the forecast actually uses (issue #706).

        Returns:
            (statistic_id, stats, source_stats) — stats is the raw HA
            Recorder list of {"start": ..., "change": ...} entries, residual
            of any configured managed loads. When the load history is derived
            from the lifetime counters, statistic_id names that derivation and
            source_stats holds the counters' raw entries (else {}).

        Raises:
            HAStatisticsUnavailableError: no load history can be read — see
                _fetch_load_consumption_stats.
            ManagedLoadsError: a configured managed-load sensor has no
                statistics data available for it in the past 7 days.
        """
        from datetime import time

        today_date = time_utils.today()
        start_date = today_date - timedelta(days=7)
        tz = time_utils.TIMEZONE

        start_dt = datetime.combine(start_date, time(0, 0), tzinfo=tz)
        end_dt = datetime.combine(today_date, time(0, 0), tzinfo=tz)

        statistic_id, stats, source_stats = self._fetch_load_consumption_stats(
            start_dt, end_dt
        )

        managed_load_sensors = self.home_settings.managed_load_sensors
        if managed_load_sensors:
            managed_stats = []
            for sensor_entity_id in managed_load_sensors:
                _, m_stats = self._fetch_recorder_change_stats(
                    sensor_entity_id, start_dt, end_dt
                )
                if not m_stats:
                    raise ManagedLoadsError(
                        f"No statistics data returned for managed-load sensor "
                        f"'{sensor_entity_id}' in the past 7 days"
                    )
                managed_stats.append(m_stats)

            stats, clamped_hours = subtract_managed_loads(stats, managed_stats)
            if clamped_hours:
                logger.warning(
                    "Managed-load subtraction clamped %d/%d hours to 0 for %s "
                    "(a managed load's own historical draw exceeded the total "
                    "load sensor's for those hours)",
                    clamped_hours,
                    len(stats),
                    statistic_id,
                )

        return statistic_id, stats, source_stats

    def get_ha_statistics_for_debug_export(self) -> dict | None:
        """Best-effort raw HA Recorder statistics, for the debug export.

        Captures the exact {start, change} entries HA returned so a mock
        replay can serve them back verbatim instead of approximating from
        a single day of historical periods. Returns None if the
        ha_statistics data source isn't available (e.g. not configured, or
        the recorder has insufficient history) — this must never break the
        debug export.
        """
        if self._controller is None:
            return None
        try:
            statistic_id, stats, source_stats = self._fetch_ha_statistics_raw()
        except (HAStatisticsUnavailableError, ManagedLoadsError):
            return None
        export: dict = {"statistic_id": statistic_id, "stats": stats}
        if source_stats:
            # A replay derives the history again from these counters (#941).
            export["source_stats"] = source_stats
        return export

    def get_consumption_overlay_for_debug_export(self) -> dict:
        """Declared overlay blocks beside the managed loads' measured energy (#863).

        Lets a debug bundle show whether a managed load (e.g. an EV charger)
        actually followed the blocks the user declared, which the bundle could
        not otherwise tell apart from BESS ignoring them. Only the blocks the
        overlay entity reports *now* are available — past declarations are not
        stored — so the hourly table pairs those with the last 48 h of
        measured managed-load energy.

        Returns:
            ``{"configured": False}`` when no overlay entity is set, else
            ``blocks``, ``managed_load_sensors`` and ``hourly`` (see
            ``declared_vs_measured_hourly``). Failures to read blocks or
            statistics propagate; the exporter records them explicitly.
        """
        if self._controller is None or not self._controller.sensors.get(
            "consumption_overlay"
        ):
            return {"configured": False}

        blocks = self._controller.get_consumption_overlay_blocks()
        sensors = list(self.home_settings.managed_load_sensors)
        end_dt = time_utils.now()
        start_dt = end_dt - timedelta(hours=48)
        managed_stats: dict[str, list[dict]] = {}
        for sensor in sensors:
            _, stats = self._fetch_recorder_change_stats(sensor, start_dt, end_dt)
            managed_stats[sensor] = stats

        return {
            "configured": True,
            "blocks": [
                {
                    "start": b.start.isoformat(),
                    "end": b.end.isoformat(),
                    "energy_kwh": b.energy_kwh,
                    "mode": b.mode,
                    "grid_only": b.grid_only,
                }
                for b in blocks
            ],
            "managed_load_sensors": sensors,
            "hourly": declared_vs_measured_hourly(
                blocks, managed_stats, time_utils.TIMEZONE
            ),
        }

    def _get_ha_statistics_forecast(self) -> list[float]:
        """Get consumption forecast from HA Recorder long-term statistics.

        Queries the last 7 days of hourly energy statistics for the load
        consumption sensor and builds a time-of-day-shaped profile. Unlike
        the flat "sensor" strategy, this captures intra-day variation
        (morning/evening peaks, overnight baseline).
        """

        target_sensor, stats, _ = self._fetch_ha_statistics_raw()

        quarterly_profile, hours_with_data = ha_statistics_quarterly_profile(
            stats, time_utils.TIMEZONE
        )

        if hours_with_data < HA_STATISTICS_MIN_HOURS:
            raise HAStatisticsUnavailableError(
                f"Insufficient statistics data: only {hours_with_data}/24 hours "
                f"have data for {target_sensor}"
            )

        total_kwh = sum(quarterly_profile)
        logger.info(
            "HA statistics profile: %.1f kWh/day from %d hours of data "
            "across 7 days (%s)",
            total_kwh,
            hours_with_data,
            target_sensor,
        )

        return quarterly_profile

    def _handle_special_cases(
        self, period: int, prepare_next_day: bool, is_first_run: bool
    ) -> None:
        """Handle special cases like midnight transition."""
        if period == 0 and not prepare_next_day:
            # Actual midnight rollover (the 00:00 quarterly job) - clear
            # yesterday's actuals now that a new day has genuinely started.
            # This must NOT happen during the 23:55 prepare_next_day run
            # (see below): that fires 5 minutes before midnight, while today's
            # dashboard is still showing today, and clearing there wiped
            # today's real sensor data early (issue #380 follow-up).
            self.historical_store.clear()
            # Yesterday's Power Down outcomes are already in yesterday's file;
            # the new day's view starts with none.
            self._power_down_session_outcomes = []
            try:
                if self._controller is not None:
                    current_soc = self._controller.get_battery_soc()
                    self._initial_soc_pct = current_soc
                    logger.info(
                        f"Setting initial SOC for day: {self._initial_soc_pct}%"
                    )
                else:
                    logger.warning(
                        "Cannot get initial SOC: controller is not available"
                    )
            except Exception as e:
                logger.warning(f"Failed to get initial SOC: {e}")

        if prepare_next_day:
            # Today's file is already current — _persist_today_view() (called
            # from _update_energy_data on every tick, including this one) has
            # been keeping it up to date all day. Nothing to save here.
            logger.info("Preparing for next day - refreshing predictions")
            self.prediction_snapshot_store.clear()
            self._fetch_predictions()

    def finalize_previous_days(self) -> None:
        """Complete the closing quarter of recent days from the HA recorder.

        The 23:45 quarter only ends at midnight, after its day's last
        schedule update, so it is archived as a prediction. This replaces it
        with recorder actuals once the recorder has them, retrying a day for
        at most CLOSING_QUARTER_RETRY_DAYS. Runs as its own scheduler job so
        a failure here can never cost a quarter of battery control.
        """
        if os.environ.get("BESS_HISTORICAL_SEED_FILE", ""):
            return
        today = time_utils.today()
        if self._closing_quarter_expiry_checked_on != today:
            # Stamped first, so a sweep that fails is reported once a day
            # rather than re-run, and never stops the days below.
            self._closing_quarter_expiry_checked_on = today
            try:
                self._give_up_on_expired_closing_quarters(today)
            except Exception as e:
                self._report_closing_quarter_error(None, e)
        for days_ago in range(self.CLOSING_QUARTER_RETRY_DAYS, 0, -1):
            day = today - timedelta(days=days_ago)
            try:
                self._finalize_closing_quarter(day)
            except (HistoricalDataUnavailableError, OSError) as e:
                # The recorder or the disk may recover: retried next run, and
                # a day that never succeeds is reported once its retries run
                # out.
                logger.warning("Closing quarter for %s remains pending: %s", day, e)
            except Exception as e:
                # A malformed saved day or a bug: no retry fixes it, so it is
                # reported now and the day is no longer retried, which keeps
                # the expiry sweep from reporting it a second time. Days are
                # independent, so the newer days still run.
                self._report_closing_quarter_error(day, e)
                self.daily_view_store.update_day(day, _stop_retrying)

    def _report_closing_quarter_error(self, day: date | None, error: Exception) -> None:
        """Surface a closing-quarter failure on the dashboard and at ERROR.

        Every such failure shares one coalesced dashboard entry whose count
        grows, so a chronic cause (a recorder gap, a recurring bug) is one
        entry rather than one per day; the log names each day.
        """
        subject = f"the closing quarter of {day}" if day else "past days"
        logger.error("Finalizing %s failed", subject, exc_info=error)
        self._record_closing_quarter_failure(error, day.isoformat() if day else "sweep")

    def _record_closing_quarter_failure(self, error: Exception, day: str) -> None:
        self._runtime_failure_tracker.record_failure_once(
            category="CLOSING_QUARTER_FINALIZATION",
            operation="Finalizing the last quarter of past days from the HA recorder",
            error=error,
            context={"day": day},
        )

    def _give_up_on_expired_closing_quarters(self, today: date) -> None:
        """Stop retrying every day whose retries ran out, and report each.

        Checks every saved day older than the retry window, not just the one
        that left it today, so a day whose last retry day passed while the
        add-on was stopped is still reported. Runs once a day: it reads every
        saved day.

        Not silent degradation: such a day's totals keep the prediction for
        its closing quarter, so the user is told on the dashboard and at
        ERROR. Reporting once, at expiry, keeps a persistent failure from
        re-raising a dismissed banner every run.
        """

        oldest_retried = today - timedelta(days=self.CLOSING_QUARTER_RETRY_DAYS)
        for day_str in self.daily_view_store.list_available_dates():
            day = date.fromisoformat(day_str)
            if day >= oldest_retried:
                continue
            try:
                view = self.daily_view_store.load_day(day)
                if view is None or not view.finalization_pending:
                    continue
                if not self.daily_view_store.update_day(day, _stop_retrying):
                    continue
            except Exception as e:
                self._report_closing_quarter_error(day, e)
                continue
            error = HistoricalDataUnavailableError(
                self._expired_closing_quarter_message(view)
            )
            logger.error("%s", error)
            self._record_closing_quarter_failure(error, day.isoformat())

    def _expired_closing_quarter_message(self, view: DailyView) -> str:
        """Say what an expired day is missing: its closing quarter, or more.

        A day BESS recorded to the end lacks only its closing quarter. A longer
        unrecorded tail means recording stopped partway through the day.
        """
        recorded_until = 1 + max(
            (p.period for p in view.periods if p.data_source == "actual"), default=-1
        )
        if recorded_until >= len(view.periods) - 1:
            return (
                f"The last quarter of {view.date} could not be finalized within "
                f"{self.CLOSING_QUARTER_RETRY_DAYS} days; that day's totals use "
                "its prediction for it"
            )
        stopped_at = time_utils.period_start(view.date, recorded_until)
        return (
            f"BESS recorded nothing after {stopped_at:%H:%M} on {view.date}, most "
            f"likely because it was not running; {view.predicted_count} of that "
            f"day's {len(view.periods)} quarters are predictions, so its totals "
            "are not reliable"
        )

    def _finalize_closing_quarter(self, day: date) -> None:
        """Replace one completed day's predicted closing quarter with recorder actuals.

        Raises:
            HistoricalDataUnavailableError: the recorder cannot supply it yet.
            ValueError: the stored day does not have exactly one closing row.
            OSError: the day's saved file could not be updated.
        """
        view = self.daily_view_store.load_day(day)
        if view is None or not view.finalization_pending:
            return
        closing_period = get_period_count(day) - 1
        closing = [p for p in view.periods if p.period == closing_period]
        if len(closing) != 1:
            raise ValueError(
                f"the stored day has {len(closing)} rows for its closing quarter"
            )
        original = closing[0]
        energy = self.sensor_collector.collect_energy_data(
            closing_period, target_date=day
        )
        # Energy comes from the recorder; the price stays the one the
        # day was recorded with.
        economic = EconomicData.from_energy_data(
            energy,
            original.economic.buy_price,
            original.economic.sell_price,
            energy.battery_charged * self.battery_settings.cycle_cost_per_kwh,
        )
        finalized = self.daily_view_store.finalize_period(
            day,
            replace(
                original,
                energy=energy,
                economic=economic,
                timestamp=time_utils.period_start(day, closing_period),
                data_source="actual",
                decision=DecisionData(
                    strategic_intent=original.decision.strategic_intent,
                    observed_intent=infer_intent_from_flows(
                        energy.battery_net_change, energy
                    ),
                ),
            ),
        )
        if not finalized:
            raise OSError("the day's saved file could not be updated")
        logger.info("Closing quarter for %s finalized from the recorder", day)

    def _get_price_data(
        self, prepare_next_day: bool
    ) -> tuple[list[float] | None, list[dict[str, Any]] | None]:
        """Get price data in 15-minute (quarterly) resolution.

        All price sources return 96 quarterly periods per day. Sources with
        coarser raw data (e.g. Octopus 30-min) expand internally.

        When prepare_next_day=False, attempts to extend today's prices with
        tomorrow's data for improved end-of-day optimization. The extended
        horizon is capped at today's + tomorrow's period count (2 days).
        """
        # Cache-only reads: the quarterly cycle must never fetch prices on the
        # scheduler thread (#709). The cache is kept warm by the dedicated
        # refresh job (app.py) and the startup warm-up in start().
        try:
            if prepare_next_day:
                price_entries = self._price_manager.get_cached_tomorrow_prices()
                logger.info("Using cached tomorrow price data")
            else:
                price_entries = self._price_manager.get_cached_today_prices()

                # Extend with tomorrow's prices when available. Not when today
                # is missing or ends early (sell prices missing for its last
                # periods): the horizon is indexed by period, so tomorrow 00:00
                # would land on a today slot, or on today's midnight.
                tomorrow_entries = self._price_manager.get_cached_tomorrow_prices()
                today_period_count = get_period_count(time_utils.today())
                if len(price_entries) < today_period_count:
                    if price_entries:
                        logger.warning(
                            "Today's prices end early (%d of %d periods), "
                            "not extending the horizon with tomorrow",
                            len(price_entries),
                            today_period_count,
                        )
                elif tomorrow_entries:
                    price_entries = price_entries + tomorrow_entries
                    logger.info(
                        "Extended price horizon with %d tomorrow entries (total: %d)",
                        len(tomorrow_entries),
                        len(price_entries),
                    )

            if not price_entries:
                logger.warning("No prices available")
                return None, None

            # Cap at two calendar days. A day is 92, 96 or 100 periods, so the
            # cap follows the real day lengths instead of a literal 192 (#832).
            max_periods = get_period_count(time_utils.today()) + get_period_count(
                time_utils.today() + timedelta(days=1)
            )
            if len(price_entries) > max_periods:
                price_entries = price_entries[:max_periods]
                logger.info("Capped price entries at %d periods (2 days)", max_periods)

            prices = [entry["price"] for entry in price_entries]

            # Validate quarterly period count (handles DST: 92, 96, or 100)
            today_period_count = get_period_count(time_utils.today())
            if not prepare_next_day and len(prices) > today_period_count:
                logger.info(
                    "Extended horizon: %d periods (%d today + %d tomorrow)",
                    len(prices),
                    today_period_count,
                    len(prices) - today_period_count,
                )
            elif len(prices) == 92:
                logger.info(
                    "Detected DST spring forward transition (92 quarterly periods)"
                )
            elif len(prices) == 100:
                logger.info("Detected DST fall back transition (100 quarterly periods)")
            elif len(prices) != 96:
                logger.warning(f"Expected 96 quarterly prices but got {len(prices)}")

            return prices, price_entries

        except Exception as e:
            logger.error(f"Failed to fetch price data: {e}")
            return None, None

    def _update_energy_data(
        self, period: int, is_first_run: bool, prepare_next_day: bool
    ) -> None:
        """Track energy data collection with strategic intent."""
        logger.info(
            f"Period: {period} ({format_period(period)}), is_first_run: {is_first_run}, prepare_next_day: {prepare_next_day}"
        )

        if not is_first_run and period > 0 and not prepare_next_day:
            prev_period = period - 1
            logger.info(
                f"Collecting data for previous period: {prev_period} ({format_period(prev_period)})"
            )

            # Use sensor collector to get complete energy data with detailed flows.
            # Uses live sensors for current data; reconstructs from the HA
            # recorder during startup/restart backfill. Recorder reconstruction is an
            # optional enhancement (it only backfills the actuals/savings view) —
            # if it is unavailable we surface it and skip this period's actuals,
            # because the optimization itself runs on live SOC + the configured
            # forecast (see _gather_optimization_data, which falls back to
            # predictions for any period without recorded actuals).
            try:
                energy_data = self.sensor_collector.collect_energy_data(prev_period)

                logger.info(
                    f"Collected energy data for period {prev_period} ({format_period(prev_period)}) - "
                    f"Solar: {energy_data.solar_production:.3f} kWh, "
                    f"Load: {energy_data.home_consumption:.3f} kWh, "
                    f"SOC: {energy_data.battery_soe_start:.1f}% → {energy_data.battery_soe_end:.1f}%"
                )

                # Get prices for this period
                buy_prices, sell_prices = self.price_manager.get_available_prices()
                if 0 <= prev_period < len(buy_prices):
                    buy_price = buy_prices[prev_period]
                    sell_price = sell_prices[prev_period]

                    # Calculate battery cycle cost based on actual charging
                    battery_cycle_cost_sek = (
                        energy_data.battery_charged
                        * self.battery_settings.cycle_cost_per_kwh
                    )

                    # Calculate economic data from actual energy flows
                    economic_data = EconomicData.from_energy_data(
                        energy_data=energy_data,
                        buy_price=buy_price,
                        sell_price=sell_price,
                        battery_cycle_cost=battery_cycle_cost_sek,
                    )
                else:
                    # Period beyond available prices
                    economic_data = EconomicData(
                        buy_price=0.0, sell_price=0.0, hourly_savings=0.0
                    )

                # Store using period-based API with both planned and observed intents
                # Get DP-planned intent (authoritative) if available
                planned_intent = self._commanded_intent_for_period(prev_period)
                # Infer observed intent from actual flows
                battery_power = energy_data.battery_net_change
                observed = infer_intent_from_flows(battery_power, energy_data)

                period_data = PeriodData(
                    period=prev_period,
                    energy=energy_data,
                    timestamp=time_utils.now(),
                    data_source="actual",
                    economic=economic_data,
                    decision=DecisionData(
                        strategic_intent=planned_intent or "IDLE",
                        observed_intent=observed,
                    ),
                )
                self.historical_store.record_period(prev_period, period_data)
                logger.info(
                    f"Recorded energy data for period {prev_period} ({format_period(prev_period)})"
                )

                # Verify storage
                stored_data = self.historical_store.get_period(prev_period)
                if stored_data:
                    logger.info(
                        f"Verified: Period {prev_period} stored with intent {stored_data.decision.strategic_intent}"
                    )
                else:
                    raise RuntimeError(
                        f"Failed to store energy data for period {prev_period}"
                    )
            except HistoricalDataUnavailableError as e:
                # Optional dependency: keep optimizing on live SOC + forecast.
                # The gap is already surfaced to the user by the dedicated
                # "Incomplete Historical Data" dashboard banner, so we do not
                # also raise a runtime-error alert here — that panel is reserved
                # for unexpected, actionable failures.
                logger.warning(
                    "Historical data unavailable for period %d (%s): %s — "
                    "skipping actuals, optimization continues",
                    prev_period,
                    format_period(prev_period),
                    e,
                )

        else:
            logger.info(
                f"Skipping data collection: is_first_run={is_first_run}, period={period}, prepare_next_day={prepare_next_day}"
            )

        # Log energy balance
        if not prepare_next_day:
            self._log_energy_balance()

        # Final check: what periods do we have stored?
        today_periods = self.historical_store.get_today_periods()
        completed_periods = [i for i, p in enumerate(today_periods) if p is not None]
        if completed_periods:
            first_period = completed_periods[0]
            last_period = completed_periods[-1]
            # Last period END time is 15 minutes after its start
            last_period_end = last_period + 1
            logger.info(
                f"Historical store: {len(completed_periods)} periods "
                f"({format_period(first_period)} to {format_period(last_period_end)})"
            )
        else:
            logger.info("Historical store: no periods stored yet")

        if not prepare_next_day:
            self._record_power_down_session_outcomes()

        self._persist_today_view()

    def _record_power_down_session_outcomes(self) -> None:
        """Log and persist the outcome of any Power Down session that has just ended.

        Called from _update_energy_data on every normal quarterly tick,
        right after this period's actuals land in historical_store and
        before _persist_today_view() writes today's DailyView to disk — so a
        session ending at, say, 19:00 is on disk within the same tick, not
        only at day rollover.

        Same enable gates as _power_down_export_targets /
        _fetch_power_down_windows: Octopus provider, power_down_enabled, and
        a calendar entity configured. A disabled feature reads no HA entity
        and records nothing.

        Best-effort: this is telemetry for the design's evidence-gathering
        goal, not core optimizer behaviour, so a failure here must never
        abort the tick's optimization or hardware write (mirrors
        _capture_prediction_snapshot / _persist_today_view).
        """
        try:
            config = self._energy_provider_config
            if config.get("provider") != "octopus":
                return
            octopus_config = config["octopus"]
            if not octopus_config["power_down_enabled"]:
                return
            if not octopus_config["power_down_calendar_entity"]:
                return

            windows = self._price_manager.get_power_down_windows()
            if windows:
                self._log_ended_power_down_sessions(windows)
            self._backfill_power_down_octopoints(octopus_config)
        except Exception as e:
            logger.warning("Failed to record Power Down session outcomes: %s", e)

    def _log_ended_power_down_sessions(self, windows: list[CalendarWindow]) -> None:
        """Build, log and store one outcome record per session that has now ended.

        Idempotent: a session already recorded (its ``session_start`` is
        already in ``self._power_down_session_outcomes``, whether seeded
        from disk at startup or appended on an earlier tick today) is never
        rebuilt. A session is "ended" once every one of its periods is
        before the current period — sessions from ``PriceManager
        .get_power_down_windows()`` outside today/tomorrow are skipped, and
        a session still underway or in the future is left for a later tick.
        """
        current_period = time_utils.get_current_period_index()
        recorded_starts = {r.session_start for r in self._power_down_session_outcomes}

        for window in windows:
            if window.start in recorded_starts:
                continue
            try:
                start_period = time_utils.timestamp_to_period_index(window.start)
                end_period = time_utils.timestamp_to_period_index(window.end)
            except ValueError:
                continue  # Outside today/tomorrow -- not ours to record here.
            if end_period > current_period:
                continue  # Session hasn't ended yet.

            outcome = self._build_power_down_session_outcome(
                window, start_period, end_period
            )
            self._power_down_session_outcomes.append(outcome)
            logger.info(
                "Power Down session %s-%s ended: target %.3f kWh export, "
                "planned import/export %.3f/%.3f kWh, realized %.3f/%.3f kWh, "
                "target met: %s, export curtailment active: %s",
                outcome.session_start.isoformat(),
                outcome.session_end.isoformat(),
                outcome.target_export_kwh,
                outcome.planned_import_kwh,
                outcome.planned_export_kwh,
                outcome.realized_import_kwh,
                outcome.realized_export_kwh,
                outcome.target_met,
                outcome.export_curtailment_active,
            )

    def _build_power_down_session_outcome(
        self, window: CalendarWindow, start_period: int, end_period: int
    ) -> PowerDownSessionOutcome:
        """Build one ended session's outcome record.

        Planned flows come from the plan in effect when the session started
        (see _planned_power_down_session_flows), not the latest re-plan.
        Realized flows are summed from historical_store, treating a period
        the store hasn't recorded as 0.0 -- "nothing observed", not an error
        (same rule _power_down_export_targets's rollover uses).
        """
        octopus_config = self._energy_provider_config["octopus"]
        export_kw = float(octopus_config["power_down_export_kw"])
        export_minutes = int(octopus_config["power_down_export_minutes"])
        target_export_kwh = export_kw * export_minutes / 60.0

        planned_import_kwh, planned_export_kwh = self._planned_power_down_session_flows(
            window.start, start_period, end_period
        )

        realized_import_kwh = 0.0
        realized_export_kwh = 0.0
        for p in range(start_period, end_period):
            record = self.historical_store.get_period(p)
            if record is not None:
                realized_import_kwh += record.energy.grid_imported
                realized_export_kwh += record.energy.grid_exported

        return PowerDownSessionOutcome(
            session_start=window.start,
            session_end=window.end,
            target_export_kwh=target_export_kwh,
            planned_import_kwh=planned_import_kwh,
            planned_export_kwh=planned_export_kwh,
            realized_import_kwh=realized_import_kwh,
            realized_export_kwh=realized_export_kwh,
            target_met=realized_export_kwh >= target_export_kwh - 1e-6,
            export_curtailment_active=self.export_curtailment_active,
            rewarded_octopoints=None,
        )

    def _planned_power_down_session_flows(
        self, session_start: datetime, start_period: int, end_period: int
    ) -> tuple[float, float]:
        """Planned (import_kwh, export_kwh) for a session, from the plan in effect when it started.

        "In effect when it started" is the most recent schedule
        (ScheduleStore.get_all_schedules_today(), one stored every quarterly
        tick regardless of whether it changed anything) created at or before
        the session's start -- not the latest re-plan made once the session
        was already underway or over, which would substitute hindsight for
        what was actually planned. Falls back to the day's earliest schedule
        if none exists before the session start (the add-on started
        mid-session); returns (0.0, 0.0) if no schedule exists for today at
        all -- not reachable in practice, since update_battery_schedule
        requires one to get this far.

        Resolves each session period by its exact timestamp within that one
        schedule's period_data, the same technique
        ScheduleStore.get_period_data_at uses across all schedules.
        """
        schedules = self.schedule_store.get_all_schedules_today()
        if not schedules:
            return 0.0, 0.0

        plan_schedule = schedules[0]
        for schedule in schedules:  # ascending by timestamp
            if schedule.timestamp > session_start:
                break
            plan_schedule = schedule

        # Keyed by instant: wall-clock equality merges the repeated DST hour.
        period_data_by_timestamp = {
            pd.timestamp.astimezone(UTC): pd
            for pd in plan_schedule.optimization_result.period_data
            if pd.timestamp is not None
        }
        planned_import = 0.0
        planned_export = 0.0
        for p in range(start_period, end_period):
            period_data = period_data_by_timestamp.get(
                time_utils.period_index_to_timestamp(p).astimezone(UTC)
            )
            if period_data is not None:
                planned_import += period_data.energy.grid_imported
                planned_export += period_data.energy.grid_exported
        return planned_import, planned_export

    def _backfill_power_down_octopoints(self, octopus_config: dict) -> None:
        """Fill in rewarded_octopoints for already-recorded sessions, once Octopus reports it.

        Octopus settles a session's Octopoints days later (see the design's
        evidence table), so this re-checks sessions recorded on an earlier
        tick or an earlier day: today's in-memory records, plus the last
        _POWER_DOWN_OCTOPOINTS_LOOKBACK_DAYS of persisted DailyViewStore
        files. A record already carrying a value is left untouched -- a
        session can only be scored once.

        Rate-limited to _POWER_DOWN_OCTOPOINTS_CHECK_INTERVAL: this reads
        one HA entity per call, and points settle over days, not minutes.

        No-ops (and reads no entity) if power_down_events_entity isn't
        configured -- it's an optional second sensor key alongside the
        calendar entity, matching how a bare calendar-only setup skips it in
        _log_ended_power_down_sessions.
        """
        events_entity = octopus_config["power_down_events_entity"]
        if not events_entity:
            return

        now = time_utils.now()
        if (
            self._power_down_octopoints_last_checked is not None
            and now - self._power_down_octopoints_last_checked
            < _POWER_DOWN_OCTOPOINTS_CHECK_INTERVAL
        ):
            return
        self._power_down_octopoints_last_checked = now

        if self._controller is None:
            return
        state = self._controller.get_entity_state_raw(events_entity)
        if state is None:
            return
        joined_events = (state.get("attributes") or {}).get("joined_events")

        for i, record in enumerate(self._power_down_session_outcomes):
            if record.rewarded_octopoints is not None:
                continue
            points = match_rewarded_octopoints(joined_events, record.session_start)
            if points is None:
                continue
            self._power_down_session_outcomes[i] = replace(
                record, rewarded_octopoints=points
            )
            logger.info(
                "Power Down session %s awarded %d Octopoints",
                record.session_start.isoformat(),
                points,
            )

        today = time_utils.today()
        recent_dates = self.daily_view_store.list_available_dates()[
            -_POWER_DOWN_OCTOPOINTS_LOOKBACK_DAYS:
        ]

        def award_octopoints(view: DailyView) -> DailyView | None:
            new_sessions = list(view.power_down_sessions)
            changed = False
            for i, record in enumerate(new_sessions):
                if record.rewarded_octopoints is not None:
                    continue
                points = match_rewarded_octopoints(joined_events, record.session_start)
                if points is None:
                    continue
                new_sessions[i] = replace(record, rewarded_octopoints=points)
                changed = True
                logger.info(
                    "Power Down session %s awarded %d Octopoints (backfilled on %s)",
                    record.session_start.isoformat(),
                    points,
                    view.date,
                )
            return replace(view, power_down_sessions=new_sessions) if changed else None

        for day_str in recent_dates:
            day = date.fromisoformat(day_str)
            if day == today:
                continue  # Handled above, from the in-memory list.
            self.daily_view_store.update_day(day, award_octopoints)

    def _commanded_intent_for_period(self, period: int) -> str | None:
        """The strategic intent the inverter was commanded for a period.

        A period that started under a force mode ran the forced intent, so
        that is what history records -- and what the GRID_CHARGING cost-basis
        split keys on, as "what actually commanded the inverter's topology".
        Every other period ran the plan's intent.
        """
        forced = self.schedule_store.get_forced_intent(
            time_utils.period_index_to_timestamp(period)
        )
        if forced is not None:
            return forced
        return self._get_planned_intent_for_period(period)

    def _get_planned_intent_for_period(self, period: int) -> str | None:
        """Get the DP-planned strategic intent for a period.

        First checks in-memory schedule store, then falls back to persisted intents
        (for restart recovery when schedule store is empty but disk has data).

        Args:
            period: Period index (0-95)

        Returns:
            Strategic intent string if available, None otherwise
        """
        # First try the in-memory schedule store, resolved by exact
        # timestamp (not positional index - optimization_period) so the
        # standalone next-day schedule (period_data[0] anchored to tomorrow
        # 00:00 despite optimization_period=0) is never misread as today's
        # period at the same positional index.
        target_timestamp = time_utils.period_index_to_timestamp(period)
        period_data = self.schedule_store.get_period_data_at(target_timestamp)
        if period_data is not None:
            return period_data.decision.strategic_intent

        # Fall back to persisted intents (loaded from disk on startup)
        return self.schedule_store.get_persisted_intent(period)

    def _get_current_battery_soc(self) -> float | None:
        """Get current battery SOC with validation."""
        try:
            if self._controller:
                soc = self._controller.get_battery_soc()
                if soc is not None and 0 <= soc <= 100:
                    return soc
                else:
                    logger.warning(f"Invalid SOC from controller: {soc}")

            # TODO: Remove this fallback - it appears to never be used in practice
            # If we reach here, the controller failed to provide valid SOC
            logger.warning(
                "Controller failed to provide valid SOC. This fallback code path "
                "should be investigated and potentially removed if never used."
            )
            return None  # Return None to indicate failure rather than using unreliable fallback

        except Exception as e:
            logger.error(f"Failed to get battery SOC: {e}")
            return None

    def _fetch_tomorrow_solar_forecast(self) -> list[float]:
        """Fetch tomorrow's solar forecast, falling back to zeros if unavailable.

        One entry per real period of tomorrow (92, 96 or 100).
        """
        tomorrow_date = time_utils.today() + timedelta(days=1)
        try:
            return expand_wall_clock_profile(
                self.controller.get_solar_forecast_tomorrow(), tomorrow_date
            )
        except SystemConfigurationError:
            forecast = [0.0] * get_period_count(tomorrow_date)
            logger.warning(
                "Tomorrow's solar forecast unavailable (no solar sensor configured), using zeros"
            )
            return forecast

    def _gather_optimization_data(
        self, period: int, current_soc: float, prepare_next_day: bool, period_count: int
    ) -> tuple[int, dict[str, Any]] | None:
        """Always return full period data combining actuals + predictions with correct SOC progression.

        Args:
            period: Current period index
            current_soc: Current state of charge (%)
            prepare_next_day: Whether preparing for next day
            period_count: Number of periods in the day (handles DST: 92, 96, or 100)
        """

        if period < 0:
            logger.error(f"Invalid period: {period} (must be non-negative)")
            return None

        current_soe = current_soc / 100.0 * self.battery_settings.total_capacity

        # --- Fetch predictions (issue #395) ---
        # 'sensor'/'fixed' read a cheap, continuously-updating source, so
        # they refetch every quarterly cycle (same as solar, below).
        # 'load_power_7d_avg'/'ha_statistics' average a window of full
        # calendar days ending at today's midnight — that value can't
        # change intraday, so it's only refetched once the date rolls over,
        # instead of only at startup/23:55.
        if (
            self.home_settings.consumption_strategy
            in self._DATE_CACHED_CONSUMPTION_STRATEGIES
        ):
            if (
                self._consumption_predictions is not None
                and self._consumption_predictions_date == time_utils.today()
            ):
                consumption_profile = self._consumption_predictions
            else:
                consumption_profile = self._get_consumption_profile()
                self._consumption_predictions = consumption_profile
                self._consumption_predictions_date = time_utils.today()
        else:
            consumption_profile = self._get_consumption_profile()

        # Index 0 of the horizon is the first day's midnight; each day's slice is
        # sized by that day's real period count (92, 96 or 100).
        first_day = time_utils.today() + timedelta(days=1 if prepare_next_day else 0)
        consumption_predictions = expand_wall_clock_profile(
            consumption_profile, first_day
        )

        if prepare_next_day:
            # The next-day schedule must be built from tomorrow's solar forecast, not today's.
            solar_predictions = self._fetch_tomorrow_solar_forecast()
        else:
            solar_predictions = expand_wall_clock_profile(
                self.controller.get_solar_forecast(), first_day
            )

        # --- Extend arrays to match period_count when horizon spans tomorrow ---
        if period_count > len(consumption_predictions):
            # Consumption: the same wall-clock pattern laid over the following
            # day's real periods, so a 96+100 DST horizon is 196 long (#832, #689).
            consumption_predictions = consumption_predictions + (
                expand_wall_clock_profile(
                    consumption_profile, first_day + timedelta(days=1)
                )
            )
            logger.info(
                "Extended consumption predictions to %d periods for tomorrow horizon",
                len(consumption_predictions),
            )

        if period_count > len(solar_predictions) and not prepare_next_day:
            # Extended horizon: fetch tomorrow's actual solar forecast for better optimization.
            tomorrow_solar = self._fetch_tomorrow_solar_forecast()
            logger.info(
                "Extended solar predictions with tomorrow's forecast (%d periods)",
                len(tomorrow_solar),
            )
            solar_predictions = solar_predictions + tomorrow_solar

        # --- Apply the user's planned consumption changes (issue #428) ---
        # Deliberately here, not inside _get_consumption_profile: after the
        # daily prediction cache, so editing the overlay takes effect on the
        # next run rather than tomorrow; and after the extension above, so a
        # block declared for tomorrow lands on tomorrow instead of today's
        # blocks being duplicated onto it.
        residual_consumption = list(consumption_predictions)
        consumption_predictions, discharge_blocked = self._apply_consumption_overlay(
            consumption_predictions, period_count, prepare_next_day
        )

        # --- Octoplus Power Down export pulse (session windows) ---
        power_down_export_targets, power_down_session_import_caps = (
            self._power_down_export_targets(period_count, prepare_next_day)
        )

        # --- Home-load forecast split (issue #749) ---
        # residual is the forecast before Planned Consumption Changes (already
        # post Managed Loads); planned is the net the overlay applied for the
        # period (post-clamp); total is what the optimizer plans against. The
        # invariant residual + planned == total holds by construction, so the
        # dashboard can stack the two and land on the same curve it draws today.
        # residual_consumption was captured from the pre-overlay array, which is
        # always at least as long as this loop's bound.
        consumption_breakdown_full = [
            ConsumptionBreakdown(
                residual=residual_consumption[i],
                planned=consumption_predictions[i] - residual_consumption[i],
                total=consumption_predictions[i],
            )
            for i in range(min(period_count, len(consumption_predictions)))
        ]

        # --- Build data arrays ---
        consumption_data = [0.0] * period_count
        solar_data = [0.0] * period_count
        combined_soe = [0.0] * period_count
        combined_actions = [0.0] * period_count
        solar_charged = [0.0] * period_count

        if prepare_next_day:
            # Next-day plan: all periods are predictions (no actuals for tomorrow).
            # Seed from real current SOC — at 23:55, current SOC ≈ tomorrow's starting SOC.
            consumption_data = list(consumption_predictions[:period_count])
            solar_data = list(solar_predictions[:period_count])
            combined_soe = [current_soe] * period_count
            optimization_period = 0

        else:
            # Regular run: use actuals for past periods, predictions for current + future
            today_periods = self.historical_store.get_today_periods()
            completed_periods = [
                i for i, p in enumerate(today_periods) if p is not None
            ]

            # Track running SOC for proper SOE progression
            running_soe = current_soe

            for p in range(period_count):
                if p in completed_periods and p < period:
                    # Use actual data for past periods
                    event = self.historical_store.get_period(p)
                    if event:
                        consumption_data[p] = event.energy.home_consumption
                        solar_data[p] = event.energy.solar_production
                        combined_soe[p] = event.energy.battery_soe_end
                        combined_actions[p] = (
                            event.energy.battery_charged
                            - event.energy.battery_discharged
                        )
                        solar_charged[p] = min(
                            event.energy.battery_charged, event.energy.solar_production
                        )
                        # Update running SOE to the end state of this period
                        running_soe = combined_soe[p]
                    else:
                        # Fallback to predictions if event missing
                        consumption_data[p] = (
                            consumption_predictions[p]
                            if p < len(consumption_predictions)
                            else 1.0
                        )
                        solar_data[p] = (
                            solar_predictions[p] if p < len(solar_predictions) else 0.0
                        )
                        # Use the last known SOE for missing data
                        combined_soe[p] = running_soe
                else:
                    # Use predictions for current and future periods
                    consumption_data[p] = (
                        consumption_predictions[p]
                        if p < len(consumption_predictions)
                        else 1.0
                    )
                    solar_data[p] = (
                        solar_predictions[p] if p < len(solar_predictions) else 0.0
                    )

                    # Set correct SOE for optimization starting point
                    if p == period:
                        # This is the optimization starting period - use current SOE
                        combined_soe[p] = current_soe
                        running_soe = current_soe
                    else:
                        # For other future periods, use running SOE (will be updated by optimization)
                        combined_soe[p] = running_soe

            optimization_period = period

        # Ensure current period has correct SOE
        if not prepare_next_day:
            combined_soe[optimization_period] = current_soe

        optimization_data: dict[str, Any] = {
            "full_consumption": consumption_data,
            "full_consumption_breakdown": consumption_breakdown_full,
            "full_solar": solar_data,
            "combined_actions": combined_actions,
            "combined_soe": combined_soe,
            "solar_charged": solar_charged,
            "power_down_export_targets": power_down_export_targets,
            "power_down_session_import_caps": power_down_session_import_caps,
            "discharge_blocked": discharge_blocked,
        }

        logger.debug(f"Optimization data prepared for period {optimization_period}")
        logger.debug(
            f"SOE progression check - Period {period-1}: {combined_soe[period-1]:.1f}, Period {period}: {combined_soe[period]:.1f}"
        )

        return optimization_period, optimization_data

    def _calculate_terminal_curve(
        self,
        buy_prices: list[float],
        cap_sell_prices: list[float],
        optimization_period: int,
    ) -> TerminalValueCurve | None:
        """Build the concave terminal row for the DP (#602).

        The economics live in `core/bess/terminal_value.py` so that production,
        the forecast-robustness harness and the pinned scenario corpus price the
        boundary identically -- see that module for the full rationale (#126,
        #244, #246, #345, #359, #422, #602). This method owns fetching the
        inputs and reporting the result; it does not own the economics.

        The knee needs next-day consumption and solar, which is why this takes
        forecasts where its predecessor took only prices. Both are already
        fetched for the optimization itself, so nothing new is polled.

        Alignment, stated because it is a real approximation and not an
        oversight: `knee_kwh_from_forecast` wants arrays anchored at the
        terminal boundary. On a single-day horizon that boundary is midnight
        tonight and tomorrow's forecasts are exactly right. On a 48h-extended
        horizon -- every afternoon once tomorrow's prices land -- the boundary
        is midnight *tomorrow*, and the day after has no forecast at all:
        Solcast publishes tomorrow, and the consumption profile is a
        time-of-day shape with no notion of which day it describes. Tomorrow's
        PV is therefore used as the stand-in for the day after's. The error is
        one of amplitude, not shape -- sunrise moves by minutes day to day,
        while the knee is an integral up to sunrise -- so it mis-sizes the carry
        on a day whose weather differs sharply from the next, and never
        mis-times it. #422 shows this codebase treats "which day is the terminal
        day" as load-bearing for *prices*, where a single peak can move a cap;
        an integral to sunrise has no such sensitivity.

        Args:
            buy_prices: Full buy price array (from optimization_period onwards)
            optimization_period: Current optimization starting period

        Returns:
            The terminal curve, or None when no horizon remains to value.
        """
        # A horizon with no remaining periods is an expected state here (the
        # last optimization of the day), and there is nothing left to value.
        # The shared formula deliberately raises on empty input instead of
        # defaulting, so this case is owned here rather than there.
        if not buy_prices:
            return None

        curve = calculate_terminal_curve(
            buy_prices,
            cap_sell_prices,
            self._get_consumption_forecast(time_utils.today() + timedelta(days=1)),
            self._fetch_tomorrow_solar_forecast(),
            self.battery_settings,
        )

        logger.info(
            "Terminal curve: %.3f/kWh up to %.2f kWh, then %.3f/kWh "
            "(median_buy=%.3f, efficiency=%.2f)",
            curve.head_rate,
            curve.knee_kwh,
            curve.tail_rate,
            curve.head_rate / self.battery_settings.efficiency_discharge,
            self.battery_settings.efficiency_discharge,
        )
        return curve

    def _get_temperature_derated_charge_limits(
        self, num_periods: int
    ) -> list[float] | None:
        """Get per-period max charge power limits based on temperature forecast.

        When temperature derating is enabled, fetches the weather forecast and
        applies the configured derating curve to produce per-period charge limits.

        Args:
            num_periods: Number of 15-minute periods to produce limits for.

        Returns:
            List of max charge power values (kW) per period, or None if derating
            is disabled.

        Raises:
            RuntimeError: If the weather forecast cannot be fetched (propagated
                from fetch_temperature_forecast).
        """
        if not self.temperature_derating.enabled:
            return None

        weather_entity = self.temperature_derating.weather_entity
        if not weather_entity:
            logger.warning(
                "Temperature derating enabled but weather_entity not configured "
                "- skipping derating"
            )
            return None

        # Get timezone from time_utils (set at startup from HA config)
        timezone_str = str(time_utils.TIMEZONE)

        temperatures = fetch_temperature_forecast(
            ha_url=self.controller.base_url,
            ha_token=self.controller.token,
            weather_entity=weather_entity,
            timezone=timezone_str,
            num_periods=num_periods,
        )

        derated_limits = apply_temperature_derating(
            max_charge_power_kw=self.battery_settings.max_charge_power_kw,
            temperatures=temperatures,
            derating_curve=self.temperature_derating.derating_curve,
        )

        # Log summary for diagnostics
        min_temp = min(temperatures)
        max_temp = max(temperatures)
        min_power = min(derated_limits)
        max_power = max(derated_limits)
        logger.info(
            f"Temperature derating active: temp range {min_temp:.1f}-{max_temp:.1f}°C, "
            f"charge power range {min_power:.1f}-{max_power:.1f}kW "
            f"(nominal {self.battery_settings.max_charge_power_kw:.1f}kW)"
        )

        return derated_limits

    def _get_peak_shaving_import_cap_limits(
        self, remaining_entries: list[dict[str, Any]], dt: float
    ) -> list[float | None] | None:
        """Get per-period grid-import caps for a configured peak-shaving window.

        Mirrors `_get_temperature_derated_charge_limits`: builds the
        per-period array from the peak-shaving settings, or returns None
        when disabled. Uses each price entry's own local "YYYY-MM-DD HH:MM"
        timestamp (`PriceManager`'s format) rather than a separate forecast
        fetch, since window membership only needs the calendar day/time,
        already known for every period in the plan.

        When a month-peak entity is configured, the cap follows the month's
        highest import so far (see `peak_shaving_import_cap_per_period`).

        Args:
            remaining_entries: Price entries for the remaining horizon (same
                slice `_run_optimization` extracts buy/sell prices from).
            dt: Period duration in hours.

        Returns:
            List of per-period import caps (kWh), or None if peak-shaving is
            disabled.

        Raises:
            PeakShavingSensorError: If the month-peak entity is configured but
                unusable. Not caught into the fixed cap: planning against the
                wrong peak could set a new monthly peak.
        """
        if not self.peak_shaving.enabled:
            return None
        timestamps = [entry["timestamp"] for entry in remaining_entries]
        month_peak = self._read_month_peak()
        return peak_shaving_import_cap_per_period(
            self.peak_shaving, timestamps, dt, month_peak
        )

    def _read_month_peak(self) -> MonthPeak | None:
        """Read the month-peak entity, or None when none is configured."""
        try:
            peak_kw = self.controller.get_peak_shaving_month_peak_kw()
        except PeakShavingSensorError as e:
            # Propagates -- no silent fallback to the fixed cap. Recording it
            # first is what puts it on the dashboard: the caller's blanket
            # handler logs and returns False, which on its own leaves the
            # schedule frozen at the last good one with no user-visible signal.
            logger.error("Peak shaving month peak is unusable: %s", e)
            self._runtime_failure_tracker.record_failure_once(
                category="PEAK_SHAVING_SENSOR",
                operation=(
                    "Peak shaving month peak entity could not be read — "
                    "optimization is blocked until it reports a kW value"
                ),
                error=e,
            )
            raise
        self._runtime_failure_tracker.dismiss_by_category("PEAK_SHAVING_SENSOR")
        if peak_kw is None:
            return None
        return MonthPeak(month=time_utils.now().strftime("%Y-%m"), kw=peak_kw)

    def _extract_buy_sell_prices(
        self, entries: list[dict[str, Any]]
    ) -> tuple[list[float], list[float]]:
        """Split pre-calculated price entries into buy and sell price lists.

        Mirrors the extraction inside ``_run_optimization`` so the apply path
        can reproduce the DP results table when the schedule changes.
        """
        return (
            [entry["buyPrice"] for entry in entries],
            [entry["sellPrice"] for entry in entries],
        )

    def _run_optimization(
        self,
        optimization_period: int,
        optimization_data: dict[str, Any],
        prices: list[float],
        price_entries: list[dict[str, Any]],
        prepare_next_day: bool,
    ) -> OptimizationResult | None:
        """Run optimization - now returns OptimizationResult directly."""

        try:
            current_soe = optimization_data["combined_soe"][optimization_period]

            # Calculate initial cost basis
            if prepare_next_day:
                initial_cost_basis = self.battery_settings.cycle_cost_per_kwh
            else:
                initial_cost_basis = self._calculate_initial_cost_basis(
                    optimization_period
                )

            # Get optimization portions (slice from current period)
            remaining_prices = prices[optimization_period:]
            remaining_consumption = optimization_data["full_consumption"][
                optimization_period:
            ]
            remaining_solar = optimization_data["full_solar"][optimization_period:]

            # Ensure array lengths match
            n_periods = len(remaining_prices)
            if len(remaining_consumption) != n_periods:
                if len(remaining_consumption) < n_periods:
                    remaining_consumption.extend(
                        [1.0] * (n_periods - len(remaining_consumption))
                    )
                else:
                    remaining_consumption = remaining_consumption[:n_periods]

            if len(remaining_solar) != n_periods:
                if len(remaining_solar) < n_periods:
                    remaining_solar.extend([0.0] * (n_periods - len(remaining_solar)))
                else:
                    remaining_solar = remaining_solar[:n_periods]

            logger.info(
                f"Running optimization for {n_periods} periods from {format_period(optimization_period)}"
            )

            # Get buy and sell prices from pre-calculated price entries
            # This preserves direct sell prices from sources like Octopus Energy
            remaining_entries = price_entries[optimization_period:]
            buy_prices, sell_prices = self._extract_buy_sell_prices(remaining_entries)

            # Scope the arbitrage-consistency cap to sell prices on the
            # terminal boundary's own calendar day (#422): on a 48h-extended
            # horizon, `sell_prices` above also carries today's still-
            # remaining periods, and a near-term peak there (an opportunity
            # the plan's own schedule is already consuming) must not inflate
            # the cap for a later, economically unrelated day's terminal
            # energy. Single-day horizons are unaffected -- the terminal day
            # is the only day present, so this is identical to sell_prices.
            # Still needed after #602: the cap governs the no-PV regime, which
            # is where the concave row's knee cannot bind.
            # The terminal day is located by position, not by timestamp label:
            # labels are naive wall clock, so on a 100-period day the last four
            # roll over onto the next date (#832).
            today_period_count = get_period_count(time_utils.today())
            terminal_day_start = (
                today_period_count
                if not prepare_next_day and len(price_entries) > today_period_count
                else 0
            )
            cap_sell_prices = [
                entry["sellPrice"]
                for entry in price_entries[
                    max(terminal_day_start, optimization_period) :
                ]
            ]

            # Terminal valuation for end-of-horizon energy.
            terminal_curve = self._calculate_terminal_curve(
                buy_prices, cap_sell_prices, optimization_period
            )

            # Get temperature-based charge power limits if derating is enabled.
            # The returned list is already sized for n_periods (the remaining horizon).
            max_charge_power_per_period = self._get_temperature_derated_charge_limits(
                n_periods
            )

            # Get peak-shaving grid-import caps if that's enabled (#96).
            peak_shaving_import_cap_per_period = (
                self._get_peak_shaving_import_cap_limits(remaining_entries, dt=0.25)
            )

            # Octoplus Power Down: both full-day lists (or both None) were
            # built for the whole horizon by _power_down_export_targets, so
            # slicing from optimization_period lines them up with every other
            # remaining_* array above -- period_count there equals len(prices).
            power_down_export_targets = optimization_data["power_down_export_targets"]
            min_grid_export_kwh_per_period = (
                None
                if power_down_export_targets is None
                else power_down_export_targets[optimization_period:]
            )
            power_down_session_import_caps = optimization_data[
                "power_down_session_import_caps"
            ]
            session_import_cap_kwh_per_period = (
                None
                if power_down_session_import_caps is None
                else power_down_session_import_caps[optimization_period:]
            )

            # Grid-only Planned Consumption Changes (#936): built for the whole
            # horizon by _apply_consumption_overlay, sliced like the lists above.
            discharge_blocked = optimization_data["discharge_blocked"]
            discharge_blocked_per_period = (
                None
                if discharge_blocked is None
                else discharge_blocked[optimization_period:]
            )

            # Run DP optimization with strategic intent capture - returns OptimizationResult directly
            optimizer_inputs: dict[str, Any] = {
                "buy_price": buy_prices,
                "sell_price": sell_prices,
                "home_consumption": remaining_consumption,
                "solar_production": remaining_solar,
                "initial_soe": current_soe,
                "battery_settings": self.battery_settings,
                "initial_cost_basis": initial_cost_basis,
                "period_duration_hours": 0.25,  # Always quarterly after normalization in _get_price_data
                "terminal_curve": terminal_curve,
                "currency": self.home_settings.currency,
                "max_charge_power_per_period": max_charge_power_per_period,
                "capabilities": self.platform_capabilities,
                "export_curtailment_active": self.export_curtailment_active,
                "home_settings": self.home_settings,
                "peak_shaving_import_cap_per_period": peak_shaving_import_cap_per_period,
                "min_grid_export_kwh_per_period": min_grid_export_kwh_per_period,
                "session_import_cap_kwh_per_period": session_import_cap_kwh_per_period,
                "discharge_blocked_per_period": discharge_blocked_per_period,
            }
            result = optimize_battery_schedule(**optimizer_inputs)

            # Add timestamps to period data (algorithm is time-agnostic, operates on relative indices)
            self._add_timestamps_to_period_data(
                result, optimization_period, next_day=prepare_next_day
            )

            # Store full day data in result for UI
            result.input_data["full_home_consumption"] = optimization_data[
                "full_consumption"
            ]
            result.input_data["full_solar_production"] = optimization_data["full_solar"]

            horizon_start = time_utils.period_index_to_timestamp(
                today_period_count if prepare_next_day else optimization_period
            )
            # Only the settings are copied: they alone are updated in place.
            self._last_optimizer_run = (
                time_utils.now(),
                horizon_start,
                {
                    **optimizer_inputs,
                    "battery_settings": copy.deepcopy(self.battery_settings),
                    "home_settings": copy.deepcopy(self.home_settings),
                },
            )

            return result

        except Exception as e:
            logger.error(f"Optimization failed: {e}")
            return None

    def _add_timestamps_to_period_data(
        self,
        result: OptimizationResult,
        optimization_period: int,
        next_day: bool = False,
    ) -> None:
        """
        Add timestamps and correct period indices in period data after optimization.

        The DP algorithm is time-agnostic and operates on relative period indices (0 to horizon-1).
        This method maps those relative indices to actual timestamps and period indices based on
        optimization_period.

        For next-day plans (prepare_next_day=True), pass timestamp_base=today_period_count so
        that timestamps land on tomorrow's date rather than today's (fixes issue #155).

        When next_day=True the period indices (0-95) refer to tomorrow, so we offset
        by today's period count before calling period_index_to_timestamp so that the
        returned timestamps carry tomorrow's date instead of today's.

        Args:
            result: OptimizationResult containing period_data with relative periods (0, 1, 2, ...) and None timestamps
            optimization_period: The actual period index where optimization started (0-95 for today, 96-191 for tomorrow, etc.)
            next_day: True when generating timestamps for the next-day schedule (prepare_next_day path)
        """
        # For next-day schedules, period 0 means tomorrow 00:00.  period_index_to_timestamp
        # anchors index 0 to today, so we shift by today's period count to land in tomorrow.
        timestamp_offset = get_period_count(time_utils.today()) if next_day else 0

        for i, period_data in enumerate(result.period_data):
            # Calculate actual period index (within the schedule's own day)
            actual_period = optimization_period + i

            # Convert period index to timezone-aware timestamp using DST-safe utility.
            # Add timestamp_offset so next-day periods resolve to tomorrow's date.
            timestamp = period_index_to_timestamp(actual_period + timestamp_offset)

            # Update the period_data with correct period index and timestamp (dataclass is mutable)
            period_data.period = actual_period
            period_data.timestamp = timestamp

    def _create_updated_schedule(
        self,
        optimization_period: int,
        result: OptimizationResult,
        prices: list[float],
        optimization_data: dict[str, Any],
        is_first_run: bool,
        prepare_next_day: bool,
    ) -> DPSchedule | None:
        """Create updated schedule from OptimizationResult with strategic intents and CORRECT SOC mapping."""

        try:
            logger.info("=== SCHEDULE CREATION DEBUG START ===")
            logger.info(
                f"optimization_period: {optimization_period} ({format_period(optimization_period)}), prepare_next_day: {prepare_next_day}"
            )

            # Extract PeriodData (actually period data) directly from OptimizationResult
            period_data_list = result.period_data

            # Start with the optimization_data SOE values (which have correct progression)
            combined_soe = optimization_data["combined_soe"].copy()
            combined_actions = optimization_data["combined_actions"].copy()
            solar_charged = optimization_data["solar_charged"].copy()

            logger.info(
                f"Initial SOE from optimization_data: {combined_soe[optimization_period:optimization_period+3]}"
            )

            # Only update the periods that were actually optimized
            logger.info(
                f"Got {len(period_data_list)} period data objects from optimization"
            )

            # Use actual array length for DST safety (92/96/100 periods)
            num_periods = len(combined_soe)
            breakdown_full = optimization_data.get("full_consumption_breakdown") or []
            for i, period_data in enumerate(period_data_list):
                target_period = optimization_period + i
                if target_period < num_periods:
                    logger.debug(
                        f"  Mapping period data index {i} (action={period_data.decision.battery_action:.1f}) to period {target_period}"
                    )
                    combined_actions[target_period] = (
                        period_data.decision.battery_action or 0.0
                    )
                    # Store the SOE directly (it's already in the correct format from period data)
                    combined_soe[target_period] = period_data.energy.battery_soe_end
                    # Carry the home-load split (#749) onto the PeriodData that
                    # schedule_store persists and the daily view reads back.
                    if target_period < len(breakdown_full):
                        period_data.consumption_breakdown = breakdown_full[
                            target_period
                        ]

            # Log the corrected SOE progression
            logger.info("CORRECTED SOE progression:")
            for p in range(
                max(0, optimization_period - 1),
                min(num_periods, optimization_period + 4),
            ):
                soc_percent = (
                    combined_soe[p] / self.battery_settings.total_capacity
                ) * 100
                action = combined_actions[p]
                logger.info(
                    f"  Period {p}: SOE={combined_soe[p]:.1f}kWh ({soc_percent:.1f}%), Action={action:.1f}kW"
                )

            # Create strategic intents array from OptimizationResult
            # DP intents are authoritative - do NOT override with inferred intents from historical data
            # (that causes feedback loop: export → inferred BATTERY_EXPORT → grid_first mode → more export)
            #
            # IMPORTANT: Preserve previous strategic intents for past periods (0 to optimization_period-1)
            # to avoid the "majority IDLE" bug where updating at :45 (period 3 of an hour) causes
            # periods 0,1,2 to default to IDLE, flipping the hourly intent and dropping TOU coverage.
            if (
                self._inverter_controller.strategic_intents
                and len(self._inverter_controller.strategic_intents)
                >= optimization_period
            ):
                # Preserve previous intents for past periods
                full_day_strategic_intents = (
                    self._inverter_controller.strategic_intents.copy()
                )
                logger.debug(
                    f"Preserving {optimization_period} past strategic intents from previous schedule"
                )
            else:
                # First run of the day or no previous schedule - initialize to IDLE
                # Use get_period_count() to handle DST (92/96/100 periods)
                today = time_utils.today()
                num_periods = get_period_count(today)
                full_day_strategic_intents = ["IDLE"] * num_periods
                logger.debug(
                    f"No previous strategic intents available, initializing {num_periods} periods to IDLE"
                )

            # Fill in optimized periods from the new optimization result.
            # Unlike full_day_strategic_intents (which carries forward real
            # values for already-elapsed periods too, see above),
            # full_day_period_data has no equivalent "previous" source to
            # carry forward, so pre-optimization-period entries stay None
            # -- the two lists are the same length but not both fully
            # populated at the same indices. A future consumer zipping them
            # together must treat None as "no data for this period."
            full_day_period_data: list = [None] * len(full_day_strategic_intents)
            for i, period_data in enumerate(period_data_list):
                target_period = optimization_period + i
                if target_period < len(full_day_strategic_intents):
                    full_day_strategic_intents[target_period] = (
                        period_data.decision.strategic_intent
                    )
                    full_day_period_data[target_period] = period_data

            # Store this run's actual starting SOE (kWh) in OptimizationResult.
            # Must always reflect what the DP started this specific run from,
            # not the day's midnight SOC - see issue #292.
            if period_data_list:
                result.input_data["initial_soe"] = period_data_list[
                    0
                ].energy.battery_soe_start

            # Separately record the midnight SOE (kWh), distinct from this
            # run's starting SOE above, for debug-export/chart-anchoring use.
            total_cap = self.battery_settings.total_capacity
            if self._initial_soc_pct is not None:
                result.input_data["day_start_soe"] = (
                    self._initial_soc_pct / 100.0 * total_cap
                )

            # Store in schedule store - now using OptimizationResult directly
            self.schedule_store.store_schedule(
                optimization_result=result,
                optimization_period=optimization_period,
            )

            # Truncate all arrays to today's period count before creating DPSchedule.
            # The optimizer may have used an extended horizon (two days) to make
            # better decisions for today, but DPSchedule and InverterController are
            # day-centric and the Growatt inverter has no date awareness in TOU segments.
            if not prepare_next_day:
                today_period_count = get_period_count(time_utils.today())
                if len(combined_soe) > today_period_count:
                    logger.info(
                        "Truncating schedule arrays from %d to %d periods (today only)",
                        len(combined_soe),
                        today_period_count,
                    )
                    combined_soe = combined_soe[:today_period_count]
                    combined_actions = combined_actions[:today_period_count]
                    solar_charged = solar_charged[:today_period_count]
                    prices = prices[:today_period_count]
                    optimization_data["full_consumption"] = optimization_data[
                        "full_consumption"
                    ][:today_period_count]
                    optimization_data["full_solar"] = optimization_data["full_solar"][
                        :today_period_count
                    ]

            # Recalculate EconomicSummary scoped to today only.
            # The DP algorithm computes economic_summary over the full extended horizon
            # (two days), which inflates profitability gate and prediction snapshots.
            if not prepare_next_day:
                today_period_count = get_period_count(time_utils.today())
                today_result_count = today_period_count - optimization_period
                today_result_periods = period_data_list[:today_result_count]
                today_base_cost = sum(
                    pd.economic.grid_only_cost for pd in today_result_periods
                )
                # Reported cost must reflect what will actually happen at
                # runtime, not the honest physics-only price PeriodData
                # itself keeps (#502) -- see the matching comment in
                # dp_battery_algorithm.py's own battery_solar_cost
                # aggregation for why the raw period_data_list stays
                # untouched. today_solar_only_cost must come from the SAME
                # curtailment-adjusted copies as today_optimized_cost, not
                # the honest periods, or the battery-vs-solar-only savings
                # subtraction below mixes a curtailed total against an
                # uncurtailed baseline (code review finding).
                today_curtailment_adjusted_periods = [
                    apply_export_curtailment_to_period_data(
                        pd,
                        self.export_curtailment_active,
                        self.battery_settings.export_curtailment_price_floor,
                    )
                    for pd in today_result_periods
                ]
                today_solar_only_cost = sum(
                    pd.economic.solar_only_cost
                    for pd in today_curtailment_adjusted_periods
                )
                today_optimized_cost = sum(
                    pd.economic.hourly_cost for pd in today_curtailment_adjusted_periods
                )
                today_charged = sum(
                    pd.energy.battery_charged for pd in today_result_periods
                )
                today_discharged = sum(
                    pd.energy.battery_discharged for pd in today_result_periods
                )
                today_savings = today_base_cost - today_optimized_cost
                today_solar_savings = today_solar_only_cost - today_optimized_cost

                result.economic_summary = EconomicSummary(
                    grid_only_cost=today_base_cost,
                    solar_only_cost=today_solar_only_cost,
                    battery_solar_cost=today_optimized_cost,
                    grid_to_solar_savings=today_base_cost - today_solar_only_cost,
                    grid_to_battery_solar_savings=today_savings,
                    solar_to_battery_solar_savings=today_solar_savings,
                    grid_to_battery_solar_savings_pct=(
                        (today_savings / today_base_cost) * 100
                        if today_base_cost > 0
                        else 0
                    ),
                    total_charged=today_charged,
                    total_discharged=today_discharged,
                )

            # Create DPSchedule with corrected SOE and strategic intents
            # Convert EconomicSummary to dict for DPSchedule
            if result.economic_summary is None:
                raise ValueError(
                    "OptimizationResult missing economic_summary - algorithm should always provide this"
                )

            summary_dict = {
                "grid_only_cost": result.economic_summary.grid_only_cost,
                "solar_only_cost": result.economic_summary.solar_only_cost,
                "battery_solar_cost": result.economic_summary.battery_solar_cost,
                "grid_to_solar_savings": result.economic_summary.grid_to_solar_savings,
                "grid_to_battery_solar_savings": result.economic_summary.grid_to_battery_solar_savings,
                "solar_to_battery_solar_savings": result.economic_summary.solar_to_battery_solar_savings,
                "grid_to_battery_solar_savings_pct": result.economic_summary.grid_to_battery_solar_savings_pct,
                "total_charged": result.economic_summary.total_charged,
                "total_discharged": result.economic_summary.total_discharged,
            }

            temp_schedule = DPSchedule(
                actions=combined_actions,
                state_of_energy=combined_soe,  # This now has correct SOE progression
                prices=prices,
                cycle_cost=self.battery_settings.cycle_cost_per_kwh,
                hourly_consumption=optimization_data["full_consumption"],
                hourly_data={
                    "strategic_intent": full_day_strategic_intents
                },  # Simplified for DPSchedule compatibility
                summary=summary_dict,  # Now properly converted to dict
                solar_charged=solar_charged,
                original_dp_results={
                    "strategic_intent": full_day_strategic_intents,
                    "period_data": full_day_period_data,
                },  # Store strategic intents and period data (#320: period_data is
                # preparatory plumbing for a future controller-side flip-
                # suppression feature, deferred, no consumer in this repo yet)
            )

            # Override the strategic intents in the schedule with corrected data
            temp_schedule.strategic_intents = full_day_strategic_intents

            return temp_schedule

        except Exception as e:
            logger.error(f"Failed to create schedule: {e}")
            logger.error(f"Trace: {traceback.format_exc()}")
            return None

    def _should_apply_schedule(
        self,
        is_first_run: bool,
        period: int,
        prepare_next_day: bool,
        optimization_period: int,
        temp_schedule: DPSchedule,
    ) -> tuple[bool, str]:
        """Determine if schedule should be applied based on TOU differences from current period onwards."""

        logger.info("Evaluating whether to apply new schedule at period %d", period)

        # Retry failed hardware write from previous cycle
        if self._hardware_write_pending:
            logger.info(
                "DECISION: Apply schedule - retrying previously failed hardware write"
            )
            return True, "Retry failed hardware write"

        # Special case: preparing next day (runs at 23:55 for 00:00 start)
        if prepare_next_day:
            # Compare full day TOU settings for tomorrow (from start of day)
            schedules_differ, reason = self._inverter_controller.evaluate_intents(
                temp_schedule, current_period=0
            )

            logger.info(
                "DECISION for next day: %s - %s",
                "Apply" if schedules_differ else "Keep",
                reason,
            )
            return schedules_differ, f"Next day: {reason}"

        # Normal case: compare TOU settings from current period onwards
        try:
            schedules_differ, reason = self._inverter_controller.evaluate_intents(
                temp_schedule, current_period=period
            )

            if schedules_differ:
                logger.info("DECISION: Apply schedule - %s", reason)
            else:
                logger.info("DECISION: Keep current schedule - %s", reason)

            return schedules_differ, reason

        except Exception as e:
            logger.warning("Schedule comparison failed: %s, applying new schedule", e)
            return True, f"Schedule comparison error: {e}"

    def _apply_schedule(
        self,
        period: int,
        temp_schedule: DPSchedule,
        reason: str,
        prepare_next_day: bool,
    ) -> None:
        """Apply schedule to hardware."""

        logger.info("=" * 80)
        logger.info("=== SCHEDULE APPLICATION START ===")
        logger.info(
            "Period: %d (%s), Reason: %s, Next day: %s",
            period,
            format_period(period),
            reason,
            prepare_next_day,
        )
        logger.info("=" * 80)

        logger.info("Schedule update required: %s", reason)
        self._current_schedule = temp_schedule

        effective_period = 0 if prepare_next_day else period
        self._inverter_controller.apply_intents(temp_schedule, effective_period)

        try:
            if self._controller is None:
                logger.error("Cannot apply schedule: controller is not available")
            else:
                # No snapshot of "what's on hardware" is passed in: platforms
                # that need it read the inverter themselves. Passing our own
                # pre-apply model let the two drift apart (issue #551).
                self._inverter_controller.sync_to_hardware(
                    self._controller, effective_period
                )

            # Clear corruption flag after successful hardware write
            if self._inverter_controller.corruption_detected:
                logger.info(
                    "Corruption recovery complete - clearing corruption flag after successful hardware write"
                )
                self._inverter_controller.corruption_detected = False

            self._hardware_write_pending = False
            logger.info("Schedule applied successfully")

        except Exception as e:
            self._hardware_write_pending = True
            logger.error(
                "Hardware write failed: %s — strategic intents are active, "
                "hardware will be retried next cycle",
                e,
            )

    def _apply_period_schedule(self, period: int) -> bool:
        """The quarterly cycle's write of one of today's periods.

        `period` is the current period, computed from the clock by the cycle
        that calls this; the write itself goes through the one reconcile entry
        point (`docs/agents/architecture.md` → Hardware Control, #952).
        """
        applied = self._reconcile(
            time_utils.period_index_to_timestamp(period), ApplyTrigger.QUARTERLY
        )
        # Apply charging power rate (BSM-level concern: uses power monitor)
        self.adjust_charging_power()
        return applied

    def reconcile_current_period(self, trigger: ApplyTrigger) -> bool:
        """Reconcile the period the clock is in now -- what retries and the
        minute tick call. Returns whether the inverter holds the wanted state
        (True also when there was nothing to write). A fresh install with no
        inverter platform has nothing to reconcile."""
        if not self.is_configured:
            return True
        return self._reconcile(time_utils.current_period_start(), trigger)

    def _reconcile(self, period_start: datetime, trigger: ApplyTrigger) -> bool:
        """The only path that writes a period's controls to the inverter.

        Holds `_control_lock` so a quarterly cycle, a retry and a minute tick
        never write concurrently. A minute tick that finds the lock held skips
        instead of waiting: the writer holding it is applying the current
        state anyway, and queued ticks would pile up behind a slow cloud
        write.
        """
        if not self._control_lock.acquire(
            blocking=trigger is not ApplyTrigger.MINUTE_TICK
        ):
            logger.debug("Reconcile (%s) skipped: another write in progress", trigger)
            return True
        try:
            return self._reconcile_locked(period_start, trigger)
        finally:
            self._control_lock.release()

    def _reconcile_locked(self, period_start: datetime, trigger: ApplyTrigger) -> bool:
        assert self._inverter_controller is not None
        if trigger is ApplyTrigger.RETRY and not self._retry_still_due(period_start):
            return True
        # The tick re-checks a quarter already attempted; writing a new one is
        # the quarterly cycle's job. At :00 the tick would otherwise write the
        # new quarter from the plan in force before the re-plan -- a second
        # write every quarter, racing the cycle's TOU/VPP writes -- and before
        # the first optimization it would report a missing plan (#952 review).
        last = self._last_attempted
        if trigger is ApplyTrigger.MINUTE_TICK and not (
            last is not None and _same_instant(last.period_start, period_start)
        ):
            return True
        period = time_utils.timestamp_to_period_index(period_start)
        pt = format_period(period)

        # The plan is looked up by the period's start instant, never by a
        # quarter index into arrays the 23:55 next-day run replaces (#952).
        period_data = self.schedule_store.get_period_data_at(period_start)
        if period_data is None:
            reported = self._no_plan_reported_for
            if reported is None or not _same_instant(reported, period_start):
                self._no_plan_reported_for = period_start
                self._report_period_apply_failure(
                    f"Period {period} ({pt}): no plan for this period, "
                    "inverter left unchanged",
                    "No optimization result covers this period",
                )
            return False

        # Read once: an API call may set or clear the mode during this
        # reconcile, and curtailment, the target and history must agree.
        forced = self._forced_command(period_data)
        if trigger in (ApplyTrigger.QUARTERLY, ApplyTrigger.FORCE_MODE):
            self._apply_export_curtailment(
                period, period_data, forced=forced is not None
            )

        # Each live input is read exactly once per reconcile.
        inhibit_active = self.controller.get_discharge_inhibit_active()
        intent = forced[0] if forced else period_data.decision.strategic_intent
        stores_surplus = (
            inhibit_active
            and self._inverter_controller.stores_surplus_while_inhibited(intent)
        )
        live = LiveInputs(
            inhibit_active=inhibit_active,
            at_reserve_floor=self._at_reserve_floor(),
            solar_surplus_kw=self._live_solar_surplus_kw() if stores_surplus else None,
        )
        target = derive_period_target(
            period_start,
            period,
            period_data,
            live,
            self._inverter_controller,
            self.platform_capabilities.discharge_rate_is_load_following,
            forced,
        )

        # A tick with nothing new to say writes nothing: an unchanged target
        # was already attempted, and a failed attempt is retried by the timed
        # retries, not every minute (#741).
        if trigger is ApplyTrigger.MINUTE_TICK and target == self._last_attempted:
            return True
        self._last_attempted = target
        if target.forced:
            logger.warning(
                "Period %d (%s): FORCE MODE %s (planned: %s)",
                period,
                pt,
                target.intent,
                period_data.decision.strategic_intent,
            )

        logger.info(
            "Period %d (%s) [%s]: Intent=%s, Action=%.2f kW, DischargeRate=%d%%%s",
            period,
            pt,
            trigger.value,
            target.intent,
            target.battery_action_kw,
            target.discharge_rate,
            " (discharge inhibited)" if target.inhibit_active else "",
        )

        success, error_msg = self._inverter_controller.apply_period(
            self.controller, target
        )
        if success:
            self._last_applied = target
            # History records what commanded the inverter, so only a write
            # that landed. An unforced one clears the entry: cleared
            # mid-period, the plan now commands the period.
            self.schedule_store.set_forced_intent(
                period_start, target.intent if target.forced else None
            )
            # Ends this period's retries, or an earlier period's whose jobs
            # never ran (a misfire): a successful period clears the banner, so
            # an old failure must not surface later when another one fails.
            self._end_pending_failure(report=False)
            self._runtime_failure_tracker.dismiss_by_category("period_apply")
            return True

        self._on_apply_failure(target, trigger, error_msg)
        return False

    def commanded_mode_fields(self) -> dict:
        """Mode fields for the last period write that succeeded; empty before
        the first one, when nothing is known to be in force."""
        assert self._inverter_controller is not None
        if self._last_applied is None:
            return {}
        return self._inverter_controller.commanded_mode_fields(self._last_applied)

    def _forced_command(self, period_data: PeriodData) -> tuple[str, float] | None:
        """The active force mode's ``(intent, battery_action_kw)`` for this
        period, or None while the plan is followed (#879).

        The power is the force mode's own rule
        (`force_mode.forced_period_action_kwh`: full power within the fuse)
        applied to this period's forecast load and solar, so the forced
        command is derived from the time-keyed plan row, like the planned
        one (#952).
        """
        mode = self._force_mode
        if mode is None:
            return None
        action_kwh = self._forced_mode_action_kwh(mode, period_data)
        return forced_intent(mode, action_kwh), action_kwh / time_utils.PERIOD_HOURS

    def forced_action_kwh(self, period_data: PeriodData) -> float | None:
        """The battery action a force mode gives this period, for display, or
        None where the plan is followed: the recorded force of a period already
        written, the active mode for the current and later ones."""
        assert period_data.timestamp is not None
        mode = self.schedule_store.get_forced_intent(period_data.timestamp)
        if mode is None and period_data.timestamp.astimezone(
            UTC
        ) >= time_utils.current_period_start().astimezone(UTC):
            mode = self._force_mode
        if mode is None:
            return None
        return self._forced_mode_action_kwh(mode, period_data)

    def _forced_mode_action_kwh(self, mode: str, period_data: PeriodData) -> float:
        return forced_period_action_kwh(
            mode,
            self.battery_settings,
            self.home_settings,
            self.platform_capabilities,
            home_kwh=period_data.energy.home_consumption,
            solar_kwh=period_data.energy.solar_production,
            dt=time_utils.PERIOD_HOURS,
        )

    def _dismiss_superseded_rebuild_failure(self) -> None:
        """Clear a failed force-mode rebuild once a later schedule update has
        put both the schedule and the current period on the inverter: the
        banner says the inverter kept the old schedule. A period write alone
        (a minute tick, a retry) does not make that untrue on a TOU or
        period-list platform, whose schedule write it does not redo."""
        if not self._hardware_write_pending:
            self._runtime_failure_tracker.dismiss_by_category(
                FORCE_MODE_REBUILD_FAILURE
            )

    def _apply_export_curtailment(
        self, period: int, period_data: PeriodData, forced: bool
    ) -> None:
        """PV export-limit curtailment (issue #269): opt-in, platform-agnostic.

        Curtail whenever this period is exporting at a sell price below the
        configured floor, regardless of strategic_intent (the reporting
        evidence showed the "battery full" case classifies as SOLAR_STORAGE,
        not SOLAR_EXPORT). No-op on platforms without
        supports_export_limit_control via InverterController.apply_export_limit.

        The write is skipped only when there's genuinely nothing to assert: no
        export this period AND the hardware isn't currently curtailed. Any
        exporting period (re)asserts the correct state, and
        _export_limit_curtailed forces a release on a later non-exporting
        period that would otherwise leave an earlier curtailment stuck on.

        A write failure here (e.g. an unconfigured entity) must not take down
        the rest of this period's hardware apply.

        Under a force mode the verdict is skipped: it comes from the unforced
        plan's export, which says nothing about the forced command, and
        curtailing would cap a forced BATTERY_EXPORT. Only a curtailment left
        on from before the override is released.
        """
        if not self.battery_settings.export_curtailment_enabled:
            return
        if forced:
            if not self._export_limit_curtailed:
                return
            should_curtail = False
        else:
            if not (
                period_data.energy.grid_exported > 0 or self._export_limit_curtailed
            ):
                return
            should_curtail = self.battery_settings.should_curtail_export(
                period_data.energy.grid_exported,
                period_data.economic.sell_price,
            )
        assert self._inverter_controller is not None
        try:
            self._inverter_controller.apply_export_limit(
                self.controller, should_curtail
            )
            self._export_limit_curtailed = should_curtail
            self._runtime_failure_tracker.dismiss_by_category(
                "export_limit_curtailment"
            )
        except Exception as e:
            # ha_api_controller's own retry logic already records a failure
            # under this same category via record_failure_once for HTTP-level
            # errors, so coalesce with it instead of a second banner entry.
            self._runtime_failure_tracker.record_failure_once(
                category="export_limit_curtailment",
                operation=f"Period {period}: apply export-limit curtailment",
                error=e,
            )

    def _report_period_apply_failure(self, operation: str, error_msg: str) -> None:
        """Show one banner for the most recent period that could not be applied."""
        self._runtime_failure_tracker.dismiss_by_category("period_apply")
        self._runtime_failure_tracker.record_failure(
            category="period_apply",
            operation=operation,
            error=Exception(error_msg),
        )

    def _live_solar_surplus_kw(self) -> float:
        """Measured solar minus house load (#991), 0.0 when either is
        unreadable: with no known surplus the battery is only held."""
        solar_w = self.controller.get_pv_power()
        load_w = self.controller.get_local_load_power()
        if solar_w is None or load_w is None:
            logger.warning(
                "Solar surplus unknown (solar=%s W, load=%s W): holding the "
                "battery without storing surplus while discharge is inhibited",
                solar_w,
                load_w,
            )
            return 0.0
        surplus_kw: float = (solar_w - load_w) / 1000
        return max(0.0, surplus_kw)

    def _at_reserve_floor(self) -> bool:
        """Whether the battery is sitting on its reserve floor right now (#592).

        Read live rather than taken from the plan: an IDLE hold exists to
        protect stored energy from self-consumption, so what decides whether
        the hold is worth anything is whether energy is actually there now. A
        plan that expected a reserve does not mean one survived.

        Called fresh at each write, including retries minutes later, for the
        same reason -- a captured flag would command the inverter on a SoC
        that has since moved.

        The SoE conversion deliberately mirrors `min_soe_kwh`'s own
        (`total_capacity * pct / 100`, settings.py) rather than the equivalent
        `pct / 100 * total_capacity`. The two can differ in the last bit, and
        the case that decides this branch is exact equality -- a battery
        parked on its floor overnight, which is precisely the reported
        scenario.

        **An unreadable SoC holds, and says so.** `get_battery_soc()` is
        `float | None`, so a transient unavailable/unknown sensor must be
        decided here rather than propagating: this runs for every platform on
        every period write, and two of its callers (the retry closure's
        apscheduler job and the every-minute discharge-inhibit job) have no
        exception handling at all, so raising would take down far more than
        this flag. Holding is chosen over releasing because it is the safe
        direction and is exactly the pre-#592 behaviour -- releasing is what
        could let the inverter's own self-use draw the battery down, so it
        must never happen on a reading we could not verify. This is an
        explicit, logged branch, not a silent fallback: rules.md forbids
        degrading quietly, not choosing a safe outcome loudly.

        Validation is `_get_current_battery_soc()`'s, reused rather than
        restated, so the definition of a valid reading stays in one place.
        """
        soc = self._get_current_battery_soc()
        if soc is None:
            logger.warning(
                "Reserve-floor check: SoC unreadable — holding the battery "
                "(not releasing VPP control) until a valid reading returns"
            )
            return False
        current_soe = self.battery_settings.total_capacity * soc / 100.0
        return current_soe <= self.battery_settings.min_soe_kwh

    # Timed retries of a failed period write, minutes after the FIRST attempt
    # (the old chain measured the second from the first retry: +3, +11).
    _PERIOD_RETRY_DELAYS_MIN: ClassVar[list[int]] = [3, 8]

    def _run_period_retry(self) -> None:
        """A retry job. It carries no command: it reconciles the period the
        clock is in now, so a re-plan or an inhibit change since the failure
        is what gets written (#952)."""
        self._reconcile(time_utils.current_period_start(), ApplyTrigger.RETRY)

    def _retry_still_due(self, period_start: datetime) -> bool:
        """Under the lock, before a retry writes: is there still a pending
        failure, and is it for the period the clock is in? A retry whose
        period has ended is dropped -- its period is over, and writing the
        current period is the quarterly cycle's job."""
        pending = self._pending_failure
        if pending is None:
            return False
        if _same_instant(pending.period_start, period_start):
            self._pending_failure = replace(pending, attempts=pending.attempts + 1)
            return True
        logger.warning(
            "Retry for period %s dropped: that period has ended",
            pending.period_start.strftime("%H:%M"),
        )
        self._end_pending_failure(report=True)
        return False

    def _on_apply_failure(
        self, target: PeriodTarget, trigger: ApplyTrigger, error: str
    ) -> None:
        """Record a failed write and arrange its retries (#952, #875).

        No period_apply banner while a retry is pending, only once they run
        out; a service call that used up its own attempts raises its own.
        """
        period = target.period_index
        pt = format_period(period)
        pending = self._pending_failure
        if pending is not None and _same_instant(
            pending.period_start, target.period_start
        ):
            self._pending_failure = replace(pending, error=error)
            if trigger is ApplyTrigger.RETRY and pending.attempts > len(
                self._PERIOD_RETRY_DELAYS_MIN
            ):
                self._pending_failure = None
                self._report_period_apply_failure(
                    f"Period {period} ({pt}): Failed to apply optimization "
                    f"after {pending.attempts} attempts",
                    error,
                )
            return

        # A pending failure for another period: that period is over and no
        # write for it succeeded.
        self._end_pending_failure(report=True)

        if not self._scheduler:
            logger.warning("Cannot schedule period retry — no scheduler available")
            self._report_period_apply_failure(
                f"Period {period} ({pt}): Could not apply "
                f"optimization to inverter, no retry available",
                error,
            )
            return

        from apscheduler.triggers.date import DateTrigger

        # In UTC: minutes added to a zoned time are wall-clock minutes, which
        # on the fall-back night land an hour off (#952 review).
        first_attempt_at = time_utils.now().astimezone(UTC)
        job_ids = []
        for n, delay_min in enumerate(self._PERIOD_RETRY_DELAYS_MIN, start=1):
            job_id = f"period_retry_{target.period_start:%Y%m%d%H%M}_{n}"
            self._scheduler.add_job(
                self._run_period_retry,
                DateTrigger(run_date=first_attempt_at + timedelta(minutes=delay_min)),
                id=job_id,
                misfire_grace_time=60,
            )
            job_ids.append(job_id)
        self._pending_failure = PendingFailure(
            period_start=target.period_start,
            period_index=target.period_index,
            first_attempt_at=first_attempt_at,
            attempts=1,
            error=error,
            job_ids=tuple(job_ids),
        )
        logger.info(
            "Period %d (%s) write failed; retries at +%s min",
            period,
            pt,
            "/+".join(str(d) for d in self._PERIOD_RETRY_DELAYS_MIN),
        )

    def _end_pending_failure(self, report: bool) -> None:
        """Clear the pending failure and remove its retry jobs that have not
        run. With `report`, show its banner -- unless a write for that period
        succeeded after all."""
        pending = self._pending_failure
        if pending is None:
            return
        self._pending_failure = None

        from apscheduler.jobstores.base import JobLookupError

        assert self._scheduler is not None  # a pending failure has jobs
        now = time_utils.now().astimezone(UTC)
        for job_id, delay_min in zip(
            pending.job_ids, self._PERIOD_RETRY_DELAYS_MIN, strict=True
        ):
            try:
                self._scheduler.remove_job(job_id)
            except JobLookupError:
                # A date job is removed once it has run; any other miss is a bug.
                if pending.first_attempt_at + timedelta(minutes=delay_min) > now:
                    raise

        applied = self._last_applied
        if report and not (
            applied is not None
            and _same_instant(applied.period_start, pending.period_start)
        ):
            period = pending.period_index
            self._report_period_apply_failure(
                f"Period {period} ({format_period(period)}): Could not apply "
                "optimization to inverter before the period ended",
                pending.error,
            )

    def _calculate_initial_cost_basis(self, current_period: int) -> float:
        """Calculate marginal cost of battery energy using historical data.

        This calculates the "value" of energy currently stored in the battery by
        tracking the actual costs paid to acquire that energy throughout the day.

        Algorithm:
        1. Initialize with pre-existing battery energy from first recorded period
           - Assign cycle_cost to this energy (unknown acquisition cost)
        2. Iterate through all completed periods before current_period
        3. For charging periods: Add grid costs and cycle costs to running total
           - Solar charging: Only cycle cost (solar is free)
           - Grid charging: Buy price + cycle cost
        4. For discharging periods: Remove proportional cost from running total
           - Use weighted average cost per kWh in battery
           - Maintains FIFO-like cost accounting
        5. Final result: running_total_cost / running_energy = marginal cost per kWh

        Example (using 0.5/kWh cycle cost, 2.5/kWh grid price):
            Start of day: Battery has 4.2 kWh at cycle_cost (0.5/kWh)
                       → running_cost = 2.10, running_energy = 4.2 kWh
            Period 8:  Charged 0.6 kWh from grid at 2.5/kWh + 0.5 cycle cost
                       → running_cost = 2.10 + 1.80 = 3.90
                       → running_energy = 4.8 kWh
                       → cost_basis = 3.90/4.8 = 0.81/kWh
            Period 15: Discharged 2 kWh
                       → avg_cost = 3.90/4.8 = 0.81/kWh
                       → running_cost = 2.28, running_energy = 2.8 kWh

        This ensures discharge decisions account for the actual acquisition cost
        of the energy, not just cycle wear.

        Args:
            current_period: Current period index (0-95)

        Returns:
            float: Marginal cost of battery energy per kWh
                  Falls back to cycle_cost_per_kwh if no historical data
        """
        # Get completed periods
        today_periods = self.historical_store.get_today_periods()
        completed_periods = [i for i, p in enumerate(today_periods) if p is not None]
        if not completed_periods:
            return self.battery_settings.cycle_cost_per_kwh

        # Initialize with pre-existing battery energy from the first recorded period.
        # This energy was already in the battery at the start of tracking (e.g., from
        # overnight). We assign it a cost basis of cycle_cost since we don't know its
        # original acquisition cost. Without this, the cost basis calculation ignores
        # pre-existing energy and produces inflated values when small amounts of
        # expensive energy are added to a battery that already has significant charge.
        first_period_idx = min(completed_periods)
        first_event = self.historical_store.get_period(first_period_idx)
        assert first_event is not None, "First period must exist"

        initial_soe = first_event.energy.battery_soe_start
        running_energy = initial_soe
        running_total_cost = initial_soe * self.battery_settings.cycle_cost_per_kwh

        for period in sorted(completed_periods):
            if period >= current_period:
                continue

            event = self.historical_store.get_period(period)
            if not event:
                continue

            # Handle charging using stored facts
            if event.energy.battery_charged > 0:
                # Read the split `EnergyData` already derived; never re-derive
                # it. This site used to compute its own
                # `min(battery_charged, solar_production)`, which ignores the
                # house load and so counts solar the home already consumed as
                # having charged the battery -- booking grid energy as free.
                # Measured over the fixture corpus before the fix: 31 of 419
                # charging periods disagreed, 36.16 kWh of grid charging
                # booked as solar across 10 of 36 fixtures, worst single
                # period 5.2 kWh (solar 5.8, home 5.2, charged 6.0 -- the
                # whole 5.8 kWh of solar counted to the battery while the home
                # was consuming 5.2 of it). The understated basis then fed
                # `optimize_battery_schedule(initial_cost_basis=...)`, making
                # stored energy look cheaper to discharge than it was.
                #
                # During DELIBERATE grid charging (`battery_first`, #536) this
                # split is the wrong way round. `EnergyData` allocates solar to
                # the home first, which is right for load_first surplus
                # charging, but in battery_first the PV is DC-coupled straight
                # to the battery and the house runs off the grid -- so solar
                # that really did charge the battery would get booked to the
                # home, and the battery's charge booked entirely to the grid.
                # The retired formula (min(charged, solar), remainder to grid)
                # is the accurate one in that regime, so use it there instead
                # of the home-first split -- confined to this cost-basis site,
                # per the intent already recorded on the period; EnergyData's
                # split (and the intent classifier that reads it) is unchanged.
                #
                # Keyed on strategic_intent (the DP's plan), not observed_intent
                # (inferred from flows): observed_intent is itself derived via
                # `infer_intent_from_flows`, which decides GRID_CHARGING purely
                # from `grid_to_battery > 0.01` on this same home-first split --
                # so it cannot independently resolve the plan-vs-execution
                # question and would not detect a genuine divergence either.
                # strategic_intent is what the issue's own measurement (#536)
                # was computed against, and what actually commanded the
                # inverter's topology for the period.
                if event.decision.strategic_intent == "GRID_CHARGING":
                    solar_to_battery = min(
                        event.energy.solar_production, event.energy.battery_charged
                    )
                    grid_to_battery = min(
                        max(0.0, event.energy.battery_charged - solar_to_battery),
                        event.energy.grid_imported,
                    )
                else:
                    solar_to_battery = event.energy.solar_to_battery
                    grid_to_battery = event.energy.grid_to_battery

                # Calculate costs using same logic as everywhere else
                solar_cost = solar_to_battery * self.battery_settings.cycle_cost_per_kwh
                grid_cost = grid_to_battery * (
                    event.economic.buy_price + self.battery_settings.cycle_cost_per_kwh
                )

                # On exact (planned/simulated) data the two attributed flows
                # sum to battery_charged exactly. On measured data
                # `grid_to_battery` is capped by the grid counter's own
                # reading (`EnergyData`'s non-invention rule), so the two can
                # sum to LESS than what the battery recorded taking in.
                #
                # That remainder is priced at the GRID price, not at cycle
                # cost. A battery charges from solar or from the grid; there is
                # no third source. If `solar_to_battery` cannot account for the
                # energy then the grid supplied it and the grid *counter*
                # under-read, so what it cost is what grid energy costs.
                #
                # Pricing it at cycle cost instead (an earlier revision of this
                # fix) is strictly worse than the formula being replaced here:
                # the retired split assigned every kWh above solar to the grid
                # at buy price, so on a period with an under-reading counter
                # that "fix" priced the energy CHEAPER than the bug did --
                # understating the basis, which is the exact failure Task 4
                # exists to close. Degenerately, a reset grid counter during
                # grid charging would have booked the whole charge as nearly
                # free. Caught in review on this repo's own evidence bundle,
                # `historical_2026_07_18_charge_attribution.json` period 39.
                #
                # Second known asymmetry: this can only push the basis UP.
                # A grid counter that under-reads leaves a positive remainder
                # priced here at buy price, while one that over-reads is
                # absorbed into `grid_to_home` upstream and leaves nothing, so
                # rounding never nets out. Measured on that bundle the bias is
                # +0.003 SEK/kWh (0.9844 -> 0.9875) over a day, but it scales
                # with charging periods and with buy price. Accepted because
                # the direction is the safe one -- an overstated basis makes
                # the DP more reluctant to discharge, never less -- and because
                # the retired formula priced the same energy at buy price too,
                # uncapped, so this is not a regression against it.
                unattributed = max(
                    0.0,
                    event.energy.battery_charged - solar_to_battery - grid_to_battery,
                )
                unattributed_cost = unattributed * (
                    event.economic.buy_price + self.battery_settings.cycle_cost_per_kwh
                )

                new_energy_cost = solar_cost + grid_cost + unattributed_cost
                running_total_cost += new_energy_cost
                running_energy += event.energy.battery_charged

            # Handle discharging
            if event.energy.battery_discharged > 0:
                if running_energy > 0:
                    # Calculate proportional cost to remove (weighted average cost)
                    avg_cost_per_kwh = running_total_cost / running_energy
                    discharged_cost = (
                        min(event.energy.battery_discharged, running_energy)
                        * avg_cost_per_kwh
                    )

                    # Remove proportional cost and energy
                    running_total_cost = max(0, running_total_cost - discharged_cost)
                    running_energy = max(
                        0, running_energy - event.energy.battery_discharged
                    )

                    if running_energy <= 0.1:
                        running_total_cost = 0.0
                        running_energy = 0.0

        if running_energy > 0.1:
            cost_basis = running_total_cost / running_energy
            return cost_basis

        return self.battery_settings.cycle_cost_per_kwh

    def _get_current_time_info(self) -> tuple[int, int, Any]:
        """Get current time information."""
        now = time_utils.now()
        return now.hour, now.minute, now.date()

    def _determine_historical_end_hour(
        self, current_hour: int, current_minute: int
    ) -> int:
        """Determine end hour for historical data collection."""
        if current_minute < 5:
            return current_hour - 1 if current_hour > 0 else 0
        return current_hour

    # A problem raises a banner only if a check still finds it this long after
    # it first appeared. Measured in time, not checks: startup's check and the
    # next 5-minute tick can land seconds apart while integrations load (#875).
    # The env override exists only so the E2E stack need not wait 3 minutes.
    HEALTH_BANNER_MIN_FAILURE_AGE: ClassVar[timedelta] = timedelta(
        seconds=int(os.environ.get("BESS_HEALTH_BANNER_MIN_FAILURE_AGE_SECONDS", "180"))
    )

    def _run_health_check(self) -> dict[str, Any]:
        """Run system health check."""
        failing_since_before = dict(self._health_failing_since)
        try:
            previous_results = getattr(self, "_cached_health_results", None)

            logger.info("Running system health check...")
            health_results = run_system_health_checks(self)

            # Cache results for dashboard (avoid re-running on every page load)
            self._cached_health_results = health_results

            previously_sustained = self.get_sustained_health_failures()
            self._track_failing_components(
                {
                    component["name"]
                    for component in health_results["checks"]
                    if component["status"] in ("ERROR", "WARNING")
                }
            )
            self._update_health_recoveries(
                previous_results, health_results, previously_sustained
            )

            logger.info("System Health Check Results:")
            logger.info("=" * 40)

            for component in health_results["checks"]:
                status_indicator = (
                    "✓"
                    if component["status"] == "OK"
                    else ("✗" if component["status"] == "ERROR" else "!")
                )
                required_indicator = (
                    "[REQUIRED]" if component.get("required", False) else "[OPTIONAL]"
                )

                logger.info(
                    f"{status_indicator} {required_indicator} {component['name']}: {component['status']}"
                )

                if component["status"] != "OK":
                    logger.info("-" * 40)
                    for check in component["checks"]:
                        if check["status"] != "OK":
                            # Two shapes are in live use across check_health()
                            # implementations: name/entity_id/error (price_manager,
                            # sensor_collector) and component/message (SPH/Huawei/
                            # Solis controllers). Assuming the first crashed here
                            # with KeyError('name') whenever a controller used the
                            # second, and the outer except discarded the real
                            # per-component result (#627). Detect the shape
                            # explicitly and raise on neither, per rules.md's
                            # ban on silent fallback.
                            if "name" in check:
                                label = check["name"]
                                detail = check.get("error") or "No specific error"
                            elif "component" in check:
                                label = check["component"]
                                detail = check.get("message") or "No specific error"
                            else:
                                raise ValueError(
                                    f"Unrecognized health-check shape: {check!r}"
                                )
                            entity_str = (
                                f" ({check['entity_id']})"
                                if check.get("entity_id")
                                else ""
                            )
                            logger.info(
                                f"  - {label}{entity_str}: {check['status']} - {detail}"
                            )
                    logger.info("-" * 40)

            logger.info("=" * 40)

            # Check for critical failures but don't abort startup - allow graceful degradation
            critical_failures = []
            for component in health_results["checks"]:
                if component.get("required", False) and component["status"] == "ERROR":
                    critical_failures.append(component["name"])

            if critical_failures:
                logger.error(
                    f"⚠️ SYSTEM DEGRADED: required components failing: {', '.join(critical_failures)}"
                )
                logger.error(
                    "⚠️ System will start in degraded mode. Some functionality may not work correctly."
                )
                # Deliberately does not tell the user to fix their configuration:
                # a required component also fails when an upstream source is
                # temporarily unavailable, and blaming the config sent a user
                # hunting a Nordpool misconfiguration that did not exist (#583).
                logger.error("⚠️ See the Health page for which check failed and why.")
                # Store critical failures for UI to display
                self._critical_sensor_failures = critical_failures
            else:
                logger.info(
                    "✓ All required sensors are functional - system fully operational"
                )
                self._critical_sensor_failures = []
            return health_results

        except Exception as e:
            logger.error(f"Health check failed: {e}")
            # Don't crash the system, allow degraded mode operation
            self._critical_sensor_failures = ["System Health Check"]
            # A crashed run says nothing about the components it never
            # finished checking, so their failure history stands.
            self._health_failing_since = failing_since_before
            self._track_failing_components(
                set(failing_since_before) | {"System Health Check"}
            )
            return {"status": "ERROR", "checks": []}

    def _track_failing_components(self, failing: set[str]) -> None:
        """Record when each failing component started failing; a pass resets it."""
        now = time_utils.now()
        self._health_failing_since = {
            name: self._health_failing_since.get(name, now) for name in failing
        }
        self._sustained_health_failures = {
            name
            for name, since in self._health_failing_since.items()
            if now - since >= self.HEALTH_BANNER_MIN_FAILURE_AGE
        }

    def get_sustained_health_failures(self) -> set[str]:
        """Components that have failed long enough to raise a banner."""
        return self._sustained_health_failures.copy()

    def _update_health_recoveries(
        self,
        previous_results: dict[str, Any] | None,
        new_results: dict[str, Any],
        previously_sustained: set[str],
    ) -> None:
        """Detect device-level ERROR/WARNING -> OK transitions and record them.

        A single underlying device outage fails several health components at
        once, so recoveries are tracked per device, not per component: one
        recovery line per recovered device, naming the components that
        recovered. A device any of whose components still fails clears any
        stale pending recovery for itself — the live banner already covers
        that device.

        Only failures sustained long enough to have raised a banner count on
        either side: a blip neither earns a recovery note nor clears one.
        """
        if not previous_results:
            return

        # Health checks (the caller of this method) already dereference
        # self._controller, so it is never None here.
        assert self._controller is not None
        try:
            entity_to_device, device_names = self._controller.get_device_maps()
        except SystemConfigurationError as e:
            logger.warning(
                "HA device registry unavailable, grouping recoveries by "
                "component name: %s",
                e,
            )
            entity_to_device, device_names = {}, {}

        previous_components_by_name = {
            component["name"]: component
            for component in previous_results.get("checks", [])
        }

        def _device_of(component: dict) -> str:
            return resolve_component_device(component, entity_to_device, device_names)

        # Devices with a component still failing: their live banner lines
        # supersede any pending "recovered" note, which must not linger.
        sustained = self.get_sustained_health_failures()
        failing_devices = {
            _device_of(component)
            for component in new_results.get("checks", [])
            if component.get("status") in ("ERROR", "WARNING")
            and component["name"] in sustained
        }
        for device in failing_devices:
            self._health_recovery_tracker.clear_for_component(device)

        # Components that recovered. Resolve the device from the PREVIOUS
        # component, which still carries the failing entity_ids — the new OK
        # component may have empty checks.
        recovered_by_device: dict[str, list[dict]] = {}
        for component in new_results.get("checks", []):
            previous_component = previous_components_by_name.get(component["name"])
            previous_status = (
                previous_component["status"] if previous_component else None
            )
            if (
                previous_component is not None
                and previous_status in ("ERROR", "WARNING")
                and component["status"] == "OK"
                and component["name"] in previously_sustained
            ):
                device = _device_of(previous_component)
                recovered_by_device.setdefault(device, []).append(component)

        for device, components in recovered_by_device.items():
            if device in failing_devices:
                continue
            previous_statuses = [
                previous_components_by_name[c["name"]]["status"] for c in components
            ]
            worst = "ERROR" if "ERROR" in previous_statuses else "WARNING"
            self._health_recovery_tracker.record_recovery(
                component=device,
                previous_status=worst,
                detail=", ".join(c["name"] for c in components),
            )

    def get_health_recoveries(self) -> list[HealthRecovery]:
        """Get all pending (unacknowledged) health-check recoveries."""
        return self._health_recovery_tracker.get_recoveries()

    def acknowledge_health_recoveries(self) -> int:
        """Acknowledge (clear) all pending health-check recoveries."""
        return self._health_recovery_tracker.acknowledge_all()

    def refresh_health_check(self) -> dict[str, Any]:
        """Re-run the health check and update cached results/critical failures.

        Public entry point for callers outside this class (the periodic
        scheduler, a manual "recheck" endpoint) so the dashboard banner can
        reflect current sensor state instead of only what was true at
        startup or the last settings save.

        Also retries the initial schedule build if none exists yet and all
        required sensors are now healthy. This covers a startup schedule
        build that failed while sensors were still unavailable (e.g. a
        restart racing a transient HA outage) — without it, the dashboard
        stays on "initializing" until the next quarterly cron tick even
        though this health check now reports the system healthy. This must
        NOT live in ``_run_health_check`` itself: ``start()`` calls that
        method before the inverter hardware read that seeds each
        controller's write-skip guards, so a retry there fires the
        process's first schedule build — and therefore its first hardware
        write — before those guards are seeded, forcing unconditional VPP
        register writes on every restart (#399).

        The retry is skipped while a schedule update is running: that update
        is already the build being retried.
        """
        health_results = self._run_health_check()
        if not self._critical_sensor_failures and self._current_schedule is None:
            # An update already running is that build. Waiting for it would
            # block the caller -- API handlers on the event loop -- for a whole
            # optimization, and then build the schedule a second time.
            if not self._schedule_update_lock.acquire(blocking=False):
                logger.info(
                    "No schedule exists yet, but a schedule update is already "
                    "building one — not retrying it"
                )
                return health_results
            try:
                logger.info(
                    "No schedule exists yet and all required sensors are "
                    "healthy — retrying the initial schedule build"
                )
                now = time_utils.now()
                current_period = time_utils.timestamp_to_period_index(now)
                self._update_battery_schedule(current_period, prepare_next_day=False)
            finally:
                self._schedule_update_lock.release()
        return health_results

    def has_critical_sensor_failures(self) -> bool:
        """Check if the system has critical sensor failures (degraded mode)."""
        return len(self._critical_sensor_failures) > 0

    def get_critical_sensor_failures(self) -> list[str]:
        """Get list of critical components with sensor failures."""
        return self._critical_sensor_failures.copy()

    def get_cached_health_results(self) -> dict[str, Any] | None:
        """Get cached health check results from startup (avoids re-running expensive checks)."""
        return getattr(self, "_cached_health_results", None)

    def get_runtime_failures(self) -> list:
        """Get all active (non-dismissed) runtime API failures.

        Returns:
            List of RuntimeFailure objects sorted by timestamp (newest first)
        """
        return self._runtime_failure_tracker.get_active_failures()

    def dismiss_runtime_failure(self, failure_id: str) -> None:
        """Dismiss a specific runtime failure notification.

        Args:
            failure_id: UUID of the failure to dismiss

        Raises:
            ValueError: If failure ID not found
        """
        self._runtime_failure_tracker.dismiss_failure(failure_id)

    def dismiss_all_runtime_failures(self) -> int:
        """Dismiss all active runtime failures.

        Returns:
            Number of failures dismissed
        """
        return self._runtime_failure_tracker.dismiss_all()

    def record_scheduler_misfire(self, job_id: str, scheduled_run_time) -> None:
        """Record a scheduler job whose fire time was missed (dropped, not run).

        APScheduler's default coalesce behavior silently drops a misfired run
        with no log line (issue #403) — this makes it visible via the same
        runtime-failure banner used for hardware-write failures.
        """
        run_time_str = scheduled_run_time.strftime("%H:%M")
        self._runtime_failure_tracker.record_failure(
            category="scheduler_misfire",
            operation=(
                f"Scheduled job '{job_id}' missed its {run_time_str} run "
                f"(previous run still busy) and was dropped"
            ),
            error=Exception(f"Job '{job_id}' misfire at {run_time_str}"),
        )

    def dismiss_historical_data_warning(self, missing_hours: list[int]) -> None:
        """Dismiss the historical-data-incomplete warning for today.

        Args:
            missing_hours: The missing hours the warning currently covers
        """
        today = time_utils.now().date().isoformat()
        self._dismissed_historical_warning_signature = (
            today,
            tuple(sorted(missing_hours)),
        )

    def is_historical_data_warning_dismissed(self, missing_hours: list[int]) -> bool:
        """Check if the historical-data-incomplete warning was dismissed.

        The dismissal only applies to the exact day and set of missing
        hours it was recorded for; a new gap re-surfaces the warning.
        """
        if self._dismissed_historical_warning_signature is None:
            return False
        today = time_utils.now().date().isoformat()
        return self._dismissed_historical_warning_signature == (
            today,
            tuple(sorted(missing_hours)),
        )

    def _get_today_price_data(self) -> list[float]:
        """Get today's price data for reports and views."""
        try:
            today_prices = self._price_manager.get_today_prices()
            return [p["buyPrice"] for p in today_prices]
        except Exception as e:
            logger.warning(f"Failed to get today's price data: {e}")
            return [1.0] * 24

    @property
    def price_manager(self) -> PriceManager:
        """Getter for price_manager to ensure API compatibility."""
        return self._price_manager

    @property
    def power_down_session_outcomes(self) -> list[PowerDownSessionOutcome]:
        """Today's recorded Power Down session outcomes, most-recent-appended last."""
        return list(self._power_down_session_outcomes)

    def refresh_prices(self) -> None:
        """Refresh the electricity-price cache off the optimizer's critical path.

        Public wrapper for the dedicated price-refresh scheduler job (app.py).
        The quarterly optimizer reads the cache only and never fetches on the
        scheduler thread (#709).
        """
        self._price_manager.refresh_cache()

    def analyze_performance(
        self, anchor: date | None, period: PeriodKind
    ) -> PerformanceAnalysis:
        """How close BESS came to perfect hindsight over a week or month.

        Reads persisted history only. With no anchor, completed periods are
        tried newest first until one has enough observations to compare.
        Every period is modelled with the settings BESS runs with now, so the
        result is an estimate and says so.
        """
        # Snapshots: settings saved while the analysis runs update the live
        # objects in place, and must change neither this analysis nor the
        # cache key it is stored under.
        # replace() re-derives the reserve and ceiling from the copied
        # capacity and SOC limits, so a snapshot taken mid-save is consistent.
        model = HindsightModel(
            replace(self.battery_settings),
            copy.deepcopy(self.home_settings),
            self.platform_capabilities,
        )
        flows = set(
            self.sensor_collector.energy_flow_calculator.sensor_to_flow_map.values()
        )
        source = (
            "the lifetime battery charge/discharge meters"
            if {"battery_charged", "battery_discharged"} <= flows
            else "BESS power-based battery history"
        )
        candidates = (
            [anchor]
            if anchor is not None
            # Undated: only the newest few completed periods, so a long run of
            # unusable history costs a bounded number of analyses.
            else available_periods(self.daily_view_store, period=period)[
                : self.PERFORMANCE_UNDATED_CANDIDATES
            ]
            # No completed period saved yet: the one before the current week
            # or month, which then reports that it has no observations.
            or [period_days(time_utils.today(), period)[0] - timedelta(days=1)]
        )
        first: PerformanceAnalysis | None = None
        for candidate in candidates:
            analysis = self._cached_performance(candidate, period, model, source)
            if analysis.comparison is not None:
                return analysis
            first = first or analysis
        assert first is not None
        return first

    def _cached_performance(
        self, anchor: date, period: PeriodKind, model: HindsightModel, source: str
    ) -> PerformanceAnalysis:
        """One period's analysis, reused until its history or settings change.

        A period in progress also changes as quarters elapse, so its key
        carries the current quarter; a completed period's key changes only
        with its day files and the next day's opening row, whose SOC can
        close it. Concurrent requests for one key compute it once.
        """
        days = period_days(anchor, period)
        following = days[-1] + timedelta(days=1)
        now = time_utils.now()
        key = (
            period,
            days[0],
            repr(model),
            source,
            self.daily_view_store.fingerprint(days),
            # Of the following day only its opening row, which can set the
            # closing level; its later quarters do not affect this period.
            opening_row_marker(self.daily_view_store, following),
            (
                # From this one clock reading: a second one, after midnight,
                # would put `now` on yesterday.
                (
                    now.date(),
                    int(
                        (
                            now.timestamp()
                            - time_utils.period_start(now.date(), 0).timestamp()
                        )
                        // (time_utils.INTERVAL_MINUTES * 60)
                    ),
                )
                if following > now.date()
                else None
            ),
        )
        with self._performance_cache_lock:
            analysis = self._performance_cache.pop(key, None)
            if analysis is not None:
                # Least recently used first: every hit re-inserts its key.
                self._performance_cache[key] = analysis
                return self._with_available_periods(analysis, period)
            pending = self._performance_pending.get(key)
            if pending is not None:
                computing = False
            else:
                computing = True
                pending = self._performance_pending[key] = Future()
        if not computing:
            return self._with_available_periods(pending.result(), period)
        # The analysis runs outside the lock, so other periods stay servable.
        try:
            analysis = analyze_period(
                self.daily_view_store,
                anchor,
                model,
                period=period,
                battery_history_source=source,
            )
        except BaseException as e:
            with self._performance_cache_lock:
                del self._performance_pending[key]
            pending.set_exception(e)
            raise
        with self._performance_cache_lock:
            del self._performance_pending[key]
            while len(self._performance_cache) >= self.PERFORMANCE_CACHE_SIZE:
                self._performance_cache.pop(next(iter(self._performance_cache)))
            self._performance_cache[key] = analysis
        pending.set_result(analysis)
        return self._with_available_periods(analysis, period)

    def _with_available_periods(
        self, analysis: PerformanceAnalysis, period: PeriodKind
    ) -> PerformanceAnalysis:
        """The analysis listing the periods a user can pick now.

        They change with every saved day, which the key of an older period
        does not see.
        """
        return replace(
            analysis,
            available_periods=[
                d.isoformat()
                for d in available_periods(
                    self.daily_view_store, include_current=True, period=period
                )
            ],
        )

    def get_current_daily_view(self, current_period: int | None = None) -> DailyView:
        """Get daily view for specified or current period.

        The period index determines the split between actual (before) and predicted (after) data.

        Args:
            current_period: Today's period index to get daily view for. If None, uses current system time.
                           Determines which periods are marked as actual vs predicted.

        Returns:
            DailyView: Complete daily view with quarterly periods combining actual and predicted data

        Raises:
            SystemConfigurationError: If current_period is not one of today's periods
        """
        # Calculate current period from current time if not provided
        now = time_utils.now()
        if current_period is None:
            current_period = time_utils.timestamp_to_period_index(now)
        else:
            # Validate period range
            last_period = get_period_count(now.date()) - 1
            if not 0 <= current_period <= last_period:
                raise SystemConfigurationError(
                    message=f"current_period must be 0-{last_period}, got {current_period}"
                )

        # Build daily view with current period, then attach today's Power
        # Down session outcomes -- see _capture_prediction_snapshot.
        return replace(
            self.daily_view_builder.build_daily_view(
                current_period, self.export_curtailment_active
            ),
            power_down_sessions=self._power_down_session_outcomes,
        )

    def _persist_today_view(self) -> None:
        """Best-effort snapshot of today's merged view to disk.

        Write-through cache for HistoricalDataStore: called on every tick
        that may have recorded new actuals, so a mid-day restart can seed
        from disk instead of relying solely on the recorder backfill. No-op
        until the first schedule of the day exists (build_daily_view raises
        ValueError otherwise) — this mirrors the is_first_run skip that used
        to gate the old 23:55-only save call.

        Never lets a disk-related failure propagate: this is called from
        _update_energy_data on every tick, and an uncaught exception here
        would abort that tick's optimization and hardware write.
        """
        # Skip during BESS_HISTORICAL_SEED_FILE replay (see _load_historical_seed):
        # persisting replayed fixture data to /data/daily_views would corrupt
        # real disk state for a test/E2E run.
        if os.environ.get("BESS_HISTORICAL_SEED_FILE", ""):
            return
        if self.schedule_store.get_latest_schedule() is None:
            return
        try:
            view = self.get_current_daily_view()
            self.daily_view_store.save_day(
                replace(
                    view,
                    # Only a predicted closing quarter carries the day's
                    # price; a missing placeholder has none to finalize with.
                    finalization_pending=bool(
                        view.periods and view.periods[-1].data_source == "predicted"
                    ),
                )
            )
        except Exception as e:
            logger.warning("Failed to persist today's view: %s", e)

    def adjust_charging_power(self) -> None:
        """Adjust charging power based on house consumption.

        Platforms that use atomic schedule writes (SPH, SolaX) have no
        per-period charge rate register — skip entirely.
        """
        if not self.is_configured:
            return
        if not self._supports_charge_rate_control:
            return
        # is_configured already guarantees this; assert narrows it for the type
        # checker (the property can't narrow the attribute).
        assert self._inverter_controller is not None

        try:
            # Keyed by time, like the period write: after 23:55 the controller's
            # arrays hold tomorrow's plan (#952).
            period_data = self.schedule_store.get_period_data_at(
                time_utils.current_period_start()
            )
            if period_data is None:
                # The reconcile reports the missing plan; nothing to adjust to.
                logger.warning("Charging power not adjusted: no plan for this period")
                return
            rates = commanded_rates(
                period_data,
                self._forced_command(period_data),
                self._inverter_controller,
            )
            charge_rate = rates.charge_rate

            if self._power_monitor:
                self._power_monitor.update_target_charging_power(charge_rate)
                self._power_monitor.adjust_battery_charging(
                    grid_charging=rates.grid_charge
                )
            else:
                # Power monitor disabled — write charge rate directly so the
                # inverter register is not left at a stale value (e.g. 0% from a
                # preceding LOAD_SUPPORT or BATTERY_EXPORT period). Deduped so an
                # unchanged rate isn't re-sent to the Growatt cloud every tick —
                # a surplus write that appears to contribute to intermittent
                # write rejections (#741).
                self._inverter_controller.write_charge_rate_if_changed(
                    self.controller, int(charge_rate)
                )

        except (
            AttributeError,
            ValueError,
            KeyError,
            requests.RequestException,
        ) as e:
            # RequestException: the charge-rate write goes through
            # _service_call_with_retry, which re-raises once its retries are
            # exhausted. A transient HA failure skips this tick rather than escaping to
            # APScheduler; the inverter keeps its current rate (issue #643).
            logger.error("Failed to adjust charging power: %s", str(e))

    def get_settings(self):
        """Get settings - return dataclasses directly for API layer conversion."""
        return {
            "battery": self.battery_settings,
            "home": self.home_settings,
            "price": self.price_settings,
        }

    def update_settings(self, settings: dict[str, Any]) -> None:
        """Update settings - preserves original interface."""
        try:
            if "battery" in settings:
                self.battery_settings.update(**settings["battery"])
                # InverterController snapshots these at construction time
                # (see InverterController.__init__) for its discharge/charge
                # rate-percent math -- refresh them so a live settings change
                # doesn't leave the % calc using the old value (#398).
                if self._inverter_controller is not None:
                    self._inverter_controller.max_charge_power_kw = (
                        self.battery_settings.max_charge_power_kw
                    )
                    self._inverter_controller.max_discharge_power_kw = (
                        self.battery_settings.max_discharge_power_kw
                    )

            if "home" in settings:
                prev_strategy = self.home_settings.consumption_strategy
                self.home_settings.update(**settings["home"])
                # Toggling fuse protection takes effect without a restart.
                self._sync_power_monitor()
                # Refresh the prediction cache immediately when the consumption
                # strategy changes so the next optimization uses the new source.
                if self.home_settings.consumption_strategy != prev_strategy:
                    self._consumption_predictions = None

            if "price" in settings:
                self.price_settings.update(**settings["price"])
                self._price_manager.markup_rate = self.price_settings.markup_rate
                self._price_manager.vat_multiplier = self.price_settings.vat_multiplier
                self._price_manager.additional_costs = (
                    self.price_settings.additional_costs
                )
                self._price_manager.tax_reduction = self.price_settings.tax_reduction
                self._price_manager.area = self.price_settings.area
                self._price_manager.spot_multiplier = (
                    self.price_settings.spot_multiplier
                )
                self._price_manager.export_spot_multiplier = (
                    self.price_settings.export_spot_multiplier
                )
                self._price_manager.grid_tariff_hourly = list(
                    self.price_settings.grid_tariff_hourly
                )
                self._price_manager.grid_tariff_summer_hourly = list(
                    self.price_settings.grid_tariff_summer_hourly
                )
                self._price_manager.clear_cache()

            if "energy_provider" in settings:
                self._energy_provider_config = settings["energy_provider"]
                new_source = self._create_price_source(self._controller)
                self._price_manager.price_source = new_source
                self._price_manager.free_import_price = (
                    self._configured_free_import_price()
                )
                self._price_manager.clear_cache()

            logger.info("Settings updated successfully")

        except Exception as e:
            logger.error(f"Failed to update settings: {e}")
            raise SystemConfigurationError(message=f"Invalid settings: {e}") from e

    def _log_battery_system_config(self) -> None:
        """Log the current battery configuration - reproduces original functionality."""
        try:
            # Use already-fetched predictions — avoids triggering a heavy pipeline
            # (recorder query or ML inference) just for a log message
            assert self._consumption_predictions is not None
            predictions_consumption = self._consumption_predictions

            # Get current SOC
            if self._controller:
                current_soc = self.controller.get_battery_soc()
            else:
                current_soc = self.battery_settings.min_soc

            min_consumption = min(predictions_consumption)
            max_consumption = max(predictions_consumption)
            avg_consumption = sum(predictions_consumption) / 24

            config_str = f"""
    ╔═════════════════════════════════════════════════════╗
    ║          Battery Schedule Prediction Data           ║
    ╠══════════════════════════════════╦══════════════════╣
    ║ Parameter                        ║ Value            ║
    ╠══════════════════════════════════╬══════════════════╣
    ║ Total Capacity                   ║ {self.battery_settings.total_capacity:>12.1f} kWh ║
    ║ Reserved Capacity                ║ {self.battery_settings.total_capacity * (self.battery_settings.min_soc / 100):>12.1f} kWh ║
    ║ Usable Capacity                  ║ {self.battery_settings.total_capacity * (1 - self.battery_settings.min_soc / 100):>12.1f} kWh ║
    ║ Max Charge/Discharge Power       ║ {self.battery_settings.max_discharge_power_kw:>12.1f} kW  ║
    ║ Charge Cycle Cost                ║ {self.battery_settings.cycle_cost_per_kwh:>12.2f} {self.home_settings.currency:>3s} ║
    ╠══════════════════════════════════╬══════════════════╣
    ║ Initial SOE                      ║ {self.battery_settings.total_capacity * (current_soc / 100):>12.1f} kWh ║
    ║ Charging Power Rate              ║ {self.battery_settings.charging_power_rate:>12.1f} %   ║
    ║ Charging Power                   ║ {(self.battery_settings.charging_power_rate / 100) * self.battery_settings.max_charge_power_kw:>12.1f} kW  ║
    ║ Min Hourly Consumption           ║ {min_consumption:>12.1f} kWh ║
    ║ Max Hourly Consumption           ║ {max_consumption:>12.1f} kWh ║
    ║ Avg Hourly Consumption           ║ {avg_consumption:>12.1f} kWh ║
    ╚══════════════════════════════════╩══════════════════╝"""
            logger.info(config_str)

        except Exception as e:
            logger.error(f"Failed to log battery system config: {e}")

    def _log_energy_balance(self) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Generate energy balance from historical store with quarterly detail.

        Logs all completed quarter-hour periods with HH:MM formatting.
        No aggregation - shows full 15-minute resolution data.

        Returns:
            tuple: (period_data, totals) where period_data contains all completed periods
        """
        # Get all completed periods
        today_periods = self.historical_store.get_today_periods()
        completed_periods = [i for i, p in enumerate(today_periods) if p is not None]

        if not completed_periods:
            logger.info("No completed periods for energy balance")
            return [], {}

        period_data = []
        totals = {
            "total_solar": 0.0,
            "total_consumption": 0.0,
            "total_grid_import": 0.0,
            "total_grid_export": 0.0,
            "total_battery_charged": 0.0,
            "total_battery_discharged": 0.0,
            "battery_net_change": 0.0,
            "periods_recorded": len(completed_periods),
        }

        # Log each quarter-hour period with HH:MM formatting
        for period in sorted(completed_periods):
            period_info = self.historical_store.get_period(period)
            if period_info:
                period_item = {
                    "period": period,
                    "time": format_period(period),  # Shows as "14:45"
                    "solar_production": period_info.energy.solar_production,
                    "home_consumption": period_info.energy.home_consumption,
                    "grid_import": period_info.energy.grid_imported,
                    "grid_export": period_info.energy.grid_exported,
                    "battery_charged": period_info.energy.battery_charged,
                    "battery_discharged": period_info.energy.battery_discharged,
                    "solar_to_battery": period_info.energy.solar_to_battery,
                    "grid_to_battery": period_info.energy.grid_to_battery,
                    "battery_soe_end": period_info.energy.battery_soe_end,
                    "battery_net_change": (
                        period_info.energy.battery_charged
                        - period_info.energy.battery_discharged
                    ),
                }

                totals["total_solar"] += period_info.energy.solar_production
                totals["total_consumption"] += period_info.energy.home_consumption
                totals["total_grid_import"] += period_info.energy.grid_imported
                totals["total_grid_export"] += period_info.energy.grid_exported
                totals["total_battery_charged"] += period_info.energy.battery_charged
                totals[
                    "total_battery_discharged"
                ] += period_info.energy.battery_discharged

                period_data.append(period_item)

        totals["battery_net_change"] = (
            totals["total_battery_charged"] - totals["total_battery_discharged"]
        )

        # Format and log energy balance table
        self._format_and_log_energy_balance(period_data, totals)

        return period_data, totals

    def _format_and_log_energy_balance(
        self, period_data: list[dict[str, Any]], totals: dict[str, Any]
    ) -> None:
        """Format and log energy balance table with quarterly period detail.

        Args:
            period_data: List of period dictionaries with 'period', 'time', and energy fields
            totals: Dictionary of total energy values
        """
        if not period_data:
            logger.info("No energy data to display")
            return

        now = time_utils.now()
        current_period = time_utils.timestamp_to_period_index(now)

        # Create table header
        lines = [
            "\n╔════════════════════════════════════════════════════════════════════════════════════════════════════════╗",
            "║                                    Energy Balance Report (15-min periods)                              ║",
            "╠════════╦══════════════════════════╦══════════════════════════╦══════════════════════════════════╦══════╣",
            "║        ║       Energy Input       ║       Energy Output      ║           Battery Flows          ║      ║",
            "║  Time  ╠════════╦════════╦════════╬════════╦════════╦════════╬════════╦════════╦════════╦═══════╣ SOC  ║",
            "║        ║ Solar  ║ Grid   ║ Total  ║ Home   ║ Export ║ Aux.   ║ Charge ║Dischrge║Solar->B║ Grid  ║ (%)  ║",
            "╠════════╬════════╬════════╬════════╬════════╬════════╬════════╬════════╬════════╬════════╬═══════╬══════╣",
        ]

        # Add period data rows
        for data in period_data:
            energy_in = data["grid_import"] + data["solar_production"]

            # The split `EnergyData` derived, not a second estimate of it.
            # This column used to re-derive `min(battery_charged,
            # solar_production)`, which ignores the house load and so showed
            # grid charging as solar -- the same defect the cost basis
            # carried, displayed to the user.
            solar_to_battery = data["solar_to_battery"]
            grid_to_battery = data["grid_to_battery"]

            # Mark predictions with ★ (periods >= current_period)
            indicator = "★" if data["period"] >= current_period else " "

            # Convert SOE (kWh) to SOC (%) for display
            battery_soc_end = (
                data["battery_soe_end"] / self.battery_settings.total_capacity
            ) * 100.0

            row = (
                f"║ {data['time']}{indicator} "
                f"║ {data['solar_production']:>5.2f}  "
                f"║ {data['grid_import']:>5.2f}  "
                f"║ {energy_in:>6.2f} "
                f"║ {data['home_consumption']:>5.2f}  "
                f"║ {data['grid_export']:>5.2f}  "
                f"║ {0.0:>5.2f}  "  # Aux load
                f"║ {data['battery_charged']:>5.2f}  "
                f"║ {data['battery_discharged']:>5.2f}  "
                f"║ {solar_to_battery:>5.2f}  "
                f"║ {grid_to_battery:>5.2f} "
                f"║ {battery_soc_end:>4.0f} ║"
            )
            lines.append(row)

        # Add totals and close table
        lines.extend(
            [
                "╠════════╬════════╬════════╬════════╬════════╬════════╬════════╬════════╬════════╬════════╬═══════╬══════╣",
                f"║ TOTAL  ║ {totals['total_solar']:>5.1f}  ║ {totals['total_grid_import']:>5.1f}  ║ {totals['total_solar'] + totals['total_grid_import']:>6.1f} "
                f"║ {totals['total_consumption']:>5.1f}  ║ {totals['total_grid_export']:>5.1f}  ║ {0.0:>5.1f}  "
                f"║ {totals['total_battery_charged']:>5.1f}  ║ {totals['total_battery_discharged']:>5.1f}  ║ {0.0:>5.1f}  ║ {0.0:>5.1f} ║      ║",
                "╚════════╩════════╩════════╩════════╩════════╩════════╩════════╩════════╩════════╩════════╩═══════╩══════╝",
                "\nEnergy Balance Summary (★ indicates predicted values):",
                f"  Total Energy In: {totals['total_solar'] + totals['total_grid_import']:.2f} kWh",
                f"  Total Energy Out: {totals['total_consumption'] + totals['total_grid_export']:.2f} kWh",
                f"  Battery Net Change: {totals['battery_net_change']:.2f} kWh",
                "",
            ]
        )

        logger.info("\n".join(lines))

    def log_system_startup(self) -> None:
        """Log system startup information"""
        try:
            # Log battery configuration
            self._log_battery_system_config()

            # Log energy balance using the new components
            self._log_energy_balance()

        except Exception as e:
            logger.error(f"Failed to log system startup: {e}")
