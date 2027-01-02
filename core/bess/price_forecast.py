"""Tomorrow's spot prices from a forecast sensor, until the real ones exist (#927).

Forecast integrations let the user choose currency, exchange rate, surcharge
and VAT, and none of that can be read back reliably. Every one of those options
is a multiplication or an addition, so the sensor's price is a straight line of
the spot price. The line is fitted on the hours where both the sensor and BESS
already know the market price, which also exposes a sensor for another price
area: its prices do not fall on any line.
"""

import itertools
import statistics
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any

from . import time_utils
from .exceptions import PriceForecastError

# HA integration -> unique_id suffix of the sensor that lists upcoming prices.
# unique_id survives a renamed or translated entity.
FORECAST_INTEGRATIONS: dict[str, str] = {
    "spotforecast": "_current_price",  # github.com/jan-mucha/ha-spotforecast
    "epexpredictor": "_prediction",  # github.com/b3nn0/EpexPredictor
}

# Attribute holding the list of prices. The last two are the Nord Pool layout
# that home-made template sensors follow.
_LIST_ATTRIBUTES = ("prices", "raw_today", "raw_tomorrow")
_START_KEYS = ("start", "startsAt")
_PRICE_KEYS = ("price", "total", "value")

_PERIOD = timedelta(minutes=time_utils.INTERVAL_MINUTES)

# A line through two points always fits, so fewer matches prove nothing.
MIN_MATCHING_POINTS = 4
# Largest miss against the market price: a share of the day's price spread, but
# never less than what a sensor rounding to three decimals can miss by.
# Replaying 2026, a sensor for the right area always passed, and SE3 prices
# used for SE4 were turned away on 91-97% of days, depending on the hour.
MAX_MISMATCH_SHARE = 0.005
MIN_MISMATCH = 0.001


def discover_forecast_entity(
    entity_registry: list[dict], area: str | None
) -> str | None:
    """The price forecast sensor to suggest, or None when none is installed.

    With one sensor per price area, the one for ``area`` wins.
    """
    found: list[tuple[str, str]] = []
    for entry in entity_registry:
        suffix = FORECAST_INTEGRATIONS.get(str(entry.get("platform")))
        unique_id = str(entry.get("unique_id", ""))
        if (
            suffix
            and unique_id.endswith(suffix)
            and entry.get("entity_id")
            and not entry.get("disabled_by")
        ):
            found.append((unique_id, entry["entity_id"]))
    if not found:
        return None
    for unique_id, entity_id in found:
        if area and unique_id.upper().startswith(f"{area.upper()}_"):
            return entity_id
    return found[0][1]


def _first_present(entry: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    return next((entry[key] for key in keys if entry.get(key) is not None), None)


def parse_forecast_prices(attributes: Mapping[str, Any]) -> dict[datetime, float]:
    """The sensor's prices by quarter-hour (UTC), in the sensor's own unit.

    Raises:
        PriceForecastError: If the sensor lists no prices BESS can read.
    """
    points: dict[datetime, float] = {}
    for attribute in _LIST_ATTRIBUTES:
        for entry in attributes.get(attribute) or []:
            start = _first_present(entry, _START_KEYS)
            price = _first_present(entry, _PRICE_KEYS)
            if start is None or price is None:
                continue
            try:
                instant = datetime.fromisoformat(start)
                amount = float(price)
            except (TypeError, ValueError) as e:
                raise PriceForecastError(
                    f"the sensor lists a price BESS cannot read: {entry}"
                ) from e
            if instant.tzinfo is None:
                instant = instant.replace(tzinfo=time_utils.TIMEZONE)
            points[instant.astimezone(UTC)] = amount
    if len(points) < 2:
        raise PriceForecastError("the sensor lists no upcoming prices")

    starts = sorted(points)
    length = min(b - a for a, b in itertools.pairwise(starts))
    return {
        start + offset * _PERIOD: points[start]
        for start in starts
        for offset in range(length // _PERIOD)
    }


def forecast_spot_prices(
    attributes: Mapping[str, Any],
    known_spot: Mapping[datetime, float],
    target_date: date,
) -> list[float]:
    """Forecast spot price for every period of ``target_date``, in BESS's unit.

    Args:
        attributes: The forecast sensor's attributes.
        known_spot: Published VAT-exclusive spot price by period start (UTC).
        target_date: The day to forecast.

    Raises:
        PriceForecastError: If the sensor cannot be read, does not match the
            published prices, or does not reach the end of ``target_date``.
    """
    sensor = parse_forecast_prices(attributes)

    # Compared hour by hour: an hourly sensor holds the average of four
    # quarters, and no single quarter has to equal it.
    hours: dict[datetime, list[tuple[float, float]]] = {}
    for start, spot in known_spot.items():
        if start in sensor:
            hour = start.replace(minute=0)
            hours.setdefault(hour, []).append((sensor[start], spot))
    matches = [
        (
            statistics.fmean(s for s, _ in quarters),
            statistics.fmean(k for _, k in quarters),
        )
        for quarters in hours.values()
        if len(quarters) == timedelta(hours=1) // _PERIOD
    ]
    if len(matches) < MIN_MATCHING_POINTS:
        raise PriceForecastError(
            "the sensor has too few of today's prices to compare with"
        )
    sensor_prices = [s for s, _ in matches]
    spot_prices = [k for _, k in matches]
    spread = max(spot_prices) - min(spot_prices)
    if spread == 0 or max(sensor_prices) == min(sensor_prices):
        raise PriceForecastError(
            "prices are flat, so the sensor's unit cannot be worked out"
        )

    slope, intercept = statistics.linear_regression(sensor_prices, spot_prices)
    mismatch = max(abs(slope * s + intercept - k) for s, k in matches)
    if slope <= 0 or mismatch > max(MAX_MISMATCH_SHARE * spread, MIN_MISMATCH):
        raise PriceForecastError(
            "the sensor does not match today's electricity prices; "
            "check that it is set to your price area"
        )

    day_start = time_utils.period_start(target_date, 0).astimezone(UTC)
    starts = [
        day_start + index * _PERIOD
        for index in range(time_utils.get_period_count(target_date))
    ]
    if any(start not in sensor for start in starts):
        raise PriceForecastError(f"the sensor does not cover all of {target_date}")
    return [slope * sensor[start] + intercept for start in starts]
