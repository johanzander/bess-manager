"""Persistent per-day savings history.

Stores the full DailyView (all periods: energy, economic, decision data) for
each calendar day, so week/month/year aggregates can be computed later and
full daily detail isn't thrown away. Unlike HistoricalDataStore/
PredictionSnapshotStore, this store is never cleared at day rollover — one
file accumulates per day, kept forever until a user clears it.

Reuses PredictionSnapshotStore's DailyView (de)serialization helpers rather
than duplicating that logic — see _daily_view_from_dict in prediction_snapshot.py.
"""

import json
import logging
import os
import threading
from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import date
from pathlib import Path

from . import time_utils
from .daily_view_builder import DailyView
from .models import PeriodData
from .prediction_snapshot import _daily_view_from_dict

logger = logging.getLogger(__name__)

PERSIST_DIR = Path("/data/daily_views")


class DailyViewStore:
    """Persists one full DailyView per day as an individual JSON file."""

    def __init__(self, persist_dir: Path = PERSIST_DIR):
        self._persist_dir = persist_dir
        # Serializes writes: the finalize job and the Power Down Octopoints
        # backfill both rewrite past days from different scheduler threads.
        self._write_lock = threading.Lock()

    def _is_today(self, path: Path) -> bool:
        return path.stem == time_utils.today().isoformat()

    def save_day(self, view: DailyView) -> bool:
        """Persist the given day's full view, overwriting any existing file for that date."""
        with self._write_lock:
            return self._write_day(view)

    def _write_day(self, view: DailyView) -> bool:
        path = self._persist_dir / f"{view.date.isoformat()}.json"
        # Written beside the file, then swapped in: a crash or failed write
        # must not destroy the previous snapshot. One fixed name per day is
        # safe under the write lock, keeps the umask's file mode (unlike
        # tempfile's 0600), and a crash leaves at most one leftover per day,
        # which the next write of that day replaces.
        temporary = path.with_suffix(".json.tmp")
        try:
            self._persist_dir.mkdir(parents=True, exist_ok=True)
            with open(temporary, "w", encoding="utf-8") as f:
                json.dump(asdict(view), f, default=str)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temporary, path)
            return True
        except OSError as e:
            logger.warning("Failed to persist daily view for %s: %s", view.date, e)
            return False
        finally:
            # After a failure of any kind; a no-op after os.replace. A failed
            # removal must not mask the write's own outcome.
            try:
                temporary.unlink(missing_ok=True)
            except OSError as e:
                logger.warning("Could not remove %s: %s", temporary, e)

    def update_day(
        self, day: date, change: Callable[[DailyView], DailyView | None]
    ) -> bool:
        """Load a saved day, apply change, and save the result as one step.

        change returns the new view, or None to leave the day as it is.
        Returns True only if a changed view was saved.
        """
        with self._write_lock:
            view = self.load_day(day)
            if view is None:
                return False
            changed = change(view)
            return changed is not None and self._write_day(changed)

    def finalize_period(self, day: date, period: PeriodData) -> bool:
        """Atomically replace a completed day's closing prediction with actuals.

        Returns False if the day has no saved file or it could not be written.

        Raises:
            ValueError: period is not an actual closing quarter of a completed
                day, or the saved day does not have exactly one row for it.
        """
        if (
            day >= time_utils.today()
            or period.period != time_utils.get_period_count(day) - 1
            or period.data_source != "actual"
        ):
            raise ValueError(
                "Finalization requires an actual closing quarter of a completed day"
            )

        def replace_closing_row(view: DailyView) -> DailyView:
            rows_for_period = sum(p.period == period.period for p in view.periods)
            if rows_for_period != 1:
                raise ValueError(
                    f"the saved day has {rows_for_period} rows for its closing quarter"
                )
            rows = [period if p.period == period.period else p for p in view.periods]
            return replace(
                view,
                periods=rows,
                actual_count=sum(p.data_source == "actual" for p in rows),
                predicted_count=sum(p.data_source == "predicted" for p in rows),
                missing_count=sum(p.data_source == "missing" for p in rows),
                total_savings=sum(p.economic.hourly_savings for p in rows),
                finalization_pending=False,
            )

        return self.update_day(day, replace_closing_row)

    def fingerprint(self, days: list[date]) -> tuple:
        """Identify the stored content of these days, to know when it changed."""
        marks: list[tuple[str, int, int] | None] = []
        for day in days:
            path = self._persist_dir / f"{day.isoformat()}.json"
            try:
                stat = path.stat()
            except FileNotFoundError:
                # Never saved, or purged since: one stat, so no window between
                # checking for the file and reading it.
                marks.append(None)
                continue
            marks.append((day.isoformat(), stat.st_mtime_ns, stat.st_size))
        return (str(self._persist_dir), *marks)

    def load_day(self, day: date) -> DailyView | None:
        """Load the persisted view for a specific day, or None if not saved."""
        path = self._persist_dir / f"{day.isoformat()}.json"
        if not path.exists():
            return None
        try:
            with open(path) as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("Could not load %s: %s", path, e)
            return None
        try:
            return _daily_view_from_dict(data)
        except (KeyError, ValueError, TypeError) as e:
            logger.warning("Could not parse daily view %s: %s", path, e)
            return None

    def list_available_dates(self) -> list[str]:
        """Return ISO dates that have a saved snapshot, sorted ascending.

        Excludes today — today's file is a live write-through cache, not a
        completed day's history entry.
        """
        if not self._persist_dir.exists():
            return []
        return sorted(
            p.stem for p in self._persist_dir.glob("*.json") if not self._is_today(p)
        )

    def get_disk_usage(self) -> dict:
        """Return {"day_count": int, "total_bytes": int} for saved snapshots, excluding today."""
        if not self._persist_dir.exists():
            return {"day_count": 0, "total_bytes": 0}
        files = [f for f in self._persist_dir.glob("*.json") if not self._is_today(f)]
        return {
            "day_count": len(files),
            "total_bytes": sum(f.stat().st_size for f in files),
        }

    def clear_all(self) -> None:
        """Delete every saved snapshot except today's, and any write leftovers."""
        if not self._persist_dir.exists():
            return
        with self._write_lock:
            for f in self._persist_dir.glob("*.json"):
                if not self._is_today(f):
                    f.unlink()
            for f in self._persist_dir.glob("*.json.tmp"):
                f.unlink()
