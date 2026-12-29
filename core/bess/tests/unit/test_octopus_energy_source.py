"""
Test the OctopusEnergySource implementation.
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from core.bess import time_utils
from core.bess.exceptions import PriceDataUnavailableError, SystemConfigurationError
from core.bess.octopus_energy_source import OctopusEnergySource
from core.bess.price_manager import MockSource, PriceManager
from core.bess.settings import PriceAdjustmentWindow


def _make_rates(target_date, count=48, base_value=0.20, export=False):
    """Create mock Octopus rate entries for a given date.

    Args:
        target_date: Date to create rates for
        count: Number of 30-minute periods
        base_value: Base price value
        export: If True, use lower values typical of export rates

    Returns:
        List of rate dicts with start, end, and value_inc_vat
    """
    rates = []
    for i in range(count):
        # Real elapsed half-hours from local midnight, so a DST day yields 46/50
        # rates that stay on target_date instead of spilling onto the next date.
        midnight = datetime.combine(
            target_date, datetime.min.time(), tzinfo=time_utils.TIMEZONE
        ).astimezone(UTC)
        start = (midnight + timedelta(minutes=30 * i)).astimezone(time_utils.TIMEZONE)
        end = (midnight + timedelta(minutes=30 * (i + 1))).astimezone(
            time_utils.TIMEZONE
        )
        value = (
            (base_value + i * 0.01) if not export else (base_value * 0.3 + i * 0.005)
        )
        rates.append(
            {
                "start": start.isoformat(),
                "end": end.isoformat(),
                "value_inc_vat": value,
            }
        )
    return rates


def _make_ha_controller(import_rates, export_rates=None):
    """Create a mock HA controller that returns rates for given entity IDs.

    Args:
        import_rates: Rates to return for import entities
        export_rates: Rates to return for export entities (optional)
    """
    controller = MagicMock()

    def api_request(method, path):
        if "import_today" in path or "import_tomorrow" in path:
            return {"attributes": {"rates": import_rates}}
        if "export_today" in path or "export_tomorrow" in path:
            if export_rates is not None:
                return {"attributes": {"rates": export_rates}}
            return {"attributes": {}}
        return {}

    controller._api_request = MagicMock(side_effect=api_request)
    return controller


def _make_source(controller):
    """Create an OctopusEnergySource with standard test entity IDs."""
    return OctopusEnergySource(
        ha_controller=controller,
        import_today_entity="event.octopus_import_today",
        import_tomorrow_entity="event.octopus_import_tomorrow",
        export_today_entity="event.octopus_export_today",
        export_tomorrow_entity="event.octopus_export_tomorrow",
    )


class TestOctopusEnergySourceProperties:
    """Test basic properties of OctopusEnergySource."""

    def test_period_duration_hours_is_quarterly(self):
        controller = MagicMock()
        source = _make_source(controller)
        assert source.period_duration_hours == 0.25

    def test_default_price_source_period_duration_is_quarter(self):
        """Verify the base PriceSource default is 0.25 (Nordpool)."""
        mock = MockSource([1.0])
        assert mock.period_duration_hours == 0.25


class TestImportRateFetching:
    """Test fetching import rates from Octopus Energy entities."""

    def test_fetch_today_import_rates(self):
        today = time_utils.today()
        rates = _make_rates(today)
        controller = _make_ha_controller(rates)
        source = _make_source(controller)

        prices = source.get_prices_for_date(today)

        # 48 half-hourly rates expanded to 96 quarterly periods
        assert len(prices) == 96
        # Each raw rate is duplicated: indices 0,1 from rate 0; indices 94,95 from rate 47
        assert prices[0] == rates[0]["value_inc_vat"]
        assert prices[1] == rates[0]["value_inc_vat"]
        assert prices[94] == rates[47]["value_inc_vat"]
        assert prices[95] == rates[47]["value_inc_vat"]

    def test_fetch_tomorrow_import_rates(self):
        tomorrow = time_utils.today() + timedelta(days=1)
        expected_quarterly = time_utils.get_period_count(tomorrow)
        expected_raw = expected_quarterly // 2
        rates = _make_rates(tomorrow, count=expected_raw)
        controller = _make_ha_controller(rates)
        source = _make_source(controller)

        prices = source.get_prices_for_date(tomorrow)

        assert len(prices) == expected_quarterly

    def test_rejects_date_beyond_tomorrow(self):
        day_after = time_utils.today() + timedelta(days=2)
        controller = MagicMock()
        source = _make_source(controller)

        with pytest.raises(SystemConfigurationError):
            source.get_prices_for_date(day_after)

    def test_too_few_rates_raises_error(self):
        """Rates below minimum threshold should fail validation."""
        today = time_utils.today()
        rates = _make_rates(today, count=20)  # Well below minimum of 46
        controller = _make_ha_controller(rates)
        source = _make_source(controller)

        with pytest.raises(PriceDataUnavailableError):
            source.get_prices_for_date(today)

    def test_partial_rates_accepted(self):
        """46-47 rates should be accepted (Octopus publishes incrementally)."""
        today = time_utils.today()
        for count in (46, 47):
            rates = _make_rates(today, count=count)
            controller = _make_ha_controller(rates)
            source = _make_source(controller)

            prices = source.get_prices_for_date(today)
            # Each raw rate is expanded to 2 quarterly periods
            assert len(prices) == count * 2

    def test_too_many_rates_raises_error(self):
        """More rates than expected for a single date should fail validation."""
        today = time_utils.today()
        expected_raw = time_utils.get_period_count(today) // 2
        rates = _make_rates(today, count=expected_raw)
        # Add duplicate rates that also fall on today to exceed expected_raw
        extra = _make_rates(today, count=2, base_value=0.50)
        # Adjust extra start times to be within the same day but unique
        for i, rate in enumerate(extra):
            start = datetime.combine(today, datetime.min.time()) + timedelta(
                minutes=15 * i
            )
            rate["start"] = start.isoformat()
            rate["end"] = (start + timedelta(minutes=15)).isoformat()
        all_rates = rates + extra
        controller = _make_ha_controller(all_rates)
        source = _make_source(controller)

        with pytest.raises(PriceDataUnavailableError):
            source.get_prices_for_date(today)

    def test_no_rates_attribute_raises_error(self):
        today = time_utils.today()
        controller = MagicMock()
        controller._api_request = MagicMock(
            return_value={"attributes": {"no_rates_key": []}}
        )
        source = _make_source(controller)

        with pytest.raises(PriceDataUnavailableError):
            source.get_prices_for_date(today)

    def test_api_failure_raises_error(self):
        today = time_utils.today()
        controller = MagicMock()
        controller._api_request = MagicMock(side_effect=ConnectionError("timeout"))
        source = _make_source(controller)

        with pytest.raises(PriceDataUnavailableError):
            source.get_prices_for_date(today)


class TestExportRateFetching:
    """Test fetching export/sell rates from Octopus Energy entities."""

    def test_fetch_export_rates(self):
        today = time_utils.today()
        import_rates = _make_rates(today)
        export_rates = _make_rates(today, export=True)
        controller = _make_ha_controller(import_rates, export_rates)
        source = _make_source(controller)

        sell_prices = source.get_sell_prices_for_date(today)

        assert sell_prices is not None
        assert len(sell_prices) == 96
        # Each raw rate is duplicated into two quarterly periods
        assert sell_prices[0] == export_rates[0]["value_inc_vat"]
        assert sell_prices[1] == export_rates[0]["value_inc_vat"]

    def test_no_export_entity_returns_none(self):
        today = time_utils.today()
        controller = MagicMock()
        source = OctopusEnergySource(
            ha_controller=controller,
            import_today_entity="event.import_today",
            import_tomorrow_entity="event.import_tomorrow",
            export_today_entity="",
            export_tomorrow_entity="",
        )

        assert source.get_sell_prices_for_date(today) is None

    def test_export_failure_raises(self) -> None:
        """None means no export tariff, so a failed fetch must not look like it."""
        today = time_utils.today()
        controller = MagicMock()
        controller._api_request = MagicMock(side_effect=ConnectionError("timeout"))
        source = _make_source(controller)

        with pytest.raises(PriceDataUnavailableError):
            source.get_sell_prices_for_date(today)

    def test_default_get_sell_prices_for_date_returns_none(self):
        """Base PriceSource returns None for sell prices."""
        mock = MockSource([1.0])
        assert mock.get_sell_prices_for_date(time_utils.today()) is None


IMPORT_TODAY = "event.octopus_import_today"
IMPORT_TOMORROW = "event.octopus_import_tomorrow"
EXPORT_TODAY = "event.octopus_export_today"
EXPORT_TOMORROW = "event.octopus_export_tomorrow"


def _price_manager_reading(rate_cards: dict[str, list[dict]]) -> PriceManager:
    """Build a PriceManager over HA day-rate entities a test can publish to."""
    controller = MagicMock()
    controller._api_request = MagicMock(
        side_effect=lambda _method, path: {
            "attributes": {"rates": rate_cards[path.rsplit("/", 1)[-1]]}
        }
    )
    return PriceManager(
        _make_source(controller),
        markup_rate=0,
        vat_multiplier=1,
        additional_costs=0,
        tax_reduction=0,
        area="UK",
    )


class TestExportRatesLaggingImport:
    """A fixed import tariff is known days ahead; Agile export is published daily."""

    def test_tomorrow_waits_for_export_rates_instead_of_copying_import(self) -> None:
        today = time_utils.today()
        tomorrow = today + timedelta(days=1)
        export_rates = _make_rates(tomorrow, export=True)
        rate_cards = {
            IMPORT_TODAY: _make_rates(today),
            EXPORT_TODAY: _make_rates(today, export=True),
            IMPORT_TOMORROW: _make_rates(tomorrow),
            EXPORT_TOMORROW: [],
        }
        price_manager = _price_manager_reading(rate_cards)

        buy, sell = price_manager.get_available_prices()

        assert len(buy) == len(sell) == time_utils.get_period_count(today)

        rate_cards[EXPORT_TOMORROW] = export_rates
        _, sell = price_manager.get_available_prices()

        tomorrow_periods = time_utils.get_period_count(tomorrow)
        assert sell[-tomorrow_periods:] == [
            rate["value_inc_vat"] for rate in export_rates for _ in range(2)
        ]

    def test_short_today_survives_an_export_outage(self) -> None:
        today = time_utils.today()
        rate_cards = {
            IMPORT_TODAY: _make_rates(today),
            EXPORT_TODAY: _make_rates(today, count=46, export=True),
            IMPORT_TOMORROW: [],
            EXPORT_TOMORROW: [],
        }
        price_manager = _price_manager_reading(rate_cards)
        price_manager.refresh_cache()
        short_day = price_manager.get_cached_today_prices()

        rate_cards[EXPORT_TODAY] = []
        price_manager.refresh_cache()

        assert price_manager.get_cached_today_prices() == short_day

    def test_today_without_export_rates_is_unavailable(self) -> None:
        today = time_utils.today()
        price_manager = _price_manager_reading(
            {IMPORT_TODAY: _make_rates(today), EXPORT_TODAY: []}
        )

        with pytest.raises(PriceDataUnavailableError):
            price_manager.get_price_data(today)


class TestDateFilteringAndSorting:
    """Test rate filtering by date and chronological sorting."""

    def test_filters_rates_by_date(self):
        """Only rates matching the target date should be included."""
        today = time_utils.today()
        tomorrow = today + timedelta(days=1)

        # Mix rates from today and tomorrow
        today_rates = _make_rates(today)
        tomorrow_rates = _make_rates(tomorrow, count=10)
        mixed_rates = today_rates + tomorrow_rates

        controller = _make_ha_controller(mixed_rates)
        source = _make_source(controller)

        prices = source.get_prices_for_date(today)
        assert len(prices) == 96  # 48 raw rates expanded to 96 quarterly

    def test_sorts_rates_chronologically(self):
        """Rates should be sorted by start time regardless of input order."""
        today = time_utils.today()
        rates = _make_rates(today)
        # Reverse the order
        rates.reverse()

        controller = _make_ha_controller(rates)
        source = _make_source(controller)

        prices = source.get_prices_for_date(today)
        assert len(prices) == 96
        # First price should be the midnight rate (lowest index), duplicated
        assert prices[0] == 0.20  # base_value for index 0
        assert prices[1] == 0.20  # same rate, second quarterly period


class TestHealthCheck:
    """Test health check functionality."""

    def test_healthy_source(self):
        today = time_utils.today()
        import_rates = _make_rates(today)
        export_rates = _make_rates(today, export=True)
        controller = _make_ha_controller(import_rates, export_rates)
        source = _make_source(controller)

        result = source.perform_health_check()

        assert result["status"] == "OK"
        assert len(result["checks"]) == 2
        assert result["checks"][0]["status"] == "OK"
        assert result["checks"][1]["status"] == "OK"

    def test_unhealthy_import(self):
        controller = MagicMock()
        controller._api_request = MagicMock(side_effect=ConnectionError("down"))
        source = _make_source(controller)

        result = source.perform_health_check()

        assert result["status"] == "ERROR"
        assert result["checks"][0]["status"] == "ERROR"

    def test_missing_export_rates_warn(self) -> None:
        today = time_utils.today()
        controller = _make_ha_controller(_make_rates(today), export_rates=[])
        source = _make_source(controller)

        result = source.perform_health_check()

        assert result["status"] == "WARNING"
        assert result["checks"][1]["status"] == "WARNING"


class TestPriceManagerIntegration:
    """Test OctopusEnergySource integration with PriceManager."""

    def test_price_manager_uses_direct_sell_prices(self):
        """When source provides sell prices, PriceManager should use them directly."""
        today = time_utils.today()
        import_rates = _make_rates(today)
        export_rates = _make_rates(today, export=True)
        controller = _make_ha_controller(import_rates, export_rates)
        source = _make_source(controller)

        pm = PriceManager(
            price_source=source,
            markup_rate=0.0,
            vat_multiplier=1.0,
            additional_costs=0.0,
            tax_reduction=0.0,
            area="UK",
            export_vat_multiplier=1.21,
            export_additional_costs=-0.02,
            export_time_windows=[
                PriceAdjustmentWindow("06:00", "22:00", spot_factor=0.5)
            ],
        )

        price_data = pm.get_price_data(today)

        assert len(price_data) == 96
        # Sell price should come directly from export rates (duplicated for quarterly)
        assert price_data[0]["sellPrice"] == export_rates[0]["value_inc_vat"]
        assert price_data[1]["sellPrice"] == export_rates[0]["value_inc_vat"]
        # Buy price should still be calculated from import rates
        assert price_data[0]["buyPrice"] == import_rates[0]["value_inc_vat"]

    def test_price_manager_timestamps_use_quarter_hour_spacing(self):
        """Timestamps should be 15 minutes apart (quarterly resolution)."""
        today = time_utils.today()
        rates = _make_rates(today)
        controller = _make_ha_controller(rates, _make_rates(today, export=True))
        source = _make_source(controller)

        pm = PriceManager(
            price_source=source,
            markup_rate=0.0,
            vat_multiplier=1.0,
            additional_costs=0.0,
            tax_reduction=0.0,
            area="UK",
        )

        price_data = pm.get_price_data(today)

        # 15-minute spacing: 00:00, 00:15, 00:30, 00:45
        assert price_data[0]["timestamp"].endswith("00:00")
        assert price_data[1]["timestamp"].endswith("00:15")
        assert price_data[2]["timestamp"].endswith("00:30")
        assert price_data[3]["timestamp"].endswith("00:45")

    def test_price_manager_fallback_sell_without_export(self):
        """Without export entity, sell price should use calculated formula."""
        today = time_utils.today()
        rates = _make_rates(today)
        controller = _make_ha_controller(rates)

        source = OctopusEnergySource(
            ha_controller=controller,
            import_today_entity="event.octopus_import_today",
            import_tomorrow_entity="event.octopus_import_tomorrow",
            export_today_entity="",
            export_tomorrow_entity="",
        )

        tax_reduction = 0.05
        pm = PriceManager(
            price_source=source,
            markup_rate=0.0,
            vat_multiplier=1.0,
            additional_costs=0.0,
            tax_reduction=tax_reduction,
            area="UK",
            export_vat_multiplier=1.21,
            export_additional_costs=-0.02,
            export_time_windows=[
                PriceAdjustmentWindow("00:00", "00:00", spot_factor=0.5)
            ],
        )

        price_data = pm.get_price_data(today)

        # Sell price should be calculated: base_price + tax_reduction
        expected_sell = rates[0]["value_inc_vat"] + tax_reduction
        assert abs(price_data[0]["sellPrice"] - expected_sell) < 1e-6
