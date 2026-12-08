"""Time utilities for quarterly period handling.

KEY PRINCIPLE: All arrays start at index 0 = today 00:00.
Period indices are continuous integers from today's 00:00.

This module provides conversion between timestamps and period indices,
handling DST transitions correctly.
"""

import logging
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)


def set_timezone(tz_name: str) -> None:
    """Set the global timezone from HA config. Must be called before scheduling."""
    global TIMEZONE
    TIMEZONE = ZoneInfo(tz_name)


# Timezone — overridden at startup by set_timezone() from HA config
TIMEZONE = ZoneInfo("Europe/Stockholm")
INTERVAL_MINUTES = 15  # Quarterly resolution
PERIODS_PER_HOUR = 4
PERIODS_PER_DAY_NORMAL = 96
# Periods are counted in elapsed time, so every period is a quarter of a real
# hour -- also on a 92- or 100-period DST day. `24 / period_count` is not.
PERIOD_HOURS = INTERVAL_MINUTES / 60


def now() -> datetime:
    """Current datetime in the user's configured timezone."""
    return datetime.now(tz=TIMEZONE)


def today() -> date:
    """Today's date in the user's configured timezone."""
    return now().date()


def get_period_count(target_date: date) -> int:
    """Get number of quarterly periods in a day.

    Handles DST transitions:
    - Normal day: 96 periods (24 hours * 4)
    - DST spring: 92 periods (23 hours * 4)
    - DST fall: 100 periods (25 hours * 4)

    Args:
        target_date: The calendar date

    Returns:
        Number of quarterly periods in this day
    """
    start = datetime.combine(target_date, time(0, 0), tzinfo=TIMEZONE)
    next_midnight = datetime.combine(
        target_date + timedelta(days=1), time(0, 0), tzinfo=TIMEZONE
    )

    # Use epoch timestamps for correct DST-aware elapsed time.
    # Direct datetime subtraction with ZoneInfo gives wall-clock difference
    # (always 24h), not actual elapsed time.
    elapsed_hours = (next_midnight.timestamp() - start.timestamp()) / 3600

    return int(elapsed_hours * PERIODS_PER_HOUR)


def _local_midnight_utc(target_date: date) -> datetime:
    """The instant the given local calendar day starts, as an aware UTC datetime."""
    return datetime.combine(target_date, time(0, 0), tzinfo=TIMEZONE).astimezone(UTC)


def period_start(target_date: date, period_within_day: int) -> datetime:
    """Start of a period, counted in real elapsed time from the day's midnight.

    Adding a timedelta to a ZoneInfo datetime is wall-clock arithmetic, so on a
    DST day it would skip (or repeat) the transition hour; elapsed time does not.
    """
    start = _local_midnight_utc(target_date)
    elapsed = timedelta(minutes=period_within_day * INTERVAL_MINUTES)
    return (start + elapsed).astimezone(TIMEZONE)


def expand_wall_clock_profile(profile: list[float], target_date: date) -> list[float]:
    """Lay a wall-clock day profile over the real periods of ``target_date``.

    Consumption and solar forecasts are shapes of a 24-hour wall-clock day: 96
    values, one per quarter-hour 00:00..23:45. A real day is 96, 92 or 100
    periods, so each real period takes the value of the wall-clock quarter-hour
    it falls in. On the fall-back day the repeated hour therefore reuses that
    hour's values, and on the spring-forward day the skipped hour is dropped,
    leaving every other period on its own wall-clock hour.

    Raises:
        ValueError: If ``profile`` is not 96 entries.
    """
    if len(profile) != PERIODS_PER_DAY_NORMAL:
        raise ValueError(
            f"A wall-clock day profile must have {PERIODS_PER_DAY_NORMAL} "
            f"entries, got {len(profile)}"
        )
    return [
        profile[wall_clock_quarter(target_date, period)]
        for period in range(get_period_count(target_date))
    ]


def wall_clock_quarter(target_date: date, period_within_day: int) -> int:
    """The wall-clock quarter-hour (0..95) a real period of ``target_date`` starts in.

    On the fall-back day the repeated hour's periods share their quarters; on
    the spring-forward day no period falls in the skipped hour's quarters.
    """
    start = period_start(target_date, period_within_day)
    return start.hour * PERIODS_PER_HOUR + start.minute // INTERVAL_MINUTES


def timestamp_to_period_index(dt: datetime) -> int:
    """Convert timestamp to continuous period index from today's 00:00.

    Only supports today and tomorrow.

    Args:
        dt: Timestamp to convert (must be timezone-aware)

    Returns:
        Continuous index where:
        - Today 00:00 → 0
        - Today 14:00 → 56
        - Today 23:45 → 95
        - Tomorrow 00:00 → 96
        - Tomorrow 14:00 → 152

    Example:
        >>> dt = datetime(2025, 11, 15, 14, 30, tzinfo=TIMEZONE)
        >>> timestamp_to_period_index(dt)
        58  # (14 * 4) + 2 = 58

    Raises:
        ValueError: If dt is not timezone-aware, or not today/tomorrow
    """
    if dt.tzinfo is None:
        raise ValueError("Timestamp must be timezone-aware")

    today = datetime.now(tz=TIMEZONE).date()
    dt = dt.astimezone(TIMEZONE)
    target_date = dt.date()
    days_from_today = (target_date - today).days

    # Validate: only today and tomorrow supported
    if days_from_today < 0:
        raise ValueError(
            f"Only today and tomorrow supported, got {target_date} (today is {today})"
        )
    if days_from_today > 1:
        raise ValueError(
            f"Only today and tomorrow supported, got {target_date} (today is {today})"
        )

    # Elapsed real time since the day's local midnight. Subtracting two datetimes
    # that share a ZoneInfo is wall-clock arithmetic, which loses (or invents) the
    # DST hour, so both sides go through UTC.
    elapsed_minutes = (
        dt.astimezone(UTC) - _local_midnight_utc(target_date)
    ).total_seconds() / 60
    period_within_day = int(elapsed_minutes / INTERVAL_MINUTES)

    if days_from_today == 0:
        # Today
        return period_within_day
    else:
        # Tomorrow (days_from_today == 1)
        today_periods = get_period_count(today)
        return today_periods + period_within_day


def period_index_to_timestamp(period_index: int) -> datetime:
    """Convert period index to timestamp for debugging/display.

    Only supports today and tomorrow (0-191).

    Args:
        period_index: Continuous index from today 00:00 (0-191)

    Returns:
        Timestamp for this period

    Example:
        >>> period_index_to_timestamp(0)
        datetime(2025, 11, 15, 0, 0, tzinfo=ZoneInfo('Europe/Stockholm'))
        >>> period_index_to_timestamp(56)
        datetime(2025, 11, 15, 14, 0, tzinfo=ZoneInfo('Europe/Stockholm'))
        >>> period_index_to_timestamp(96)
        datetime(2025, 11, 16, 0, 0, tzinfo=ZoneInfo('Europe/Stockholm'))

    Raises:
        ValueError: If period_index is negative or > 191 (beyond tomorrow)
    """
    if period_index < 0:
        raise ValueError(f"Period index must be non-negative, got {period_index}")

    today = datetime.now(tz=TIMEZONE).date()
    today_periods = get_period_count(today)

    if period_index < today_periods:
        # Today (0-95 normally)
        return period_start(today, period_index)
    else:
        # Tomorrow
        tomorrow = today + timedelta(days=1)
        tomorrow_periods = get_period_count(tomorrow)
        max_period = today_periods + tomorrow_periods - 1

        if period_index > max_period:
            raise ValueError(
                f"Period index {period_index} beyond tomorrow "
                f"(max: {max_period} = today {today_periods} + tomorrow {tomorrow_periods})"
            )

        period_within_tomorrow = period_index - today_periods
        return period_start(tomorrow, period_within_tomorrow)


def get_current_period_index() -> int:
    """Get current period index.

    Returns:
        Current period as continuous index from today 00:00
        (typically 0-95 for current day)

    Example:
        At 14:30 → returns 58
    """
    now = datetime.now(tz=TIMEZONE)
    return timestamp_to_period_index(now)


def current_period_start() -> datetime:
    """Start instant of the period containing now -- the key a per-period
    hardware write looks its plan up by (#952)."""
    return period_index_to_timestamp(timestamp_to_period_index(now()))


def period_wall_clock(period_index: int) -> tuple[int, int]:
    """Local wall-clock (hour, minute) at which one of today's periods starts.

    This is the time an inverter schedule has to be written with. It is not
    ``divmod(period_index, 4)``: after the fall-back hour that lags the clock by
    an hour, and after the spring-forward hour it leads it.

    A period past the end of today has no wall-clock time today. It keeps
    counting on from 24:00 so callers can recognise and skip it.
    """
    day = today()
    day_periods = get_period_count(day)
    if period_index >= day_periods:
        beyond = period_index - day_periods
        return (
            24 + beyond // PERIODS_PER_HOUR,
            (beyond % PERIODS_PER_HOUR) * INTERVAL_MINUTES,
        )
    start = period_start(day, period_index)
    return start.hour, start.minute


def format_period(period_index: int) -> str:
    """Format period index as HH:MM time string for logging.

    Args:
        period_index: Period index (0-95 for today, 96-191 for tomorrow)

    Returns:
        Formatted time string like "14:30" or "00:00"

    Example:
        >>> format_period(0)
        "00:00"
        >>> format_period(58)
        "14:30"
        >>> format_period(95)
        "23:45"
    """
    try:
        timestamp = period_index_to_timestamp(period_index)
        return timestamp.strftime("%H:%M")
    except ValueError:
        # Fallback for invalid period indices
        return f"period_{period_index}"
