"""Huawei LUNA2000 inverter controller.

Huawei LUNA2000 batteries use a persistent, multi-period charge/discharge
list (huawei_solar.set_tou_periods, max 14 periods) gated behind the
battery's working-mode select entity. This is BESS's SM-Period-lists model
(like Growatt SPH), not SolaX's ephemeral per-period VPP commands — see
docs/superpowers/specs/2026-07-22-issue-120-huawei-inverter-platform-design.md
for the write-path and flash-wear rationale.

LUNA2000-only: LG RESU batteries use a price-bidding TOU format where the
inverter decides charge/discharge itself, incompatible with BESS owning the
optimization decision. Not built here.

Huawei Intent Mapping:
- GRID_CHARGING              → charge period (+)
- LOAD_SUPPORT/BATTERY_EXPORT → discharge period (-)
- SOLAR_STORAGE/SOLAR_EXPORT/IDLE → no period (self-consumption default)

Outside a period the battery routes PV surplus by its excess-PV select, so
that select follows each period's plan: "fed_to_grid" when the plan blocks
passive solar charging (SOLAR_EXPORT, and the discharging intents), "charge"
otherwise.
A discharge period only covers the house. BATTERY_EXPORT — selling stored
energy — is realized as a forcible discharge at the plan's power, re-issued
every period and stopped when the export ends.
"""

import logging
import re
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, ClassVar

from . import time_utils
from .dp_schedule import DPSchedule
from .exceptions import SystemConfigurationError
from .execution_model import LOAD_SUPPORT_UNMODELLED
from .inverter_controller import InverterController
from .settings import BatterySettings

if TYPE_CHECKING:
    from .ha_api_controller import HomeAssistantAPIController
    from .schedule_store import ScheduleStore

logger = logging.getLogger(__name__)

WORKING_MODE_TOU = "time_of_use_luna2000"

# huawei_solar's excess-PV select options: the lowercased names of
# huawei-solar-lib's StorageExcessPvEnergyUseInTOU (FED_TO_GRID=0, CHARGE=1).
EXCESS_PV_CHARGE = "charge"
EXCESS_PV_FED_TO_GRID = "fed_to_grid"

# The forcible discharge is issued once per 15-min quarter of an export. One
# minute past a quarter bridges tick jitter so export doesn't lapse between
# quarters; the next non-export period stops it explicitly. If BESS dies, the
# battery stops on its own at most 16 minutes after the last command — which,
# for one issued mid-quarter (a retry, an inhibit release), is up to ~15
# minutes into the next quarter.
FORCIBLE_EXPORT_DURATION_MIN = 16
FORCIBLE_MODE_DISCHARGE = "Discharge"
# The values huawei_solar publishes as the status sensor's "mode" attribute:
# str() of huawei-solar-lib's StorageForcibleChargeDischarge, whose __str__
# is the member name capitalized (huawei-solar 3.2.4).
FORCIBLE_MODES = frozenset({"Stop", "Charge", FORCIBLE_MODE_DISCHARGE})

# Working-mode select options that mean "BESS-controlled Time Of Use", across
# the integrations that front a Huawei battery. Stock huawei_solar exposes
# ``time_of_use_luna2000``; Huawei EMMA's EmmaEssControlMode select exposes a
# localized ``Time Of Use`` label for the same thing. The other EMMA modes
# (Maximum Self Consumption, Fully Fed To Grid, ...) are deliberately absent so
# a genuinely non-TOU battery (e.g. LG RESU) still fails the guard below.
WORKING_MODE_TOU_EQUIVALENTS = ("time_of_use_luna2000", "Time Of Use")


def _normalize_working_mode(mode: str) -> str:
    """Lowercase and collapse whitespace/underscores for tolerant matching.

    The exposed option label differs by integration and locale (``Time Of
    Use`` vs ``time_of_use``), so equality on the raw string is too brittle —
    normalizing both sides recognizes the same option across those variants.
    """
    return re.sub(r"[\s_]+", " ", str(mode).strip().lower())


_TOU_NORMALIZED_EQUIVALENTS = frozenset(
    _normalize_working_mode(mode) for mode in WORKING_MODE_TOU_EQUIVALENTS
)


def _resolve_tou_working_mode(available_modes: list[str]) -> str:
    """Return the integration's own option string for BESS Time Of Use control.

    An empty ``available_modes`` means the option list was unreadable (a
    transient HA read hiccup): proceed with the stock LUNA2000 option rather
    than turning a read glitch into a scheduling outage. A non-empty list that
    contains no TOU-equivalent option is a real incompatibility (e.g. an LG
    RESU battery) and raises. Matching is normalized so a re-cased or localized
    label of the same option is still recognized, and the actual exposed
    string is returned so ``set_huawei_working_mode`` writes what the
    integration expects.
    """
    if not available_modes:
        return WORKING_MODE_TOU
    for mode in available_modes:
        if _normalize_working_mode(mode) in _TOU_NORMALIZED_EQUIVALENTS:
            return mode
    raise SystemConfigurationError(
        "Connected Huawei battery does not expose a supported Time Of Use "
        f"working mode (available modes: {available_modes}). Supported "
        f"options: {list(WORKING_MODE_TOU_EQUIVALENTS)}. Only LUNA2000/EMMA "
        "Time Of Use batteries are supported — LG RESU is not."
    )


# The integration this platform normally drives. An install pointing
# inverter.service_domain elsewhere is declaring a compatible integration
# (e.g. an EMMA behind its own TLS bridge, PR #412), which is what makes an
# absent working-mode select expected rather than a misconfiguration.
DEFAULT_SERVICE_DOMAIN = "huawei_solar"

# "1234567" sets all seven day-slots via _parse_days_effective's
# `int(day) % 7` indexing (order-independent, presence-only) — verified
# against wlcrs/huawei_solar services.py. BESS always schedules every day
# the same way, so a fixed all-days string is sufficient; see open item #1
# in the design doc for live-hardware confirmation of this convention.
ALL_DAYS = "1234567"

# huawei_solar's set_tou_periods cannot write an empty list: its parser turns
# "" into one empty line and fails the call (services.py,
# _parse_huawei_luna2000_periods). A period effective on no day never runs, so
# writing one is how BESS clears the battery's schedule.
NO_DAYS = ""
INERT_PERIOD_TEXT = f"00:00-00:14/{NO_DAYS}/+"


class HuaweiController(InverterController):
    """Creates Huawei LUNA2000 inverter schedules from strategic intents.

    Writes a single combined charge/discharge period list (max 14 periods)
    via huawei_solar.set_tou_periods, gated behind the working-mode select.
    """

    supports_charge_rate_control: ClassVar[bool] = False
    discharge_rate_is_load_following: ClassVar[bool] = False

    # A discharge period is a time slot, not a rate -- there is no per-period
    # control that could deliver a partial load cover as planned.
    load_support_delivery: ClassVar[str] = LOAD_SUPPORT_UNMODELLED

    CONTROL_MODEL: ClassVar[str] = "period_list"

    MAX_TOU_PERIODS = 14

    CHARGE_INTENTS: ClassVar[frozenset[str]] = frozenset({"GRID_CHARGING"})
    DISCHARGE_INTENTS: ClassVar[frozenset[str]] = frozenset(
        {"LOAD_SUPPORT", "BATTERY_EXPORT"}
    )

    def __init__(
        self, battery_settings: BatterySettings, schedule_store: "ScheduleStore"
    ) -> None:
        """Initialize the Huawei controller."""
        super().__init__(battery_settings)
        self._periods: list[dict] = []
        # The plan the forcible export follows, looked up by a quarter's exact
        # start time: strategic_intents is indexed by quarter alone, and from
        # 23:55 it holds tomorrow's plan while today's last quarter runs.
        self._schedule_store = schedule_store
        # The last start / stop attempt: ((date, quarter), power_w, ok, seq)
        # and ((date, quarter), ok, seq). seq orders them, so a repeat within
        # the quarter can tell whether the other command came after it (see
        # _apply_forcible_export).
        self._export_attempt: tuple[tuple[date, int], int, bool, int] | None = None
        self._stop_attempt: tuple[tuple[date, int], bool, int] | None = None
        self._command_seq = 0
        # True from the moment BESS sends a forced discharge — before the call
        # returns, since one that times out may still have reached the battery
        # (#937) — until BESS's own stop succeeds.
        self._stop_owed = False

    def apply_period(
        self,
        controller: Any,
        grid_charge: bool,
        discharge_rate: int,
        block_passive_charging: bool = False,
        strategic_intent: str = "",
        at_reserve_floor: bool = False,
        charge_rate: int = 100,
        discharge_authorized: bool = False,
    ) -> tuple[bool, str]:
        """Write this period's per-period controls: the excess-PV select, then
        the forcible export. Overrides the base only because the export needs
        the intent — grid_charge/discharge_rate are identical for LOAD_SUPPORT
        and BATTERY_EXPORT, which a TOU discharge period cannot tell apart."""
        # Both run regardless of the other: a failed select write must not
        # skip the stop that ends a finished export (#939).
        results = [
            self._write_period_to_hardware(
                controller, grid_charge, discharge_rate, block_passive_charging
            ),
            self._apply_forcible_export(controller, strategic_intent, discharge_rate),
        ]
        errors = [error for success, error in results if not success]
        return not errors, "; ".join(errors)

    def _apply_forcible_export(
        self, controller: Any, strategic_intent: str, discharge_rate: int
    ) -> tuple[bool, str]:
        """Force the battery to export during BATTERY_EXPORT; end it after.

        The current plan and discharge inhibit decide, not only the caller: a
        period retry replays the intent and rate it captured (#952), which may
        belong to an earlier quarter, predate a re-plan, or predate an inhibit
        change. While the plan exports this quarter, a start needs the inhibit
        to be inactive, and a stop needs it to be active: a caller with another
        intent, or a rate-0 BATTERY_EXPORT replay after the inhibit lifted,
        doesn't stop the export.

        A command is not repeated within the quarter unless the other command
        was sent after it: a start after a stop (an inhibit release resuming
        the export), a stop after a start. A repeat returns the earlier
        attempt's result without writing, so a failure stays reported but a
        stalled link (#937) isn't flooded (#943). apply_discharge_inhibit
        re-applies on an inhibit change, and each minute while that write
        fails; with period retries, this bounds commands to one per change.
        The next quarter tries again; the battery ends a forced discharge
        itself 16 minutes after the last command.

        Stopping uses two signals. A forced discharge BESS sent itself —
        including one whose call raised, since it may still have reached the
        battery — is stopped without reading the status sensor, which may not
        have refreshed yet, and even if the sensor was unmapped since.
        Otherwise the status sensor decides: it reads the battery, not BESS's
        own record (#551), so one left running by a restart is stopped too.
        With the sensor mapped, BESS therefore owns forcible discharge: one
        running outside a BATTERY_EXPORT period is stopped, whoever started
        it. Unmapped, BATTERY_EXPORT stays a TOU discharge period.
        """
        sensor_mapped = controller.is_sensor_configured("huawei_forcible_status")
        plan_exports = self._plan_exports_now()
        if (
            plan_exports
            and strategic_intent == "BATTERY_EXPORT"
            and (sensor_mapped or self._stop_owed)
        ):
            try:
                inhibited = controller.get_discharge_inhibit_active()
            except Exception as e:
                return False, f"reading discharge inhibit failed: {e}"
            if not inhibited and discharge_rate > 0 and sensor_mapped:
                return self._start_forcible_export(controller, discharge_rate)
            if not inhibited and discharge_rate == 0:
                logger.info(
                    "HUAWEI HARDWARE: rate-0 BATTERY_EXPORT apply ignored for "
                    "forcible discharge — discharge inhibit is not active and "
                    "the current plan exports this quarter"
                )
                return True, ""
        if plan_exports and strategic_intent != "BATTERY_EXPORT":
            logger.info(
                "HUAWEI HARDWARE: %s apply ignored for forcible discharge — the "
                "current plan exports this quarter",
                strategic_intent or "unnamed",
            )
            return True, ""
        if not sensor_mapped and not self._stop_owed:
            return True, ""

        quarter = self._quarter()
        stop = self._stop_attempt
        stop_this_quarter = stop if stop is not None and stop[0] == quarter else None
        start = self._export_attempt
        started_since_stop = (
            stop_this_quarter is not None
            and start is not None
            and start[3] > stop_this_quarter[2]
        )
        if (
            stop_this_quarter is not None
            and not stop_this_quarter[1]
            and not started_since_stop
        ):
            return False, (
                "stopping forcible discharge failed earlier this quarter — "
                "next attempt next quarter"
            )
        if not self._stop_owed:
            if stop_this_quarter is not None:
                return True, ""
            try:
                mode = controller.get_huawei_forcible_mode()
            except Exception as e:
                return False, f"reading forcible status failed: {e}"
            if mode not in FORCIBLE_MODES:
                return False, f"unrecognised forcible status mode '{mode}'"
            if mode != FORCIBLE_MODE_DISCHARGE:
                return True, ""
        logger.info("HUAWEI HARDWARE: export period over, stopping forcible discharge")
        seq = self._next_command_seq()
        self._stop_attempt = (quarter, False, seq)
        try:
            controller.huawei_stop_forcible_charge()
        except Exception as e:
            return False, f"stopping forcible discharge failed: {e}"
        self._stop_attempt = (quarter, True, seq)
        self._stop_owed = False
        return True, ""

    def _next_command_seq(self) -> int:
        self._command_seq += 1
        return self._command_seq

    def leave_control_mode(self, controller: Any) -> None:
        """Stop a forced discharge BESS started before this controller is
        replaced: the next platform's controller won't end it, and it would
        run for up to 16 minutes. A failed stop raises, as for SolaX (#479),
        so the switch fails visibly instead of leaving the export running."""
        if not self._stop_owed:
            return
        logger.info(
            "HUAWEI HARDWARE: leaving Huawei control, stopping forcible discharge"
        )
        controller.huawei_stop_forcible_charge()
        self._stop_owed = False

    def _plan_exports_now(self) -> bool:
        """Whether the current plan exports in this quarter: BATTERY_EXPORT
        with a non-zero rate. A BATTERY_EXPORT quarter with no planned action
        writes rate 0 without any inhibit, and must still stop an export.

        Resolved by the quarter's exact start time in BatterySystemManager's
        ScheduleStore, which every optimization stores into, so the 23:55
        next-day plan never answers for today's 23:45. No stored plan for the
        quarter means no export: a stop BESS owes is still sent.
        """
        now = time_utils.now()
        start = time_utils.period_start(
            now.date(), time_utils.timestamp_to_period_index(now)
        )
        period_data = self._schedule_store.get_period_data_at(start)
        if period_data is None:
            return False
        decision = period_data.decision
        if (
            decision.strategic_intent != "BATTERY_EXPORT"
            or decision.battery_action is None
        ):
            return False
        # The stored action is kWh per quarter; the rate mapping takes kW.
        action_kw = decision.battery_action / (time_utils.INTERVAL_MINUTES / 60)
        _, planned_rate = self._map_intent_to_rates("BATTERY_EXPORT", action_kw)
        return planned_rate > 0

    @staticmethod
    def _quarter() -> tuple[date, int]:
        """The current quarter, dated: the index alone repeats every day."""
        now = time_utils.now()
        return now.date(), time_utils.timestamp_to_period_index(now)

    def _start_forcible_export(
        self, controller: Any, discharge_rate: int
    ) -> tuple[bool, str]:
        power_w = round(discharge_rate / 100 * self.max_discharge_power_kw * 1000)
        # huawei_solar rejects a power above the battery's own maximum, and
        # BESS's setting can be configured higher than that register.
        if controller.is_sensor_configured("battery_discharging_power_rate"):
            battery_max_w = controller.get_discharging_power_rate()
            if battery_max_w is None:
                return False, (
                    "battery maximum discharging power has no state — forcible "
                    f"discharge ({power_w} W) not sent"
                )
            power_w = min(power_w, int(battery_max_w))
        if power_w <= 0:
            return False, (
                "forcible discharge power is 0 W (battery maximum discharging "
                "power or planned rate) — not sent"
            )

        quarter = self._quarter()
        # Not repeated within the quarter, whatever its power — a re-plan and
        # an older retry carrying another power must not alternate commands —
        # unless BESS sent a stop since (an inhibit release resumes the
        # export). A stop that raised counts: it may have reached the battery.
        attempt = self._export_attempt
        stop = self._stop_attempt
        if attempt is not None and attempt[0] == quarter:
            stopped_since = stop is not None and stop[2] > attempt[3]
            if not stopped_since:
                if attempt[2]:
                    return True, ""
                return False, (
                    f"huawei_forcible_discharge({attempt[1]}W) failed earlier "
                    "this quarter — next attempt next quarter"
                )
        # Raised before any service call: nothing can have reached the
        # battery, so no stop is owed.
        try:
            controller.require_huawei_device_id()
        except SystemConfigurationError as e:
            return False, f"forcible discharge ({power_w} W) not sent: {e}"
        self._stop_owed = True
        seq = self._next_command_seq()
        self._export_attempt = (quarter, power_w, False, seq)
        try:
            controller.huawei_forcible_discharge(
                power_w=power_w, duration_min=FORCIBLE_EXPORT_DURATION_MIN
            )
        except Exception as e:
            return False, f"huawei_forcible_discharge({power_w}W) failed: {e}"
        self._export_attempt = (quarter, power_w, True, seq)
        return True, ""

    def _write_period_to_hardware(
        self,
        controller,
        grid_charge: bool,
        discharge_rate: int,
        block_passive_charging: bool = False,
    ) -> tuple[bool, str]:
        """Point the battery's PV surplus where this period's plan sends it.

        Charge/discharge windows are deployed atomically by sync_to_hardware
        via set_tou_periods; this per-period write only covers what that list
        cannot say — whether surplus outside a window charges the battery or
        goes to the grid. The select is a persistent config register, so it is
        read first and written only when the destination actually changes.
        Skipped when the select is unmapped (EMMA installs expose none).
        """
        if not controller.is_sensor_configured("huawei_excess_pv_mode"):
            return True, ""

        target = EXCESS_PV_FED_TO_GRID if block_passive_charging else EXCESS_PV_CHARGE
        current = controller.get_huawei_excess_pv_mode()
        if current is None:
            return False, "excess PV select has no state — not written"
        if current == target:
            return True, ""

        logger.info(
            "HUAWEI HARDWARE: excess PV use is %r, setting to %r", current, target
        )
        try:
            controller.set_huawei_excess_pv_mode(target)
        except Exception as e:
            return False, f"set_huawei_excess_pv_mode({target}) failed: {e}"
        return True, ""

    @property
    def active_tou_intervals(self) -> list[dict]:
        """All TOU intervals are active — no per-slot hardware constraint."""
        return self.tou_intervals

    # ── Period grouping ───────────────────────────────────────────────────

    def _group_huawei_periods(self, intents: list[str]) -> list[dict]:
        """Group consecutive charge/discharge periods into flagged blocks."""
        if not intents:
            return []

        blocks: list[dict] = []
        current: dict | None = None

        for period, intent in enumerate(intents):
            if intent in self.CHARGE_INTENTS:
                flag = "+"
            elif intent in self.DISCHARGE_INTENTS:
                flag = "-"
            else:
                flag = None

            if flag is None:
                if current is not None:
                    blocks.append(current)
                    current = None
                continue

            if current is not None and current["flag"] == flag:
                current["end_period"] = period
            else:
                if current is not None:
                    blocks.append(current)
                current = {"start_period": period, "end_period": period, "flag": flag}

        if current is not None:
            blocks.append(current)

        return blocks

    def _blocks_to_period_dicts(self, blocks: list[dict]) -> list[dict]:
        """Convert period blocks to time-string dicts with charge/discharge flag."""
        result = []
        for block in blocks:
            sh, sm = self._period_to_time(block["start_period"])
            eh, em = self._period_to_time(block["end_period"])

            if sh >= 24:
                continue  # Skip DST fall-back periods beyond 23:59
            if eh >= 24:
                eh, em = 23, 59
            else:
                em += 14

            result.append(
                {
                    "start_time": f"{sh:02d}:{sm:02d}",
                    "end_time": f"{eh:02d}:{em:02d}",
                    "days": ALL_DAYS,
                    "flag": block["flag"],
                }
            )
        return result

    def _build_candidate(self, intents: list[str], current_period: int) -> list[dict]:
        """Compute the Huawei period list for ``intents``, without mutating self.

        Shared by apply_intents (commits onto self) and evaluate_intents
        (diffs against self's current state).
        """
        blocks = self._group_huawei_periods(intents)
        blocks = self._enforce_period_limit(
            blocks, self.MAX_TOU_PERIODS, current_period
        )
        periods = self._blocks_to_period_dicts(blocks)

        logger.info("Huawei periods built: %d period(s)", len(periods))
        for p in periods:
            logger.info("  %s: %s-%s", p["flag"], p["start_time"], p["end_time"])

        return periods

    def _periods_to_tou_intervals(
        self, periods: list[dict], intent: str | None = None
    ) -> list[dict]:
        """Render periods for display. ``intent`` overrides the flag-derived
        label for periods BESS read back rather than planned."""
        return [
            {
                "start_time": p["start_time"],
                "end_time": p["end_time"],
                "enabled": True,
                "is_default": False,
                "strategic_intent": intent
                or (
                    "GRID_CHARGING"
                    if p["flag"] == "+"
                    else "LOAD_SUPPORT/BATTERY_EXPORT"
                ),
                "segment_id": idx + 1,
            }
            for idx, p in enumerate(periods)
        ]

    def _build_huawei_periods(self, current_period: int) -> None:
        """Unchanged public behavior: mutates self._periods/self.tou_intervals
        from self.strategic_intents. Delegates to _build_candidate, shared
        with apply_intents/evaluate_intents."""
        self._periods = self._build_candidate(self.strategic_intents, current_period)
        self.tou_intervals = self._periods_to_tou_intervals(self._periods)

    def apply_intents(self, schedule: DPSchedule, current_period: int = 0) -> None:
        """Adopt this cycle's DP intent list, rebuilding Huawei TOU periods."""
        logger.info("Creating Huawei schedule from strategic intents")

        self.strategic_intents = schedule.original_dp_results["strategic_intent"]
        self.current_schedule = schedule

        self._build_huawei_periods(current_period)

    # ── Hardware interface ────────────────────────────────────────────────

    def _periods_to_text(self) -> str:
        """Join periods into huawei_solar.set_tou_periods text format."""
        if not self._periods:
            return INERT_PERIOD_TEXT
        lines = [
            f"{p['start_time']}-{p['end_time']}/{p['days']}/{p['flag']}"
            for p in self._periods
        ]
        return "\n".join(lines)

    @staticmethod
    def _period_from_text(line: str) -> dict:
        """Inverse of one _periods_to_text line: "HH:MM-HH:MM/<days>/<+|->".

        Raises:
            ValueError: If the line isn't a period. A period BESS cannot read
                is not one it may drop — a dropped period would make the
                hardware look like it already holds BESS's plan.
        """
        times, days, flag = line.strip().split("/")
        start_time, end_time = times.split("-")
        if flag not in ("+", "-"):
            raise ValueError(f"Unknown Huawei charge flag {flag!r} in {line!r}")
        return {
            "start_time": start_time,
            "end_time": end_time,
            "days": days,
            "flag": flag,
        }

    def _read_periods_from_hardware(self, controller) -> list[dict]:
        """The period list the battery currently holds, parsed.

        Raises:
            ValueError: If a reported period can't be parsed.
            SystemConfigurationError: If the sensor can't be read — an
                unreadable entity must not read as "no periods programmed".
        """
        periods = [
            self._period_from_text(line)
            for line in controller.read_huawei_tou_periods()
        ]
        # A no-days period never runs, so a battery holding only the inert
        # period BESS writes to clear it holds no schedule.
        return [p for p in periods if p["days"] != NO_DAYS]

    def sync_to_hardware(
        self,
        controller,
        effective_period: int,
    ) -> tuple[int, int]:
        """Write Huawei TOU periods to hardware, unless it already holds them.

        The period list is compared against one read fresh from the battery,
        never against this controller's own model of it — the same
        read-compare-write Growatt MIN adopted in #551/#552, for the same
        reason: a model can only ever claim what BESS meant to write. Here it
        also spares the battery a flash write per cycle, since set_tou_periods
        rewrites the whole list atomically and cannot update just what moved.
        The comparison is skipped, and the write always made, when no TOU
        period sensor is mapped (#431). The read happens before any hardware
        write, so a failed read leaves the battery exactly as it was.

        First confirms the connected battery is LUNA2000 (via the
        integration-exposed working-mode option list — see
        HomeAssistantAPIController.get_huawei_working_mode_options), then
        gates the write behind the working-mode select: sets it to the
        integration's equivalent Time Of Use option only when drifted, then
        writes the full period list (always a full rewrite — no differential
        update).

        The whole gate is skipped when no working-mode entity is mapped.
        Installs behind an energy manager (Huawei EMMA, PR #412) expose no
        LUNA2000 working-mode select — the manager owns the mode itself.
        Skipping it also skips the LG RESU family check below, so BESS is
        trusting the operator's platform choice there; that is logged here
        and surfaced by check_health rather than passing unremarked.

        Raises:
            SystemConfigurationError: If the connected battery exposes a
                non-empty working-mode option list with no supported Time Of
                Use option (stock ``time_of_use_luna2000`` or EMMA's
                ``Time Of Use``) — i.e. it's an LG RESU battery, not supported.
            RuntimeError: If any write failed, after every write was attempted.
        """
        writes = 0
        failures: list[str] = []

        # Read before writing anything. The read raises rather than reporting
        # an empty list, so ordering decides what a failed read leaves behind:
        # done here it aborts the cycle untouched, and BSM sets
        # _hardware_write_pending and retries the whole sync next cycle. Done
        # after set_grid_charge, it would leave the battery holding a new
        # grid-charge state against the old period list for an hour.
        hardware_periods = (
            self._read_periods_from_hardware(controller)
            if controller.is_sensor_configured("huawei_tou_periods")
            else None
        )

        has_working_mode = controller.is_sensor_configured("huawei_working_mode")

        if not has_working_mode:
            logger.info(
                "HUAWEI HARDWARE: no working mode entity mapped — skipping the "
                "working-mode gate and the LUNA2000/LG RESU battery family "
                "check. Expected on EMMA-managed installs, where the energy "
                "manager owns the battery working mode."
            )
        else:
            available_modes = controller.get_huawei_working_mode_options()
            target_mode = _resolve_tou_working_mode(available_modes)

            current_mode = controller.get_huawei_working_mode()
            if current_mode != target_mode:
                logger.info(
                    "HUAWEI HARDWARE: working mode is %r, setting to %r",
                    current_mode,
                    target_mode,
                )
                try:
                    controller.set_huawei_working_mode(target_mode)
                    writes += 1
                except Exception as e:
                    logger.error("FAILED: set_huawei_working_mode: %s", e)
                    failures.append(f"set_huawei_working_mode: {e}")

        has_charge_period = any(p["flag"] == "+" for p in self._periods)
        try:
            controller.set_grid_charge(has_charge_period)
            writes += 1
        except Exception as e:
            logger.error("FAILED: set_grid_charge: %s", e)
            failures.append(f"set_grid_charge: {e}")

        if hardware_periods is not None and hardware_periods == self._periods:
            logger.info(
                "HUAWEI HARDWARE: battery already holds these %d TOU period(s) "
                "— no write",
                len(self._periods),
            )
        else:
            periods_text = self._periods_to_text()
            logger.info("HUAWEI HARDWARE: Writing %d TOU period(s)", len(self._periods))
            try:
                controller.write_huawei_tou_periods(periods_text)
                writes += 1
            except Exception as e:
                logger.error("FAILED: write_huawei_tou_periods: %s", e)
                failures.append(f"write_huawei_tou_periods: {e}")

        if failures:
            # apply_intents has already moved this controller's model to the
            # new plan, and evaluate_intents compares against that model — a
            # swallowed failure would read as "schedules match" every cycle
            # after, leaving the battery on the old periods (#916). Raising
            # makes battery_system_manager._apply_schedule set
            # _hardware_write_pending and retry the whole sync next cycle.
            raise RuntimeError(
                f"{len(failures)} Huawei write(s) failed: {'; '.join(failures)}"
            )

        return writes, 0

    def sync_soc_limits(self, controller) -> None:
        """Sync SOC limits from config to inverter hardware via entity writes.

        Reads current charge/discharge stop SOC from the inverter and writes
        back only if they differ from the configured max_soc / min_soc.
        """
        configured_max_soc = int(self.battery_settings.max_soc)
        configured_min_soc = int(self.battery_settings.min_soc)

        actual_max_soc = controller.get_charge_stop_soc()
        actual_min_soc = controller.get_discharge_stop_soc()

        if (
            actual_max_soc == configured_max_soc
            and actual_min_soc == configured_min_soc
        ):
            logger.info(
                "Huawei SOC limits verified: charge_stop=%d%%, discharge_stop=%d%%",
                actual_max_soc,
                actual_min_soc,
            )
            return

        if actual_max_soc != configured_max_soc:
            controller.set_charge_stop_soc(configured_max_soc)
            logger.info("Set Huawei charge_stop_soc to %d%%", configured_max_soc)

        if actual_min_soc != configured_min_soc:
            controller.set_discharge_stop_soc(configured_min_soc)
            logger.info("Set Huawei discharge_stop_soc to %d%%", configured_min_soc)

    def initialize_hardware(self, controller) -> None:
        self.sync_soc_limits(controller)

    def read_and_initialize_from_hardware(self, controller, current_hour: int) -> None:
        """Initialize the period list from what the battery currently holds.

        Readback is available when the integration's TOU period sensor is
        mapped — declared configuration, not a probe (#431). Installs whose
        integration exposes no such entity keep the original behaviour: an
        empty schedule that the next apply_intents() converges, at the cost
        of one redundant rewrite per restart.

        strategic_intents stays empty either way: the battery reports charge
        and discharge periods, never which intent produced them.
        """
        if not controller.is_sensor_configured("huawei_tou_periods"):
            logger.info(
                "Huawei: no TOU period sensor mapped — starting with empty schedule"
            )
            return

        logger.info("Reading Huawei TOU periods from the battery")
        self._periods = self._read_periods_from_hardware(controller)
        self.tou_intervals = self._periods_to_tou_intervals(
            self._periods, intent="existing_schedule"
        )

        logger.info(
            "Huawei initialized from hardware: %d period(s)", len(self._periods)
        )
        for p in self._periods:
            logger.info(
                "  %s: %s-%s/%s", p["flag"], p["start_time"], p["end_time"], p["days"]
            )

    # ── Schedule comparison ───────────────────────────────────────────────

    def evaluate_intents(
        self, schedule: DPSchedule, current_period: int = 0
    ) -> tuple[bool, str]:
        """Compare Huawei periods a candidate schedule would produce against
        what's currently applied."""
        candidate_intents = schedule.original_dp_results["strategic_intent"]
        new = self._build_candidate(candidate_intents, current_period)
        current = self._periods

        if len(current) != len(new):
            logger.info(
                "DECISION: Huawei period count differs — current=%d new=%d",
                len(current),
                len(new),
            )
            return True, "Huawei period count differs"

        for pa, pb in zip(current, new, strict=False):
            # days is part of the identity of a period, not decoration: BESS
            # always writes all-days, so a period read back covering only
            # some weekdays leaves BESS's own period genuinely missing (#431).
            if (
                pa["start_time"] != pb["start_time"]
                or pa["end_time"] != pb["end_time"]
                or pa["days"] != pb["days"]
                or pa["flag"] != pb["flag"]
            ):
                logger.info(
                    "DECISION: Huawei periods differ — current=%s new=%s",
                    current,
                    new,
                )
                return True, "Huawei periods differ"

        logger.info("DECISION: Huawei schedules match")
        return False, ""

    # ── TOU display ──────────────────────────────────────────────────────

    def get_daily_TOU_settings(self) -> list[dict]:
        return list(self.tou_intervals)

    def get_all_tou_segments(self) -> list[dict]:
        if not self.tou_intervals:
            return [
                {
                    "segment_id": 0,
                    "start_time": "00:00",
                    "end_time": "23:59",
                    "enabled": False,
                    "is_default": True,
                }
            ]
        return list(self.tou_intervals)

    def log_current_TOU_schedule(self, header: str = "") -> None:
        if header:
            logger.info(header)
        if not self._periods:
            logger.info("Huawei: No active TOU periods")
            return
        logger.info(" -= Huawei TOU Schedule =-")
        for i, p in enumerate(self._periods, 1):
            logger.info(
                "  Period %d: %s-%s (%s)",
                i,
                p["start_time"],
                p["end_time"],
                "charge" if p["flag"] == "+" else "discharge",
            )

    def log_detailed_schedule(self, header: str = "") -> None:
        if header:
            logger.info(header)
        if not self.strategic_intents:
            logger.info("Huawei: No schedule data available")
            return

        now = time_utils.now()
        current_period = time_utils.timestamp_to_period_index(now)

        lines = [
            "\n╔═══════════════╦══════════════════╦═══════════════╗",
            "║  Time Period  ║ Strategic Intent ║ Huawei Action ║",
            "╠═══════════════╬══════════════════╬═══════════════╣",
        ]

        num_periods = len(self.strategic_intents)
        period = 0
        while period < num_periods:
            intent = self.strategic_intents[period]
            run_start = period
            while (
                period + 1 < num_periods
                and self.strategic_intents[period + 1] == intent
            ):
                period += 1
            run_end = period

            sh, sm = self._period_to_time(run_start)
            eh, em = self._period_to_time(run_end)
            em += 14

            time_range = f"{sh:02d}:{sm:02d}-{eh:02d}:{em:02d}"
            marker = "*" if run_start <= current_period <= run_end else " "

            if intent in self.CHARGE_INTENTS:
                action = "charge"
            elif intent in self.DISCHARGE_INTENTS:
                action = "discharge"
            else:
                action = "idle"

            lines.append(f"║{marker}{time_range:13} ║ {intent:16} ║ {action:13} ║")
            period += 1

        lines.append("╚═══════════════╩══════════════════╩═══════════════╝")
        lines.append("* indicates current period")
        logger.info("\n".join(lines))

    # ── Health check ─────────────────────────────────────────────────────

    def check_health(self, controller) -> list:
        """Check Huawei battery control capabilities via the working-mode entity."""
        if not controller.is_sensor_configured("huawei_working_mode"):
            # A missing working-mode entity means two different things, and
            # the configured service domain is what separates them — declared
            # configuration, not a probe of the hardware.
            #
            # On an install driving a compatible integration under its own
            # domain, the energy manager (EMMA) owns the mode and its absence
            # is the expected shape. On a stock huawei_solar install it is a
            # misconfiguration with real consequences: BESS writes TOU periods
            # the battery never acts on, because nothing puts it into
            # time_of_use_luna2000. That must not read as a warning.
            is_managed_install = (
                getattr(controller, "service_domain", "") or ""
            ) != DEFAULT_SERVICE_DOMAIN
            status = "WARNING" if is_managed_install else "ERROR"
            message = (
                (
                    "Not mapped — working-mode writes and the LUNA2000/LG RESU "
                    "battery family check are skipped. Expected on "
                    "EMMA-managed installs."
                )
                if is_managed_install
                else (
                    "Not mapped — BESS cannot set the battery to "
                    f"'{WORKING_MODE_TOU}', so written TOU periods will have no "
                    "effect. Map the working-mode select in Settings, or set "
                    "the inverter service domain if this battery is managed by "
                    "an energy manager that owns the mode."
                )
            )
            return self._battery_control_health(
                controller,
                {
                    "component": "Huawei working mode (select)",
                    "status": status,
                    "message": message,
                },
            )

        try:
            mode = controller.get_huawei_working_mode()
            if mode is not None:
                check = {
                    "component": "Huawei working mode (select)",
                    "status": "OK",
                    "message": f"Connected — current mode={mode}",
                }
            else:
                check = {
                    "component": "Huawei working mode (select)",
                    "status": "ERROR",
                    "message": "Entity returned no state — check sensor config",
                }
        except Exception as e:
            check = {
                "component": "Huawei working mode (select)",
                "status": "ERROR",
                "message": f"Read failed: {e}",
            }

        return self._battery_control_health(controller, check)

    def _battery_control_health(
        self, controller: "HomeAssistantAPIController", working_mode_check: dict
    ) -> list:
        """Combine the working-mode check with the per-period entity checks.

        The overall status is the worst of the checks; an unmapped optional
        entity is SKIPPED, which shows in System Health without lowering it
        (#925).
        """
        checks = [
            working_mode_check,
            self._excess_pv_check(controller),
            self._forcible_status_check(controller),
        ]
        statuses = {c["status"] for c in checks}
        overall = next(s for s in ("ERROR", "WARNING", "OK") if s in statuses)
        return [
            {
                "name": "Battery Control (Huawei LUNA2000)",
                "description": "Controls Huawei battery TOU schedule via set_tou_periods",
                "required": True,
                "status": overall,
                "checks": checks,
                "last_run": datetime.now().isoformat(),
            }
        ]

    def _excess_pv_check(self, controller: "HomeAssistantAPIController") -> dict:
        component = "Huawei excess PV use (select)"
        if not controller.is_sensor_configured("huawei_excess_pv_mode"):
            # Optional and unmapped: SKIPPED, the codebase's status for an
            # intentionally unconfigured sensor — visible in System Health,
            # but it does not lower Battery Control or raise the dashboard
            # banner on installs that never had the select (#925).
            is_managed_install = controller.service_domain != DEFAULT_SERVICE_DOMAIN
            return {
                "component": component,
                "status": "SKIPPED",
                "message": (
                    "Not configured — expected on EMMA-managed installs, which "
                    "expose no excess-PV select."
                    if is_managed_install
                    else (
                        "Not configured — BESS cannot send PV surplus to the "
                        "grid, so SOLAR_EXPORT and discharge periods may charge "
                        "the battery instead. Map the battery's 'Excess PV "
                        "energy use in TOU' select in Settings."
                    )
                ),
            }
        option = controller.get_huawei_excess_pv_mode()
        if option is None:
            return {
                "component": component,
                "status": "WARNING",
                "message": "Entity returned no state — check sensor config",
            }
        return {
            "component": component,
            "status": "OK",
            "message": f"Connected — current option={option}",
        }

    def _forcible_status_check(self, controller: "HomeAssistantAPIController") -> dict:
        component = "Huawei forcible charge/discharge status (sensor)"
        if not controller.is_sensor_configured("huawei_forcible_status"):
            return {
                "component": component,
                "status": "SKIPPED",
                "message": (
                    "Not configured — BATTERY_EXPORT periods only cover the "
                    "house load and do not export to the grid. Map the "
                    "battery's forcible charge/discharge status sensor in "
                    "Settings to enable battery export."
                ),
            }
        try:
            mode = controller.get_huawei_forcible_mode()
        except Exception as e:
            return {
                "component": component,
                "status": "WARNING",
                "message": f"Read failed: {e}",
            }
        if mode not in FORCIBLE_MODES:
            return {
                "component": component,
                "status": "WARNING",
                "message": (
                    f"Unrecognised mode '{mode}' — battery export cannot tell "
                    "when to stop; check the huawei_solar version"
                ),
            }
        return {
            "component": component,
            "status": "OK",
            "message": f"Connected — current mode={mode}",
        }
