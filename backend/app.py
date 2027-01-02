"""
Main application entry point for the BESS management system.
"""

import json
import os
import threading
import traceback
from contextlib import asynccontextmanager

import log_config as _  # noqa: F401
from access_control import require_home_assistant_access

# Import endpoints router
from api import router as endpoints_router
from api_conversion import build_system_settings
from apscheduler.events import EVENT_JOB_MISSED
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from loguru import logger

# Import BESS system modules
from core.bess.battery_system_manager import BatterySystemManager
from core.bess.exceptions import SystemConfigurationError
from core.bess.ha_api_controller import HomeAssistantAPIController
from core.bess.period_target import ApplyTrigger
from core.bess.settings_store import SettingsStore

# Get ingress prefix from environment variable
INGRESS_PREFIX = os.environ.get("INGRESS_PREFIX", "")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Lifespan manager for FastAPI app."""
    # Startup
    routes = []
    for route in app.routes:
        path = getattr(route, "path", getattr(route, "mount_path", "Unknown path"))
        methods = getattr(route, "methods", None)
        if methods is not None:
            routes.append(f"{path} - {methods}")
        else:
            routes.append(f"{path} - Mounted route or no methods")
    logger.info(f"Registered routes: {routes}")

    yield

    # Shutdown (if needed in the future)


# Create FastAPI app with correct root_path
app = FastAPI(root_path=INGRESS_PREFIX, lifespan=lifespan)


# Add global exception handler to prevent server restarts
@app.exception_handler(Exception)
async def global_exception_handler(request, exc):
    # Get the full stack trace
    tb_str = traceback.format_exception(type(exc), exc, exc.__traceback__)
    error_msg = "".join(tb_str)

    # Log the full error details
    logger.error(f"Unhandled exception: {exc!s}")
    logger.error(f"Request path: {request.url.path}")
    logger.error(f"Stack trace:\n{error_msg}")

    # Return a 500 response but keep the server running
    return JSONResponse(
        status_code=500,
        content={
            "detail": str(exc),
            "type": str(type(exc).__name__),
            "message": "The server encountered an internal error but is still running.",
        },
    )


# Now that logger patching is complete, log the ingress prefix
logger.info(f"Ingress prefix: {INGRESS_PREFIX}")

# Configure CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Added last, so it runs before everything else, CORS and static files included.
app.middleware("http")(require_home_assistant_access)

# Mount static files for the various paths
static_directory = "/app/frontend"
if os.path.exists(static_directory):
    # Root path assets
    app.mount(
        "/assets", StaticFiles(directory=f"{static_directory}/assets"), name="assets"
    )

# Include the router from endpoints.py
app.include_router(endpoints_router)


class BESSController:
    def __init__(self):
        """Initialize the BESS Controller."""
        # Startup state: set to True once start() completes.  Until then,
        # API endpoints return an "initializing" response so the UI can show
        # a spinner instead of an error.  startup_status holds a human-readable
        # description of the current step for live progress display.
        self.startup_complete = False
        self.startup_status = ""

        # Environment variables are injected by HA Supervisor (production)
        # or docker-compose (development).

        # Load all settings as early as possible
        options = self._load_options()
        if not options:
            logger.warning("No configuration options found, using defaults")
            options = {}

        # Unified settings store — BESS-managed persistent settings
        self.settings_store = SettingsStore()
        self.settings_store.load(options)

        # Build a merged options view: InfluxDB from options.json, everything
        # else from bess_settings.json (the store takes precedence).
        merged = dict(options)
        for section, value in self.settings_store.data.items():
            merged[section] = value

        # Initialize Home Assistant API Controller with a live settings_store
        # reference, so ha_controller.sensors always reads the active
        # platform's sensors directly — no manually-synced cache (#334).
        growatt_config = merged.get("growatt", {})
        growatt_device_id = growatt_config.get("device_id")
        inverter_config = merged.get("inverter", {})
        huawei_device_id = inverter_config.get("device_id")
        self.ha_controller = self._init_ha_controller(
            self.settings_store,
            growatt_device_id,
            huawei_device_id,
            self.settings_store.get_service_domain(),
            self.settings_store.get_grid_power_polarity(),
            self.settings_store.get_battery_power_polarity(),
        )

        # Enable test mode from environment variable OR persisted demo_mode setting.
        # Environment variable takes precedence (for dev/CI use).
        env_test_mode = os.environ.get("HA_TEST_MODE", "false").lower() in (
            "true",
            "1",
            "yes",
        )
        demo_mode = self.settings_store.get_section("demo_mode").get("enabled", False)
        test_mode = env_test_mode or demo_mode
        if test_mode:
            source = "environment" if env_test_mode else "demo_mode setting"
            logger.info(
                "Enabling test mode (%s) - hardware writes will be simulated", source
            )
        self.ha_controller.set_test_mode(test_mode)

        # Extract energy provider configuration
        energy_provider_config = merged.get("energy_provider", {})

        # Create Battery System Manager with price provider configuration
        # Let the system manager choose the appropriate price source
        self.system = BatterySystemManager(
            self.ha_controller,
            price_source=None,  # Let system manager auto-select based on config
            energy_provider_config=energy_provider_config,
            addon_options=merged,
        )

        # Set timezone from HA config before any BESS modules use it. This
        # runs after BatterySystemManager construction (above) so that
        # ha_controller.failure_tracker is already wired to a real
        # RuntimeFailureTracker — a final-attempt HA API failure here then
        # surfaces on the existing dashboard banner instead of only being
        # logged (#440).
        try:
            ha_config = self.ha_controller.get_ha_config()
            ha_timezone = ha_config["time_zone"]
            from core.bess.time_utils import set_timezone

            set_timezone(ha_timezone)
            logger.info(f"Timezone set from HA: {ha_timezone}")
        except Exception as e:
            logger.warning(f"Could not read timezone from HA, using default: {e}")

        # Create scheduler with increased misfire grace time to avoid unnecessary warnings
        self.scheduler = BackgroundScheduler(
            {
                "apscheduler.executors.default": {
                    "class": "apscheduler.executors.pool:ThreadPoolExecutor",
                    "max_workers": "20",
                },
                "apscheduler.job_defaults": {
                    "misfire_grace_time": 30  # Allow 30 seconds of misfire before warning
                },
            }
        )

        # Apply all settings to the system immediately (skip on fresh install
        # where the system has no inverter configured — settings will be applied
        # when the user completes the setup wizard).
        if self.system.is_configured:
            self._apply_settings(merged)
            self._restore_force_mode()

        self._report_replaced_settings()

        logger.info("BESS Controller initialized with early settings loading")

    def _report_replaced_settings(self) -> None:
        """Show on the dashboard which stored settings were unusable and replaced."""
        for message in self.settings_store.replaced_values:
            self.ha_controller.failure_tracker.record_failure(
                category="settings",
                operation="Load saved settings",
                error=ValueError(message),
            )

    def _restore_force_mode(self) -> None:
        """Re-apply the persisted force-mode override before the first optimization run."""
        mode = self.settings_store.get_section("force_mode")["mode"]
        if mode is None:
            return
        try:
            self.system.set_force_mode(mode)
        except SystemConfigurationError as e:
            logger.error(
                "Persisted force mode {} is no longer supported, clearing it: {}",
                mode,
                e,
            )
            self.settings_store.save_section(
                "force_mode", {"mode": None, "activated_at": None}
            )
            self.ha_controller.failure_tracker.record_failure(
                category="force_mode",
                operation=f"Restore forced mode {mode} at startup",
                error=e,
            )

    def forget_dropped_force_mode(self) -> None:
        """Clear the persisted force mode once the live system has dropped it.

        A platform switch drops a force mode the new platform cannot run
        (BatterySystemManager._drop_unsupported_force_mode). Without this the
        saved mode outlives the drop, and a restart on a platform that
        supports it again would silently restore the override. Call after
        any inverter platform or control-mode switch.
        """
        if self.system.force_mode is not None:
            return
        if self.settings_store.get_section("force_mode")["mode"] is None:
            return
        self.settings_store.save_section(
            "force_mode", {"mode": None, "activated_at": None}
        )

    def _init_ha_controller(
        self,
        settings_store,
        growatt_device_id=None,
        huawei_device_id=None,
        service_domain=None,
        grid_power_polarity=None,
        battery_power_polarity=None,
    ):
        """Initialize Home Assistant API controller based on environment.

        Args:
            settings_store: Live settings store backing ha_controller.sensors.
            growatt_device_id: Growatt device ID for TOU segment operations.
            huawei_device_id: Huawei device ID for battery operations.
            service_domain: HA integration domain for vendor service calls.
            grid_power_polarity: Sign convention for a platform whose
                import_power/export_power share one signed entity.
            battery_power_polarity: Sign convention for a platform whose
                battery charge/discharge power share one signed entity.
        """
        ha_token = os.getenv("HASSIO_TOKEN")
        if ha_token:
            ha_url = "http://supervisor/core"
        else:
            ha_token = os.environ.get("HA_TOKEN", "")
            ha_url = os.environ.get("HA_URL", "http://supervisor/core")

        logger.info(
            "Initializing HA controller with %d sensor configurations",
            len(settings_store.get_active_sensors()),
        )

        return HomeAssistantAPIController(
            ha_url=ha_url,
            token=ha_token,
            settings_store=settings_store,
            growatt_device_id=growatt_device_id,
            huawei_device_id=huawei_device_id,
            service_domain=service_domain,
            grid_power_polarity=grid_power_polarity,
            battery_power_polarity=battery_power_polarity,
        )

    def _load_options(self):
        """Load InfluxDB options from /data/options.json.

        In production: /data/options.json provided by Home Assistant add-on system.
        Contains only the influxdb section — all operational settings live in
        /data/bess_settings.json managed by SettingsStore.
        """
        options_json = "/data/options.json"

        if os.path.isfile(options_json):
            try:
                with open(options_json, encoding="utf-8") as f:
                    options = json.load(f)
                    logger.info(f"Loaded options from {options_json}")
            except Exception as e:
                logger.error(f"Error loading options from {options_json}: {e!s}")
                raise RuntimeError(
                    f"Failed to load configuration from {options_json}. " f"Error: {e}"
                ) from e
        else:
            logger.info(
                f"No configuration file at {options_json}, starting with defaults"
            )
            options = {}

        return options

    def refresh_service_domain(self) -> None:
        """Sync the live ha_controller.service_domain from persisted settings.

        Like ha_controller.sensors, this is a plain copy taken at init — an
        inverter platform switch changes which vendor domain the platform
        resolves to, and an explicit inverter.service_domain override
        changes it directly. Call this after any settings mutation that can
        touch the inverter section, or vendor service calls keep targeting
        the previous integration until the next restart.
        """
        self.ha_controller.service_domain = self.settings_store.get_service_domain()

    def refresh_power_polarities(self) -> None:
        """Sync both live signed-sensor polarities from persisted settings.

        Like service_domain, these are plain copies taken at init — an
        inverter platform switch changes which sign conventions (if any)
        apply to a shared signed grid-power sensor (#475/#438) and to a
        shared signed battery-power sensor (#542). Call this after any
        settings mutation that can touch the inverter section.
        """
        self.ha_controller.grid_power_polarity = (
            self.settings_store.get_grid_power_polarity()
        )
        self.ha_controller.battery_power_polarity = (
            self.settings_store.get_battery_power_polarity()
        )

    def apply_discovered_config(
        self,
        sensor_map: dict,
        nordpool_area: str | None = None,
        nordpool_config_entry_id: str | None = None,
        growatt_device_id: str | None = None,
        huawei_device_id: str | None = None,
    ) -> None:
        """Persist discovered config and apply it to the running controller.

        Args:
            sensor_map: dict mapping bess_sensor_key → entity_id
            nordpool_area: Nordpool price area (e.g. "SE4")
            nordpool_config_entry_id: HA config entry ID for Nordpool integration
            growatt_device_id: HA device registry ID for Growatt device
            huawei_device_id: HA device registry ID for Huawei battery device
        """
        self.settings_store.apply_discovered(
            sensor_map=sensor_map,
            nordpool_area=nordpool_area,
            nordpool_config_entry_id=nordpool_config_entry_id,
            growatt_device_id=growatt_device_id,
            huawei_device_id=huawei_device_id,
        )

        # ha_controller.sensors is a live settings_store view (#334) — the
        # settings_store.apply_discovered() call above is already enough for
        # BESS to start using the newly discovered sensors immediately.
        if growatt_device_id:
            self.ha_controller.growatt_device_id = growatt_device_id
        if huawei_device_id:
            self.ha_controller.huawei_device_id = huawei_device_id
        if nordpool_area:
            self.system.price_manager.area = nordpool_area
            self.system.price_manager.clear_cache()
        if nordpool_config_entry_id:
            from core.bess.official_nordpool_source import OfficialNordpoolSource

            price_source = self.system.price_manager.price_source
            if isinstance(price_source, OfficialNordpoolSource):
                price_source.config_entry_id = nordpool_config_entry_id

    def start_scheduler(self) -> None:
        """Start the periodic scheduler if it is not already running.

        Called from ``start()`` during normal startup and from the setup-wizard
        endpoint on a fresh install once the system becomes configured.
        """
        if self.scheduler.running:
            return
        self._init_scheduler_jobs()
        logger.info("Scheduler started")

    def _on_job_missed(self, event) -> None:
        """Surface a coalesced scheduler misfire that would otherwise be silent.

        APScheduler's default coalesce=True drops a missed fire time with no
        log line at all (issue #403) — for update_schedule_quarterly this
        permanently lost a period's actuals with no trace it ever happened.
        Scoped to that job only; other jobs' misfires are not this issue.
        """
        if event.job_id != "update_schedule_quarterly":
            return
        logger.warning(
            f"Scheduled job '{event.job_id}' missed its "
            f"{event.scheduled_run_time:%H:%M} run — previous run still busy, "
            "misfire coalesced away"
        )
        self.system.record_scheduler_misfire(
            job_id=event.job_id,
            scheduled_run_time=event.scheduled_run_time,
        )

    def _init_scheduler_jobs(self):
        """Configure scheduler jobs."""

        # Quarterly schedule update (every 15 minutes: 0, 15, 30, 45)
        def update_schedule_quarterly():
            self.system.update_battery_schedule()

        self.scheduler.add_job(
            update_schedule_quarterly,
            CronTrigger(minute="0,15,30,45"),
            id="update_schedule_quarterly",
            misfire_grace_time=30,  # Allow 30 seconds of misfire before warning
        )
        self.scheduler.add_listener(self._on_job_missed, EVENT_JOB_MISSED)

        # Electricity price cache refresh (every 15 minutes, offset from the
        # optimizer's :00/:15/:30/:45 so the quarterly cycle always reads a
        # cache populated ~5 min earlier and never races the fetch). Fetching
        # lives here, off the scheduler's hardware-control path, so a slow or
        # 500-ing HA price integration can no longer delay or skip a period
        # switch (#709). Each run re-fetches today and (once published)
        # tomorrow, so a source that replaces a complete day is followed (#902).
        self.scheduler.add_job(
            self.system.refresh_prices,
            CronTrigger(minute="5,20,35,50"),
            id="refresh_prices",
            misfire_grace_time=30,
        )

        # Second price read, 30 seconds before the quarterly run, for sources
        # that can change a price minutes before it applies. Like the refresh
        # above it only fills the cache, so a slow read cannot delay the run.
        self.scheduler.add_job(
            self.system.refresh_short_notice_prices,
            CronTrigger(minute="14,29,44,59", second=30),
            id="refresh_short_notice_prices",
            misfire_grace_time=30,
        )

        # Closing-quarter finalization (every 15 minutes, offset from the
        # quarterly schedule update and the price refresh). Kept out of
        # update_battery_schedule so a recorder problem here can never cost
        # a quarter of battery control. Its first run, at 00:07, is after the
        # recorder has committed the previous day's last readings.
        self.scheduler.add_job(
            self.system.finalize_previous_days,
            CronTrigger(minute="7,22,37,52"),
            id="finalize_previous_days",
            misfire_grace_time=30,
        )

        # Next day preparation (daily at 23:55)
        def prepare_next_day():
            self.system.update_battery_schedule(prepare_next_day=True)

        self.scheduler.add_job(
            prepare_next_day,
            CronTrigger(hour=23, minute=55),
            misfire_grace_time=30,  # Allow 30 seconds of misfire before warning
        )

        # Charging power adjustment (every minute: fuse protection must react
        # to a new household load before the fuse does)
        self.scheduler.add_job(
            self.system.adjust_charging_power,
            CronTrigger(minute="*"),
            misfire_grace_time=30,  # Allow 30 seconds of misfire before warning
        )

        # Minute reconcile of the current period (#952): writes only when the
        # wanted state changed -- e.g. the discharge inhibit flipped.
        self.scheduler.add_job(
            lambda: self.system.reconcile_current_period(ApplyTrigger.MINUTE_TICK),
            CronTrigger(minute="*"),
            id="reconcile_minute_tick",
            misfire_grace_time=30,  # Allow 30 seconds of misfire before warning
        )

        # Live power-sample buffering for InfluxDB-free runtime gap-fill (#387)
        self.scheduler.add_job(
            self.system.sensor_collector.sample_live_power,
            CronTrigger(minute="*"),
            misfire_grace_time=30,  # Allow 30 seconds of misfire before warning
        )

        # Health check refresh (every 5 minutes) — so the dashboard banner
        # self-corrects if sensors recover after a transient failure, instead
        # of only refreshing at startup or on the next settings save.
        self.scheduler.add_job(
            self.system.refresh_health_check,
            CronTrigger(minute="*/5"),
            misfire_grace_time=30,  # Allow 30 seconds of misfire before warning
        )

        # Give BSM access to the scheduler for one-shot retry jobs
        self.system.set_scheduler(self.scheduler)

        self.scheduler.start()

    def _apply_settings(self, options):
        """Apply all settings from the provided options dictionary.

        This consolidates settings application in one place, ensuring settings
        are applied as early as possible in the initialization process.

        All user-facing settings must be explicitly configured in config.yaml.
        No fallback defaults are provided to ensure deterministic behavior.

        Args:
            options: Dictionary containing all configuration options
        """
        try:
            if not options:
                raise ValueError("Configuration options are required but not provided")

            logger.debug(f"Applying settings: {json.dumps(options, indent=2)}")
            settings = build_system_settings(options)

            logger.debug(f"Formatted settings: {json.dumps(settings, indent=2)}")
            self.system.update_settings(settings)
            logger.info("All settings applied successfully")

        except Exception as e:
            logger.error(
                f"CRITICAL: Failed to apply settings from config.yaml: {e}",
                exc_info=True,
            )
            raise RuntimeError(
                f"Settings application failed - system cannot start safely. "
                f"Check config.yaml for invalid or missing settings. Error: {e}"
            ) from e

    def start(self):
        """Start the scheduler.

        On a fresh install the system is unconfigured — the web server starts
        but scheduling and hardware control are deferred until the user
        completes the setup wizard.
        """
        self.startup_status = "Connecting to Home Assistant..."
        self.system.start(status_callback=self._update_startup_status)

        if not self.system.is_configured:
            logger.info(
                "System unconfigured — scheduler deferred until setup is complete"
            )
            self.startup_complete = True
            return

        self.startup_status = "Running optimization..."
        self.system.update_battery_schedule()
        self.startup_status = "Starting scheduler..."
        self.start_scheduler()
        self.startup_complete = True

    def _update_startup_status(self, status: str) -> None:
        """Callback for BatterySystemManager to report startup progress."""
        self.startup_status = status

    def start_in_background(self):
        """Run start() in a background thread so uvicorn can bind immediately.

        On a configured system, start() runs health checks, fetches historical
        data from InfluxDB, and builds the first schedule — this can take
        10-60+ seconds.  Running it in a background thread lets the web server
        start serving immediately.  The dashboard shows an "Initializing"
        spinner until the schedule is ready.
        """

        def _run():
            try:
                self.start()
            except Exception:
                logger.exception("Background startup failed")
                self.startup_complete = True

        thread = threading.Thread(target=_run, name="bess-startup", daemon=True)
        thread.start()


# Global BESS controller instance
bess_controller = BESSController()
bess_controller.start_in_background()

# Get ingress base path, important for Home Assistant ingress
ingress_base_path = os.environ.get("INGRESS_BASE_PATH", "/local_bess_manager/ingress")


# Handle root and ingress paths
# index.html must not be cached — it contains hashed asset references that
# change on every build. Without no-cache, Safari and HA ingress may serve a
# stale index.html that still points to the old JS bundle after an update.
_INDEX_HEADERS = {"Cache-Control": "no-cache, no-store, must-revalidate"}


@app.get("/")
async def root_index():
    logger.info("Root path requested")
    return FileResponse("/app/frontend/index.html", headers=_INDEX_HEADERS)


# All API endpoints are found in api.py and are imported via the router
# The endpoints router is included in the app instance at the top of this file


# SPA catch-all: serve index.html for any path not matched by API or asset routes
@app.get("/{full_path:path}")
async def spa_fallback(full_path: str):
    return FileResponse("/app/frontend/index.html", headers=_INDEX_HEADERS)
