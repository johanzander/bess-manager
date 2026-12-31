"""
ScheduleStore - Storage for all optimization results throughout the day.

Includes JSON persistence to survive restarts.
"""

import json
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from core.bess.models import OptimizationResult, PeriodData

from . import time_utils

logger = logging.getLogger(__name__)

# Persistence path for strategic intents (survives restart)
PERSIST_PATH = Path("/config/bess_strategic_intents.json")


@dataclass
class StoredSchedule:
    """Container for a stored optimization result with metadata."""

    timestamp: datetime
    optimization_period: int  # Period optimization started from
    optimization_result: OptimizationResult  # Direct storage of OptimizationResult

    def get_total_savings(self) -> float:
        """Get total savings from optimization results."""
        if self.optimization_result.economic_summary is None:
            raise ValueError("OptimizationResult missing economic_summary")
        return self.optimization_result.economic_summary.grid_to_battery_solar_savings

    def is_needed_on(self, today: date) -> bool:
        """Whether anything can still look this schedule up.

        Judged by the days it covers, not only by when it was made: yesterday's
        23:55 run is the only plan for today's quarters before the first re-plan.
        """
        return self.timestamp.date() >= today or any(
            period_data.timestamp is not None and period_data.timestamp.date() >= today
            for period_data in self.optimization_result.period_data
        )


class ScheduleStore:
    """Storage for the optimization results that cover today or later.

    Older results are dropped as new ones are stored, so the store does not
    grow with uptime (#981).

    Also persists strategic intents to JSON file for restart recovery.
    """

    def __init__(self, persist_path: Path | None = None):
        """Initialize the schedule store.

        Args:
            persist_path: Optional custom path for persistence file (for testing)
        """
        self._schedules: list[StoredSchedule] = []
        # Newest plan for each period, keyed by the period's start instant (UTC).
        self._period_data_by_start: dict[datetime, PeriodData] = {}
        self._persist_path = persist_path or PERSIST_PATH
        self._persisted_intents: dict[int, str] = {}  # period -> intent
        # Today's periods that ran under a user force mode, keyed by period
        # start instant (UTC): the intent actually commanded, which history records instead
        # of the plan's (core/bess/force_mode.py).
        self._forced_intents: dict[datetime, str] = {}

        # Load persisted intents on startup
        self._load_from_disk()

        logger.debug("Initialized ScheduleStore")

    def store_schedule(
        self, optimization_result: OptimizationResult, optimization_period: int
    ) -> StoredSchedule:
        """Store a new optimization result.

        Args:
            optimization_result: OptimizationResult from optimize_battery_schedule()
            optimization_period: Period optimization started from (0-95)

        Returns:
            StoredSchedule: The stored schedule object

        Raises:
            ValueError: If parameters are invalid
        """
        # Validate inputs
        if not isinstance(optimization_result, OptimizationResult):
            raise ValueError("optimization_result must be an OptimizationResult object")

        if optimization_period < 0:
            raise ValueError(
                f"optimization_period must be non-negative, got {optimization_period}"
            )

        # Create the stored schedule
        stored_schedule = StoredSchedule(
            timestamp=time_utils.now(),
            optimization_period=optimization_period,
            optimization_result=optimization_result,
        )

        today = time_utils.today()
        self._schedules = [
            *(s for s in self._schedules if s.is_needed_on(today)),
            stored_schedule,
        ]
        self._period_data_by_start = self._index_by_start(self._schedules)

        # Persist to disk for restart recovery
        self._save_to_disk()

        return stored_schedule

    @staticmethod
    def _index_by_start(schedules: list[StoredSchedule]) -> dict[datetime, PeriodData]:
        # Keyed by instant, not wall time: aware datetimes sharing a ZoneInfo
        # compare equal across the repeated DST fall-back hour.
        return {
            period_data.timestamp.astimezone(UTC): period_data
            for schedule in sorted(schedules, key=lambda s: s.timestamp)
            for period_data in schedule.optimization_result.period_data
            if period_data.timestamp is not None
        }

    def get_latest_schedule(self) -> StoredSchedule | None:
        """Get the most recently created schedule.

        Returns:
            StoredSchedule | None: Latest schedule, or None if no schedules stored
        """
        if not self._schedules:
            return None

        return max(self._schedules, key=lambda s: s.timestamp)

    def get_period_data_at(self, timestamp: datetime) -> PeriodData | None:
        """Resolve the PeriodData for an exact timestamp.

        Returns the newest stored PeriodData whose own timestamp matches, so a
        schedule that doesn't cover the requested moment (e.g. a
        prepare_next_day schedule has no entries for today) is skipped rather
        than misread via positional index arithmetic against an assumed anchor.

        Args:
            timestamp: Exact period start time to look up.

        Returns:
            PeriodData | None: Matching period data, or None if no stored
            schedule contains a period at that timestamp.
        """
        return self._period_data_by_start.get(timestamp.astimezone(UTC))

    def get_all_schedules_today(self) -> list[StoredSchedule]:
        """Get all schedules created today.

        Returns:
            list[StoredSchedule]: All schedules for today, ordered by timestamp
        """
        today = time_utils.today()
        today_schedules = [s for s in self._schedules if s.timestamp.date() == today]

        return sorted(today_schedules, key=lambda s: s.timestamp)

    def get_schedule_count(self) -> int:
        """Get total number of stored schedules.

        Returns:
            int: Number of stored schedules
        """
        return len(self._schedules)

    def get_persisted_intent(self, period: int) -> str | None:
        """Get a persisted strategic intent for a period.

        Use this on startup to recover DP-planned intents before new optimization runs.

        Args:
            period: Period index (0-95)

        Returns:
            Strategic intent string if available, None otherwise
        """
        return self._persisted_intents.get(period)

    def set_forced_intent(self, period_start: datetime, intent: str | None) -> None:
        """Record the force-mode intent a period was commanded with, or None
        when the plan commanded it (a mid-period clear re-applies it unforced).

        Persisted with the planned intents, so history recorded after a
        restart still reads what ran.
        """
        today = time_utils.today()
        forced_intents = {
            start: forced
            for start, forced in self._forced_intents.items()
            if start.astimezone(time_utils.TIMEZONE).date() == today
        }
        if intent is None:
            forced_intents.pop(period_start.astimezone(UTC), None)
        else:
            forced_intents[period_start.astimezone(UTC)] = intent
        # Every period write records its period, forced or not: only a change
        # is worth a disk write.
        if forced_intents == self._forced_intents:
            return
        self._forced_intents = forced_intents
        self._save_to_disk()

    def get_forced_intent(self, period_start: datetime) -> str | None:
        """The force-mode intent the period starting at ``period_start`` was
        commanded with, or None when it followed the plan."""
        return self._forced_intents.get(period_start.astimezone(UTC))

    def _save_to_disk(self) -> None:
        """Persist today's strategic intents to survive restart.

        Stores minimal data: date and period->intent mapping.
        """
        if not self._schedules:
            return

        # Build intent map from all stored schedules. Resolved by each
        # period's own timestamp (not optimization_period + index) so the
        # standalone next-day schedule (period_data[i].period is 0..95 same
        # as today's -- only its timestamp carries tomorrow's date) can
        # never overwrite today's persisted intents at the same positional
        # index.
        period_intents: dict[int, str] = {}
        today = time_utils.today()
        for stored in self._schedules:
            result = stored.optimization_result
            if not result.period_data:
                continue

            for period_data in result.period_data:
                if (
                    period_data.timestamp is None
                    or period_data.timestamp.date() != today
                ):
                    continue
                target_period = time_utils.timestamp_to_period_index(
                    period_data.timestamp
                )
                period_intents[target_period] = period_data.decision.strategic_intent

        # Store with date for validation on load
        data = {
            "date": time_utils.today().isoformat(),
            "period_intents": {str(k): v for k, v in period_intents.items()},
            "forced_intents": {
                start.isoformat(): intent
                for start, intent in self._forced_intents.items()
                if start.astimezone(time_utils.TIMEZONE).date() == today
            },
        }

        try:
            # Ensure parent directory exists
            self._persist_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._persist_path, "w") as f:
                json.dump(data, f, indent=2)
            logger.debug(
                f"Persisted {len(period_intents)} strategic intents to {self._persist_path}"
            )
        except Exception as e:
            logger.warning(f"Failed to persist strategic intents: {e}")

    def _load_from_disk(self) -> None:
        """Load persisted intents on startup.

        Only loads if the persisted file is from today.
        """
        self._persisted_intents = {}
        self._forced_intents = {}

        if not self._persist_path.exists():
            logger.debug("No persisted intents file found")
            return

        try:
            with open(self._persist_path) as f:
                data = json.load(f)

            # Validate date - only use if from today
            stored_date = data.get("date")
            today = time_utils.today().isoformat()
            if stored_date != today:
                logger.info(
                    f"Persisted intents from {stored_date} (not today {today}), discarding"
                )
                return

            # Load period intents
            period_intents = data.get("period_intents", {})
            self._persisted_intents = {int(k): v for k, v in period_intents.items()}
            # Absent in a file written before force mode existed.
            self._forced_intents = {
                datetime.fromisoformat(start).astimezone(UTC): intent
                for start, intent in data.get("forced_intents", {}).items()
            }
            logger.info(
                f"Loaded {len(self._persisted_intents)} persisted strategic intents from disk"
            )

        except Exception as e:
            logger.warning(f"Failed to load persisted intents: {e}")
