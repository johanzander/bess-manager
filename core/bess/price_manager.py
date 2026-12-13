"""
PriceManager for BESS.
A clean implementation with clear separation of concerns and dependency
inversion.
"""

import logging
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, ClassVar
from zoneinfo import ZoneInfo

from . import time_utils
from .calendar_windows import CalendarWindow
from .exceptions import PriceDataUnavailableError, SystemConfigurationError
from .free_import_overlay import apply_free_import_windows
from .settings import (
    FREE_IMPORT_PRICE,
    GRID_TARIFF_SUMMER_MONTHS,
    PriceAdjustmentWindow,
)

logger = logging.getLogger(__name__)

# The price refresh job runs every 15 minutes (app.py); a calendar fetch that
# has failed across two of them is no longer a blip.
FREE_IMPORT_WINDOW_ERROR_AFTER = timedelta(minutes=30)


class PriceSource:
    """Abstract base class for price sources.

    This defines the interface that all price sources must implement.
    """

    # Earliest wall-clock at which this market publishes the next day's
    # day-ahead prices, as (hour, minute, IANA tz). The dedicated price
    # refresh job (PriceManager.refresh_cache) will not attempt a
    # tomorrow fetch before this time — the prices provably do not exist
    # yet, and the failing call only adds load to a sometimes-flaky HA
    # integration (#709). A published market fact, not a tuning knob.
    # The wall-clock is on the day BEFORE the day being published. Base
    # default is permissive so an unrecognised source is never gated: midnight
    # in UTC+14, the first timezone to reach a date, precedes every user's own
    # midnight.
    TOMORROW_EARLIEST: ClassVar[tuple[int, int, str]] = (0, 0, "Pacific/Kiritimati")

    @property
    def period_duration_hours(self) -> float:
        """Duration of each price period in hours.

        All sources must return 0.25 (quarterly / 15-minute periods) to match
        the system-wide period model. Sources with coarser raw data (e.g. Octopus
        30-min) must expand internally before returning prices.
        """
        return 0.25

    def get_prices_for_date(self, target_date: date) -> list:
        """Get prices for a specific date.

        Args:
            target_date: The date to get prices for

        Returns:
            List of prices for the specified date (one per period)

        Raises:
            NotImplementedError: If the source doesn't implement this method
        """
        raise NotImplementedError("Price sources must implement get_prices_for_date")

    @property
    def prices_are_final(self) -> bool:
        """Whether prices from this source are already final (VAT-inclusive, retail).

        When True, PriceManager skips the buy-price calculation (markup, VAT,
        additional costs) and uses the raw price as-is.  Sell prices are still
        taken from get_sell_prices_for_date() if provided, otherwise the raw
        price + tax_reduction formula applies.

        Default is False (sources return VAT-exclusive spot prices).
        """
        return False

    @property
    def prices_include_vat(self) -> bool:
        """Whether this source's spot prices are published VAT-inclusive.

        When True, PriceManager divides them by its own vat_multiplier before
        any buy/sell calculation, so the configured VAT is applied by exactly
        one owner (#903). A source must never strip VAT itself: it would hold
        a second copy of the setting that settings updates do not reach.

        Default is False (sources return VAT-exclusive spot prices).
        """
        return False

    def get_sell_prices_for_date(self, target_date: date) -> list[float] | None:
        """Get separate sell/export prices for a specific date.

        Override this method when the price source provides distinct export rates
        (e.g., Octopus Energy). Returns None by default, meaning sell prices are
        calculated from buy prices using markup/tax reduction.

        Args:
            target_date: The date to get sell prices for

        Returns:
            List of sell prices per period, or None if not applicable
        """
        return None

    def perform_health_check(self) -> dict:
        """Perform health check on the price source.

        Returns:
            dict: Health check result with status and checks

        Raises:
            NotImplementedError: If the source doesn't implement this method
        """
        raise NotImplementedError("Price sources must implement perform_health_check")


class MockSource(PriceSource):
    """Mock price source for testing."""

    def __init__(self, test_prices: list) -> None:
        """Initialize with test data.

        Args:
            test_prices: List of test prices to return
        """
        self.test_prices = test_prices

    def get_prices_for_date(self, target_date: date) -> list:
        """Get prices for the specified date.

        Args:
            target_date: The date to get prices for

        Returns:
            The test prices provided at initialization
        """
        return self.test_prices

    def perform_health_check(self) -> dict:
        """Perform health check on mock source.

        Returns:
            dict: Always returns OK status for mock source
        """
        return {
            "status": "OK",
            "checks": [
                {
                    "name": "MockSource",
                    "status": "OK",
                    "error": None,
                    "value": f"Mock source with {len(self.test_prices)} test prices",
                }
            ],
        }


class HomeAssistantSource(PriceSource):
    """Home Assistant Nordpool sensor price source with robust timestamp-based parsing.

    This source handles Nordpool prices from Home Assistant, which include VAT.
    It returns them as published and declares prices_include_vat, so
    PriceManager strips VAT with the configured multiplier.
    """

    # Nord Pool day-ahead auction clears ~12:42 CET, prices generally
    # available by 13:00 CET (Europe/Oslo tracks the market timezone).
    TOMORROW_EARLIEST: ClassVar[tuple[int, int, str]] = (12, 0, "Europe/Oslo")

    def __init__(
        self,
        ha_controller: Any,
        entity: str,
    ) -> None:
        """Initialize with Home Assistant controller and entity ID.

        Args:
            ha_controller: Controller with access to Home Assistant
            entity: HA entity ID for the Nordpool HACS sensor (exposes both today and
                    tomorrow prices as attributes on the same entity)
        """
        self.ha_controller = ha_controller
        self.entity = entity

    @property
    def prices_include_vat(self) -> bool:
        """Nordpool HACS sensor prices include VAT."""
        return True

    def get_prices_for_date(self, target_date: date) -> list:
        """Get prices from Home Assistant for the specified date.

        Simple, fault-tolerant approach: fetch sensor data and parse with timestamp validation.
        """
        logger = logging.getLogger(__name__)

        current_date = time_utils.today()
        tomorrow_date = current_date + timedelta(days=1)

        # Only support today and tomorrow
        if target_date not in (current_date, tomorrow_date):
            raise SystemConfigurationError(
                message=f"Can only fetch today's or tomorrow's prices, not {target_date}"
            )

        try:
            # Fetch sensor data — today and tomorrow attributes live on the same entity
            sensor_data_all = self._fetch_sensor_attributes(self.entity)

            # Try both attribute sets on the single sensor
            for sensor_data, sensor_name in [
                (sensor_data_all, "today"),
                (sensor_data_all, "tomorrow"),
            ]:
                if not sensor_data:
                    continue

                prices = self._extract_prices_for_date(
                    sensor_data, target_date, sensor_name
                )
                if prices:
                    logger.debug(f"Found {target_date} prices in {sensor_name} sensor")
                    return prices

            # No prices found
            raise PriceDataUnavailableError(date=target_date)

        except Exception as e:
            if isinstance(e, PriceDataUnavailableError | SystemConfigurationError):
                raise
            raise PriceDataUnavailableError(
                date=target_date,
                message=f"Failed to get price data for {target_date}: {e}",
            ) from e

    def _fetch_sensor_attributes(self, entity_id: str) -> dict | None:
        """Fetch attributes from the specified Nordpool sensor entity.

        Args:
            entity_id: HA entity ID to fetch attributes from
        """
        try:
            if not entity_id:
                return None

            # Fetch sensor state with attributes using the entity ID directly
            response = self.ha_controller._api_request(
                "get", f"/api/states/{entity_id}"
            )
            if not response or "attributes" not in response:
                return None

            attributes: dict = response["attributes"]
            return attributes
        except Exception:
            return None

    def _extract_prices_for_date(
        self, sensor_attributes: dict | None, target_date: date, sensor_name: str
    ) -> list | None:
        """Extract prices for a specific date from sensor attributes.

        Tomorrow's prices are accepted only when the sensor confirms they are
        real: a timestamp-validated ``raw_tomorrow`` array, or a plain
        ``tomorrow`` array guarded by ``tomorrow_valid`` being true. Before
        Nordpool publishes next-day prices (~13:00 CET) the HACS sensor keeps
        ``tomorrow_valid`` false while its plain ``tomorrow`` array still
        mirrors today. Accepting that mirror caused issue #704: today's
        (VAT-inclusive) prices were cached as tomorrow, inflated by the VAT
        multiplier. When tomorrow is not yet confirmed we return None so the
        caller raises PriceDataUnavailableError and retries on a later cycle,
        matching every other price source. Prices are returned VAT-inclusive,
        as published.
        """
        if not sensor_attributes:
            return None

        try:
            # Prefer the timestamp-validated raw arrays.
            for raw_key in ["raw_today", "raw_tomorrow"]:
                raw_data = sensor_attributes.get(raw_key)
                if raw_data:
                    prices = self._parse_raw_data_for_date(raw_data, target_date)
                    if prices:
                        return prices

            # Fall back to the plain (timestamp-less) arrays.
            current_date = time_utils.today()
            tomorrow_date = current_date + timedelta(days=1)

            if target_date == current_date:
                prices = sensor_attributes.get("today")
            elif target_date == tomorrow_date and (
                sensor_attributes.get("tomorrow_valid") is True
            ):
                prices = sensor_attributes.get("tomorrow")
            else:
                prices = None

            if prices:
                return self._handle_dst_transitions(prices)

            return None

        except Exception:
            return None

    def _parse_raw_data_for_date(
        self, raw_data: list | None, target_date: date
    ) -> list | None:
        """Parse raw data and return prices if it matches target_date."""
        if not raw_data or not isinstance(raw_data, list) or not raw_data:
            return None

        try:
            # Parse first timestamp to determine the actual date
            first_entry = raw_data[0]
            start_time_str = first_entry.get("start")
            if not start_time_str:
                return None

            # Parse timestamp - handle timezone
            try:
                if start_time_str.endswith(("+02:00", "+01:00")):
                    start_time_str = start_time_str[:-6]
                start_time = datetime.fromisoformat(start_time_str)
            except ValueError:
                return None

            actual_date = start_time.date()

            # Only return prices if this raw data is for our target date
            if actual_date != target_date:
                return None

            # Extract prices
            prices = [float(entry["value"]) for entry in raw_data if "value" in entry]

            # Handle DST transitions
            return self._handle_dst_transitions(prices)

        except Exception:
            return None

    def _handle_dst_transitions(self, prices: list) -> list:
        """Handle DST transitions for quarterly resolution (92-100 periods).

        Nordpool provides quarterly prices (15-minute intervals):
        - Normal day: 96 periods (24 hours x 4)
        - DST spring (23h): 92 periods
        - DST fall (25h): 100 periods

        Returns prices as-is since Nordpool already provides quarterly resolution.
        """
        if not prices:
            return []

        # Validate quarterly period count (92-100 for DST variations)
        if 92 <= len(prices) <= 100:
            return prices
        else:
            # Unexpected count - fail fast instead of guessing
            raise PriceDataUnavailableError(
                message=f"Unexpected price count: {len(prices)} periods. Expected 92-100 for quarterly resolution with DST."
            )

    def _get_sensor_diagnostic_info(
        self, sensor_data: dict | None, sensor_name: str
    ) -> str:
        """Get simple diagnostic information about sensor data availability."""
        if not sensor_data:
            return "no data"

        info = []
        if sensor_data.get("today"):
            info.append("today array")
        if sensor_data.get("tomorrow"):
            info.append("tomorrow array")
        if sensor_data.get("raw_today"):
            info.append("raw_today")
        if sensor_data.get("raw_tomorrow"):
            info.append("raw_tomorrow")

        return ", ".join(info) if info else "no price data"

    def perform_health_check(self) -> dict:
        """Perform health check on Home Assistant source.

        Returns:
            dict: Health check result with status and checks
        """
        try:
            # Test fetching today's prices (accepts any count - DST may give 23/24/25)
            today_prices = self.get_prices_for_date(date.today())
            if today_prices:
                return {
                    "status": "OK",
                    "checks": [
                        {
                            "name": "HomeAssistantSource",
                            "status": "OK",
                            "error": None,
                            "value": f"Successfully fetched {len(today_prices)} prices for today",
                        }
                    ],
                }
            else:
                return {
                    "status": "ERROR",
                    "checks": [
                        {
                            "name": "HomeAssistantSource",
                            "status": "ERROR",
                            "error": "No price data available for today",
                        }
                    ],
                }
        except Exception as e:
            return {
                "status": "ERROR",
                "checks": [
                    {
                        "name": "HomeAssistantSource",
                        "status": "ERROR",
                        "error": f"Failed to fetch prices: {e}",
                    }
                ],
            }


class PriceManager:
    """Price manager for calculating buy/sell prices based on Nordpool prices.

    This class is responsible for calculating retail and sell-back prices
    based on raw Nordpool prices and pricing parameters.
    """

    def __init__(
        self,
        price_source: PriceSource,
        markup_rate: float,
        vat_multiplier: float,
        additional_costs: float,
        tax_reduction: float,
        area: str,
        spot_multiplier: float = 1.0,
        export_spot_multiplier: float = 1.0,
        grid_tariff_hourly: list[float] | None = None,
        grid_tariff_summer_hourly: list[float] | None = None,
        free_import_price: float = FREE_IMPORT_PRICE,
        free_import_window_source: (
            Callable[[datetime, datetime], list[CalendarWindow]] | None
        ) = None,
        power_down_window_source: (
            Callable[[datetime, datetime], list[CalendarWindow]] | None
        ) = None,
        export_vat_multiplier: float = 1.0,
        export_additional_costs: float = 0.0,
        export_time_windows: list[PriceAdjustmentWindow] | None = None,
        import_time_windows: list[PriceAdjustmentWindow] | None = None,
    ) -> None:
        """Initialize the price manager.

        Args:
            price_source: Source of raw Nordpool prices
            markup_rate: Markup rate applied to buy prices
            vat_multiplier: VAT multiplier applied to buy prices, and removed
                from the spot prices of a source whose prices_include_vat
            additional_costs: Additional fixed costs added to buy prices
            tax_reduction: Tax reduction applied to sell prices
            area: Price area code (e.g. "SE4", "NO1", "DK1")
            spot_multiplier: Multiplicative factor on spot buy price (1.0 = no adjustment)
            export_spot_multiplier: Multiplicative factor on spot sell price
            grid_tariff_hourly: 24 hourly grid fees (VAT-incl.) added to the
                buy price by local hour; empty/None = no time-of-day tariff
            grid_tariff_summer_hourly: 24 hourly grid fees used instead of
                grid_tariff_hourly in GRID_TARIFF_SUMMER_MONTHS; empty/None =
                grid_tariff_hourly applies all year
            free_import_price: Buy price for periods inside a free-import window
            free_import_window_source: Returns the free-import windows
                overlapping ``[start, end)``; None when no window source exists
            power_down_window_source: Returns the Octoplus Power Down joined
                session windows overlapping ``[start, end)``; None when no
                window source exists. Unlike the free-import windows, these
                are never applied to prices -- BatterySystemManager reads them
                back through get_power_down_windows() to build the optimizer's
                export-pulse and session-import-cap inputs.
            export_vat_multiplier: VAT multiplier applied to calculated export
                prices.
            export_additional_costs: Post-VAT export fees per kWh.
            export_time_windows: Local-time adjustments to calculated export prices.
            import_time_windows: Local-time adjustments to calculated buy prices.
        """
        self.price_source = price_source
        self.markup_rate = markup_rate
        self.vat_multiplier = vat_multiplier
        self.additional_costs = additional_costs
        self.tax_reduction = tax_reduction
        self.area = area
        self.spot_multiplier = spot_multiplier
        self.export_spot_multiplier = export_spot_multiplier
        self.grid_tariff_hourly = list(grid_tariff_hourly or [])
        self.grid_tariff_summer_hourly = list(grid_tariff_summer_hourly or [])
        self.export_vat_multiplier = export_vat_multiplier
        self.export_additional_costs = export_additional_costs
        self.export_time_windows = list(export_time_windows or [])
        self.import_time_windows = list(import_time_windows or [])
        self.free_import_price = free_import_price
        self._free_import_window_source = free_import_window_source
        self._power_down_window_source = power_down_window_source
        self._logger = logging.getLogger(__name__)

        # Free-import windows, replaced on every refresh_cache(). Kept outside
        # the price cache: bookings change during the day while rates do not.
        self._free_import_windows: list[CalendarWindow] = []
        self._free_import_window_error: Exception | None = None
        self._free_import_window_failing_since: datetime | None = None

        # Power Down session windows, replaced on every refresh_cache() the
        # same way -- but never composed into a price entry (see docstring).
        self._power_down_windows: list[CalendarWindow] = []
        self._power_down_window_error: Exception | None = None
        self._power_down_window_failing_since: datetime | None = None

        # Cache for today's prices
        self._today_prices: list[dict[str, Any]] | None = None
        self._today_date: date | None = None

        # Cache for tomorrow's prices
        self._tomorrow_prices: list[dict[str, Any]] | None = None
        self._tomorrow_date: date | None = None

    def clear_cache(self) -> None:
        """Clear cached price data.

        Must be called when pricing parameters (markup, VAT, additional costs)
        change, since cached prices were calculated with the old values.
        """
        self._today_prices = None
        self._today_date = None
        self._tomorrow_prices = None
        self._tomorrow_date = None

    def _calculate_buy_price(
        self,
        base_price: float,
        grid_tariff: float,
        target_date: date | None = None,
        period_index: int | None = None,
    ) -> float:
        """Calculate retail buy price from Nordpool base price.

        Args:
            base_price: Raw Nordpool price (VAT-exclusive)
            grid_tariff: Time-of-day grid fee for this period (VAT-inclusive)
            target_date: Date of the pricing period when applying windows
            period_index: Period within the date when applying windows

        Returns:
            Calculated retail price
        """
        spot_factor, amount = self._window_adjustments(
            self.import_time_windows if not self.price_source.prices_are_final else [],
            "Import",
            base_price,
            target_date,
            period_index,
        )
        result = (
            base_price * (self.spot_multiplier + spot_factor)
            + self.markup_rate
            + amount
        ) * self.vat_multiplier
        return result + self.additional_costs + grid_tariff

    def _grid_tariff_for_period(self, target_date: date, period: int) -> float:
        """Grid tariff for a period of target_date, by its local clock hour.

        period_start() counts real elapsed time, so on a DST day each period
        lands on its true wall-clock hour. The summer profile, when set,
        replaces the year-round one in GRID_TARIFF_SUMMER_MONTHS (by the
        period's own date). With no profile the fee is 0.0.
        """
        if not self.grid_tariff_hourly:
            return 0.0
        start = time_utils.period_start(target_date, period)
        if self.grid_tariff_summer_hourly and start.month in GRID_TARIFF_SUMMER_MONTHS:
            return self.grid_tariff_summer_hourly[start.hour]
        return self.grid_tariff_hourly[start.hour]

    @staticmethod
    def _window_adjustments(
        windows: list[PriceAdjustmentWindow],
        direction: str,
        base_price: float,
        target_date: date | None,
        period_index: int | None,
    ) -> tuple[float, float]:
        if not windows:
            return 0.0, 0.0
        if target_date is None or period_index is None:
            raise SystemConfigurationError(
                message=f"{direction} time-window calculations require an explicit date."
            )

        period_count = time_utils.get_period_count(target_date)
        if period_index < 0 or period_index >= period_count:
            raise SystemConfigurationError(
                message=(
                    f"{direction} time-window period index {period_index} is invalid "
                    f"for {target_date} ({period_count} periods)."
                )
            )

        local_start = time_utils.period_start(target_date, period_index)
        local_minute = local_start.hour * 60 + local_start.minute
        spot_factor = 0.0
        amount = 0.0

        for window in windows:
            if window.months and local_start.month not in window.months:
                continue

            start_minute = int(window.start[:2]) * 60 + int(window.start[3:])
            end_minute = int(window.end[:2]) * 60 + int(window.end[3:])
            if start_minute == end_minute:
                matches_time = True
            elif start_minute < end_minute:
                matches_time = start_minute <= local_minute < end_minute
            else:
                matches_time = local_minute >= start_minute or local_minute < end_minute

            if not matches_time:
                continue

            if window.op == "any":
                matches_spot = True
            elif window.op == "gt":
                matches_spot = base_price > window.threshold
            elif window.op == "ge":
                matches_spot = base_price >= window.threshold
            elif window.op == "eq":
                matches_spot = base_price == window.threshold
            elif window.op == "lt":
                matches_spot = base_price < window.threshold
            else:
                matches_spot = base_price <= window.threshold

            if matches_spot:
                spot_factor += window.spot_factor
                amount += window.amount

        return spot_factor, amount

    @staticmethod
    def _validate_window_period_alignment(
        target_date: date | None, raw_prices: list, direction: str
    ) -> None:
        if target_date is None:
            raise SystemConfigurationError(
                message=f"{direction} time-window calculations from raw prices require an explicit date."
            )

        # A short or partial source response is missing data, not a bad
        # configuration: callers that tolerate unavailable prices must see it
        # as such, the same as they would without any windows configured.
        expected_periods = time_utils.get_period_count(target_date)
        if len(raw_prices) != expected_periods:
            raise PriceDataUnavailableError(
                date=target_date,
                message=(
                    f"{direction} time windows for {target_date} require exactly "
                    f"{expected_periods} periods, got {len(raw_prices)}."
                ),
            )

    def _calculate_sell_price(
        self,
        base_price: float,
        target_date: date | None = None,
        period_index: int | None = None,
    ) -> float:
        """Calculate sell-back price from Nordpool base price.

        Args:
            base_price: Raw Nordpool price (VAT-exclusive)

        Returns:
            Calculated sell-back price
        """
        if self.price_source.prices_are_final:
            return base_price * self.export_spot_multiplier + self.tax_reduction

        spot_factor, amount = self._window_adjustments(
            self.export_time_windows, "Export", base_price, target_date, period_index
        )
        return (
            base_price * (self.export_spot_multiplier + spot_factor)
            + self.tax_reduction
            + amount
        ) * self.export_vat_multiplier + self.export_additional_costs

    def get_price_data(self, target_date: date | None = None) -> list:
        """Get formatted price data for the specified date.

        Args:
            target_date: Date to get prices for (default: today)

        Returns:
            List of dictionaries with timestamp, price, buyPrice, and sellPrice

        Raises:
            ValueError: If prices are not available
        """
        if target_date is None:
            target_date = time_utils.today()

        # Use cached values for today if available
        if target_date == time_utils.today():
            cached_today = self._cached_today_prices()
            if cached_today is not None:
                return cached_today

        # Use cached values for tomorrow if available. The after-midnight case
        # (target_date is now "today" but still sits in the _tomorrow_* slot)
        # is handled by _cached_today_prices() above, which promotes it.
        if target_date == time_utils.today() + timedelta(days=1):
            cached_tomorrow = self._cached_tomorrow_prices()
            if cached_tomorrow is not None:
                return cached_tomorrow

        return self._fetch_price_data(target_date)

    def _fetch_price_data(self, target_date: date) -> list:
        """Fetch target_date's prices from the source and cache them.

        get_price_data() without the cache check. refresh_cache() calls it
        directly so a cached day follows the source.
        """
        try:
            # Get raw prices from the source
            raw_prices = self.price_source.get_prices_for_date(target_date)

            # Check for separate sell/export prices (e.g., Octopus Energy)
            direct_sell_prices = self.price_source.get_sell_prices_for_date(target_date)
            if not self.price_source.prices_are_final:
                if self.import_time_windows:
                    self._validate_window_period_alignment(
                        target_date, raw_prices, "Import"
                    )
                if direct_sell_prices is None and self.export_time_windows:
                    self._validate_window_period_alignment(
                        target_date, raw_prices, "Export"
                    )

            # Some import/export tariff combinations project import prices
            # further ahead than export prices, so the sell list can stop short
            # of the buy list. Keep only the periods both lists cover, so the
            # day ends early instead of failing outright. The next
            # refresh_cache() picks up the rest once the source has it.
            if direct_sell_prices is not None and len(direct_sell_prices) < len(
                raw_prices
            ):
                self._logger.warning(
                    "Only %d of %d sell prices available for %s, "
                    "trimming buy prices to match",
                    len(direct_sell_prices),
                    len(raw_prices),
                    target_date,
                )
                raw_prices = raw_prices[: len(direct_sell_prices)]

            # Normalise to VAT-exclusive spot with the configured multiplier
            # -- the same one _calculate_buy_price re-applies (#903).
            if self.price_source.prices_include_vat:
                # Binary division can move a decimal tariff across an exact window threshold.
                vat = Decimal(str(self.vat_multiplier))
                raw_prices = [float(Decimal(str(price)) / vat) for price in raw_prices]

            # Format prices with timestamp and calculations
            price_data = []
            base_timestamp = datetime.combine(target_date, datetime.min.time())
            period_hours = self.price_source.period_duration_hours

            for index, price in enumerate(raw_prices):
                timestamp = base_timestamp + timedelta(hours=index * period_hours)

                if direct_sell_prices is not None:
                    sell_price = direct_sell_prices[index]
                else:
                    sell_price = self._calculate_sell_price(price, target_date, index)

                buy_price = (
                    price
                    if self.price_source.prices_are_final
                    else self._calculate_buy_price(
                        price,
                        self._grid_tariff_for_period(target_date, index),
                        target_date,
                        index,
                    )
                )

                price_entry = {
                    "timestamp": timestamp.strftime("%Y-%m-%d %H:%M"),
                    "price": price,
                    "buyPrice": buy_price,
                    "sellPrice": sell_price,
                }
                price_data.append(price_entry)

            # Cache today's prices
            today = time_utils.today()
            tomorrow = today + timedelta(days=1)

            if target_date == today:
                self._today_prices = price_data
                self._today_date = target_date
            elif target_date == tomorrow:
                self._tomorrow_prices = price_data
                self._tomorrow_date = target_date

            return self._with_free_import_windows(price_data, target_date)

        except Exception as e:
            if isinstance(e, PriceDataUnavailableError | SystemConfigurationError):
                raise  # Re-raise specific exceptions as-is
            raise PriceDataUnavailableError(
                message=f"Failed to get price data: {e}"
            ) from e

    def get_today_prices(self) -> list:
        """Get prices for the current day.

        Returns:
            List of price entries for today
        """
        return self.get_price_data(time_utils.today())

    def get_tomorrow_prices(self) -> list:
        """Get prices for the next day.

        Returns:
            List of price entries for tomorrow, or empty list if not yet available
        """
        tomorrow = time_utils.today() + timedelta(days=1)
        try:
            return self.get_price_data(tomorrow)
        except (ValueError, PriceDataUnavailableError):
            return []  # Return empty list instead of raising error

    def get_cached_today_prices(self) -> list:
        """Today's price entries if already cached, else an empty list.

        Unlike get_today_prices(), this never triggers a fetch. The quarterly
        optimizer reads prices through here so a slow or failing price source
        can never block or skip the per-period hardware write (#709). The
        cache is kept warm by refresh_cache(), run off the critical path.
        """
        cached = self._cached_today_prices()
        return cached if cached is not None else []

    def get_cached_tomorrow_prices(self) -> list:
        """Tomorrow's price entries if already cached, else an empty list.

        Never fetches — see get_cached_today_prices().
        """
        cached = self._cached_tomorrow_prices()
        return cached if cached is not None else []

    def _tomorrow_publication_reached(self) -> bool:
        """Whether the active market has published tomorrow's day-ahead prices.

        Compared against the source's declared TOMORROW_EARLIEST on the day
        before tomorrow, in that market's own timezone. The date matters: just
        after midnight east of the market it is still the previous evening
        there, past the time of day but ~12 h before publication (#902).
        """
        hour, minute, tzname = self.price_source.TOMORROW_EARLIEST
        tomorrow = time_utils.today() + timedelta(days=1)
        publication = datetime.combine(
            tomorrow - timedelta(days=1), time(hour, minute), tzinfo=ZoneInfo(tzname)
        )
        return time_utils.now() >= publication

    def refresh_cache(self) -> None:
        """Populate the today/tomorrow price cache off the optimizer's path.

        Called by the dedicated refresh scheduler job and once synchronously
        at startup. Every failure is swallowed: the optimizer reads whatever
        is cached via get_cached_*_prices() and never fetches on its own
        thread (#709). Each call re-fetches the day even when it is cached
        complete: a source can replace a complete day (a forecast sensor
        swapping in confirmed prices, a market correction), and the cache
        must follow it (#902). Tomorrow is skipped until the market's
        publication time to avoid pointless calls against a sometimes-flaky
        HA integration.

        Free-import and Power Down windows are re-fetched on every call
        regardless, since a booking can change after the day's prices are
        cached.
        """
        today = time_utils.today()
        self._refresh_free_import_windows(today)
        self._refresh_power_down_windows(today)

        # _fetch_price_data writes the cache only after a successful build, so
        # a failed fetch keeps the previously cached day.
        try:
            self._fetch_price_data(today)
        except Exception as e:
            self._logger.warning("Price refresh: today's prices unavailable: %s", e)

        if self._tomorrow_publication_reached():
            try:
                self._fetch_price_data(today + timedelta(days=1))
            except Exception as e:
                self._logger.debug(
                    "Price refresh: tomorrow's prices not yet available: %s", e
                )

    def _refresh_free_import_windows(self, today: date) -> None:
        """Replace the free-import windows for today and tomorrow.

        A failed fetch keeps the previous windows and is surfaced by
        check_health() rather than raised, so a flaky calendar can never
        block a price refresh (#709).
        """
        if self._free_import_window_source is None:
            return
        tz = time_utils.TIMEZONE
        start = datetime.combine(today, datetime.min.time(), tzinfo=tz)
        end = datetime.combine(
            today + timedelta(days=2), datetime.min.time(), tzinfo=tz
        )
        try:
            self._free_import_windows = self._free_import_window_source(start, end)
        except Exception as e:
            self._logger.warning(
                "Price refresh: free import windows unavailable, keeping %d "
                "previous window(s): %s",
                len(self._free_import_windows),
                e,
            )
            self._free_import_window_error = e
            if self._free_import_window_failing_since is None:
                self._free_import_window_failing_since = time_utils.now()
            return
        self._free_import_window_error = None
        self._free_import_window_failing_since = None

    def _refresh_power_down_windows(self, today: date) -> None:
        """Replace the Power Down session windows for today and tomorrow.

        Same "keep the previous list on failure" rule as
        _refresh_free_import_windows, and for the same reason (#709): a flaky
        calendar must never block a price refresh.
        """
        if self._power_down_window_source is None:
            return
        tz = time_utils.TIMEZONE
        start = datetime.combine(today, datetime.min.time(), tzinfo=tz)
        end = datetime.combine(
            today + timedelta(days=2), datetime.min.time(), tzinfo=tz
        )
        try:
            self._power_down_windows = self._power_down_window_source(start, end)
        except Exception as e:
            self._logger.warning(
                "Price refresh: Power Down session windows unavailable, "
                "keeping %d previous window(s): %s",
                len(self._power_down_windows),
                e,
            )
            self._power_down_window_error = e
            if self._power_down_window_failing_since is None:
                self._power_down_window_failing_since = time_utils.now()
            return
        self._power_down_window_error = None
        self._power_down_window_failing_since = None

    def get_power_down_windows(self) -> list[CalendarWindow]:
        """The Power Down session windows from the most recent refresh_cache().

        Never applied to prices (see __init__'s power_down_window_source
        docstring) -- BatterySystemManager reads this to build the
        optimizer's export-pulse and session-import-cap inputs.
        """
        return list(self._power_down_windows)

    def _with_free_import_windows(self, entries: list, day: date) -> list:
        """Overlay the current free-import windows onto one day's entries."""
        return apply_free_import_windows(
            entries, day, self._free_import_windows, self.free_import_price
        )

    def get_prices(self, target_date: date | None = None) -> list:
        """Get raw price data for a specified date.

        This is a compatibility method for existing code.

        Args:
            target_date: Date to get prices for (default: today)

        Returns:
            List of price entries
        """
        return self.get_price_data(target_date)

    def get_buy_prices(
        self,
        target_date: date | None = None,
        raw_prices: list | None = None,
    ) -> list:
        """Get buy prices for the specified date or from raw prices.

        Args:
            target_date: Date to get prices for (default: today)
            raw_prices: Optional list of raw prices to calculate buy prices from

        Returns:
            List of buy prices
        """
        if raw_prices is not None:
            if self.grid_tariff_hourly:
                raise ValueError(
                    "raw_prices cannot be priced with a grid tariff profile; "
                    "pass target_date instead"
                )
            if self.import_time_windows and not self.price_source.prices_are_final:
                self._validate_window_period_alignment(
                    target_date, raw_prices, "Import"
                )
            return [
                self._calculate_buy_price(price, 0.0, target_date, index)
                for index, price in enumerate(raw_prices)
            ]
        else:
            # Get buy prices from the price data for the specified date
            price_data = self.get_price_data(target_date)
            return [entry["buyPrice"] for entry in price_data]

    def get_sell_prices(
        self,
        target_date: date | None = None,
        raw_prices: list | None = None,
    ) -> list:
        """Get sell prices for the specified date or from raw prices.

        Args:
            target_date: Date to get prices for (default: today)
            raw_prices: Optional list of raw prices to calculate sell prices from

        Returns:
            List of sell prices
        """
        if raw_prices is not None:
            if self.export_time_windows and not self.price_source.prices_are_final:
                self._validate_window_period_alignment(
                    target_date, raw_prices, "Export"
                )
            return [
                self._calculate_sell_price(price, target_date, index)
                for index, price in enumerate(raw_prices)
            ]
        else:
            # Get sell prices from the price data for the specified date
            price_data = self.get_price_data(target_date)
            return [entry["sellPrice"] for entry in price_data]

    def get_available_prices(self) -> tuple[list[float], list[float]]:
        """Get all available prices starting at today 00:00.

        All sources provide 96 quarterly (15-minute) periods per day.
        Automatically tries tomorrow, falls back to today only.

        Returns:
            (buy_prices, sell_prices) tuple where:
            - Index 0 = today 00:00
            - Length: 96 (today only) or 192 (today + tomorrow)
        """
        today = time_utils.today()
        tomorrow = today + timedelta(days=1)

        # Get today's quarterly prices (already quarterly resolution from Nordpool)
        buy_prices = self.get_buy_prices(target_date=today)
        sell_prices = self.get_sell_prices(target_date=today)

        # Tomorrow's index 0 must land on tomorrow 00:00, so a today cut short
        # by missing sell prices is never extended.
        if len(buy_prices) < time_utils.get_period_count(today):
            logger.info(
                "Today's prices end early (%d periods), not extending with tomorrow",
                len(buy_prices),
            )
            return (buy_prices, sell_prices)

        # Try tomorrow (full day from 00:00)
        # Fetch price data once and extract both buy and sell to avoid duplicate API calls
        try:
            tomorrow_price_data = self.get_price_data(target_date=tomorrow)
            tomorrow_buy = [entry["buyPrice"] for entry in tomorrow_price_data]
            tomorrow_sell = [entry["sellPrice"] for entry in tomorrow_price_data]

            # Concatenate if tomorrow available
            buy_prices = buy_prices + tomorrow_buy
            sell_prices = sell_prices + tomorrow_sell

            logger.info(
                "Got prices for today + tomorrow (%d + %d periods)",
                len(buy_prices) - len(tomorrow_buy),
                len(tomorrow_buy),
            )
        except Exception as e:
            # Tomorrow not available - just use today
            logger.info(
                "Tomorrow prices not available (%s), using today only (%d periods)",
                str(e),
                len(buy_prices),
            )

        return (buy_prices, sell_prices)

    @property
    def buy_prices(self) -> list:
        """Buy prices for today."""
        return self.get_buy_prices()

    @property
    def sell_prices(self) -> list:
        """Sell prices for today."""
        return self.get_sell_prices()

    def log_price_information(self, title: str | None = None) -> None:
        """Log a formatted table of current price information.

        Args:
            title: Optional title for the price table
        """
        try:
            prices = self.get_price_data()
            if not prices:
                self._logger.warning("No prices available to log")
                return

            # Set default title if none provided
            if title is None:
                title = "Today's Electricity Prices"

            price_data = f"\n{title}:\n"
            price_data += "-" * 50 + "\n"
            price_data += "Time   | Base Price     | Buy Price     | Sell Price\n"
            price_data += "-" * 50 + "\n"

            for entry in prices:
                time_str = entry["timestamp"].split()[1][:5]
                price_str = f"{time_str}  | {entry['price']:.4f}        | "
                buy_str = f"{entry['buyPrice']:.4f}       | "
                sell_str = f"{entry['sellPrice']:.4f}\n"
                price_data += price_str + buy_str + sell_str

            self._logger.info(price_data)
        except Exception as e:
            self._logger.warning(f"Failed to log price information: {e}")

    def _cached_today_prices(self) -> list | None:
        """Return today's cached price entries, or None if the cache is cold.

        The single funnel for every today-cache read — get_price_data() and the
        cache-only accessors the optimizer uses (#709) both go through here.
        After midnight rollover, yesterday's "tomorrow" fetch IS today's data
        but still sits in the _tomorrow_* slot; promote it into the today slot
        (before the next tomorrow fetch overwrites it) so the read succeeds
        without waiting for refresh_cache() to run — the quarterly optimizer
        fires at :00 and the refresh job only at :05.

        Free-import windows are overlaid here, on the way out, so the cache
        itself always holds raw rates.
        """
        today = time_utils.today()
        if self._today_date == today and self._today_prices is not None:
            return self._with_free_import_windows(self._today_prices, today)
        if self._tomorrow_date == today and self._tomorrow_prices is not None:
            self._today_prices = self._tomorrow_prices
            self._today_date = today
            return self._with_free_import_windows(self._today_prices, today)
        return None

    def _cached_tomorrow_prices(self) -> list | None:
        """Return tomorrow's cached price entries, or None if the cache is cold.

        Free-import windows are overlaid on the way out, as for today.
        """
        tomorrow = time_utils.today() + timedelta(days=1)
        if self._tomorrow_date == tomorrow and self._tomorrow_prices is not None:
            return self._with_free_import_windows(self._tomorrow_prices, tomorrow)
        return None

    def check_health(self) -> list:
        """Check price management capabilities."""
        return [*self._check_price_health(), *self._check_free_import_health()]

    def _check_free_import_health(self) -> list:
        """Report a failing free-import window fetch; nothing while it works.

        Today's prices stay usable without the windows, so this is optional:
        WARNING at first, ERROR once the failure outlives two refresh cycles.
        """
        if self._free_import_window_error is None:
            return []
        assert self._free_import_window_failing_since is not None
        persisted = time_utils.now() - self._free_import_window_failing_since
        status = "ERROR" if persisted > FREE_IMPORT_WINDOW_ERROR_AFTER else "WARNING"
        return [
            {
                "name": "Octoplus Free Import Windows",
                "description": "Reads free power windows from the Octoplus calendar",
                "required": False,
                "status": status,
                "checks": [
                    {
                        "name": "Octoplus Free Power Calendar",
                        "status": status,
                        "error": (
                            "Free power windows may be missing from the plan: "
                            f"{self._free_import_window_error}"
                        ),
                        "value": "N/A",
                    }
                ],
                "last_run": datetime.now().isoformat(),
            }
        ]

    def _check_price_health(self) -> list:
        """Check that today's electricity prices are available."""

        price_check = {
            "name": "Electricity Price Data",
            "description": "Retrieves electricity prices for optimization",
            "required": True,
            "status": "UNKNOWN",
            "checks": [],
            "last_run": datetime.now().isoformat(),
        }

        # Today's prices already in hand answer the only question this check
        # asks — can we optimize? Every source implements perform_health_check()
        # as a live fetch of today, so probing again would re-request data that
        # changes once a day, on a five-minute schedule. That is what turned a
        # transient upstream failure into a daily error/recovery banner (#662).
        # A cold cache (startup, date rollover, or clear_cache() after a
        # settings or provider change) still probes for real, below.
        cached_today = self._cached_today_prices()
        if cached_today is not None:
            price_check.update(
                {
                    "status": "OK",
                    "checks": [
                        {
                            "name": "Electricity Prices",
                            "status": "OK",
                            "error": None,
                            "value": f"{len(cached_today)} prices available for today",
                        }
                    ],
                }
            )
            return [price_check]

        # Get health check from price source
        try:
            source_health = self.price_source.perform_health_check()
            price_check.update(
                {
                    "status": source_health["status"],
                    "checks": source_health["checks"],
                }
            )
            return [price_check]
        except Exception as e:
            price_check.update(
                {
                    "status": "ERROR",
                    "checks": [
                        {
                            "name": "Price Source Health Check",
                            "status": "ERROR",
                            "error": f"Health check failed: {e}",
                            "value": "N/A",
                        }
                    ],
                }
            )
            return [price_check]
