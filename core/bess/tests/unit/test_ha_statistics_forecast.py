"""Tests for HA Statistics-based consumption forecast."""

from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest

from core.bess.battery_system_manager import (
    BatterySystemManager,
    ha_statistics_quarterly_profile,
)
from core.bess.energy_balance import LOAD_BALANCE_COUNTERS
from core.bess.exceptions import HAStatisticsUnavailableError, ManagedLoadsError
from core.bess.runtime_failure_tracker import RuntimeFailureTracker
from core.bess.settings import BatterySettings, HomeSettings
from core.bess.tests.conftest import MockHomeAssistantController
from core.bess.time_utils import TIMEZONE


def _make_hourly_stats(hourly_kwh: list[float], days: int = 7) -> list[dict]:
    """Build mock HA statistics response with given hourly pattern repeated over days.

    Args:
        hourly_kwh: 24-element list of kWh values per hour-of-day.
        days: Number of days of history to generate.

    Returns:
        List of statistics entries as returned by recorder/statistics_during_period.
    """
    base_date = datetime(2026, 5, 5, 0, 0, tzinfo=TIMEZONE)
    entries = []
    for day in range(days):
        day_start = base_date + timedelta(days=day)
        for hour in range(24):
            start = day_start.replace(hour=hour)
            # Use millisecond epoch timestamps like real HA responses
            start_ms = int(start.timestamp() * 1000)
            end_ms = int(start.replace(minute=59, second=59).timestamp() * 1000)
            entries.append(
                {
                    "start": start_ms,
                    "end": end_ms,
                    "change": hourly_kwh[hour],
                }
            )
    return entries


def _create_manager_with_stats(
    controller: MockHomeAssistantController, stats_response: dict
) -> BatterySystemManager:
    """Create a BatterySystemManager wired to a mock controller with statistics data."""
    controller._statistics_response = stats_response
    controller.sensors = {
        "lifetime_load_consumption": "sensor.load_energy_total",
    }

    battery_settings = BatterySettings()
    home_settings = HomeSettings()
    home_settings.consumption_strategy = "ha_statistics"

    manager = BatterySystemManager.__new__(BatterySystemManager)
    manager._controller = controller
    manager.home_settings = home_settings
    manager.battery_settings = battery_settings
    manager._runtime_failure_tracker = RuntimeFailureTracker()
    manager._derived_load_history = None

    return manager


class TestHAStatisticsForecastShape:
    """Verify the forecast captures intra-day consumption patterns."""

    def test_peak_hours_higher_than_overnight(self):
        """Evening peak should produce higher forecast values than overnight."""
        hourly_kwh = [0.5] * 24
        hourly_kwh[7] = 2.0  # morning peak
        hourly_kwh[8] = 2.5
        hourly_kwh[17] = 3.0  # evening peak
        hourly_kwh[18] = 4.0
        hourly_kwh[19] = 3.5

        stats = _make_hourly_stats(hourly_kwh)
        controller = MockHomeAssistantController()
        stat_id = "sensor.load_energy_total"
        manager = _create_manager_with_stats(controller, {stat_id: stats})

        with patch("core.bess.battery_system_manager.time_utils") as mock_tu:
            mock_tu.today.return_value = datetime(2026, 5, 12, tzinfo=TIMEZONE).date()
            mock_tu.TIMEZONE = TIMEZONE
            result = manager._get_ha_statistics_forecast()

        assert len(result) == 96

        # Period 72-75 = hour 18 (evening peak at 4.0 kWh/h)
        evening_quarter = result[72]
        # Period 8-11 = hour 2 (overnight at 0.5 kWh/h)
        overnight_quarter = result[8]
        assert evening_quarter > overnight_quarter * 3

    def test_total_daily_kwh_preserved(self):
        """Sum of 96 quarterly values should match expected daily total."""
        hourly_kwh = [1.0] * 24  # 24 kWh/day
        stats = _make_hourly_stats(hourly_kwh)
        controller = MockHomeAssistantController()
        stat_id = "sensor.load_energy_total"
        manager = _create_manager_with_stats(controller, {stat_id: stats})

        with patch("core.bess.battery_system_manager.time_utils") as mock_tu:
            mock_tu.today.return_value = datetime(2026, 5, 12, tzinfo=TIMEZONE).date()
            mock_tu.TIMEZONE = TIMEZONE
            result = manager._get_ha_statistics_forecast()

        assert abs(sum(result) - 24.0) < 0.01

    def test_quarter_hour_expansion_is_uniform_within_hour(self):
        """Each hour's kWh should be split evenly across its 4 quarter-hours."""
        hourly_kwh = [float(h) for h in range(24)]  # 0, 1, 2, ... 23
        stats = _make_hourly_stats(hourly_kwh)
        controller = MockHomeAssistantController()
        stat_id = "sensor.load_energy_total"
        manager = _create_manager_with_stats(controller, {stat_id: stats})

        with patch("core.bess.battery_system_manager.time_utils") as mock_tu:
            mock_tu.today.return_value = datetime(2026, 5, 12, tzinfo=TIMEZONE).date()
            mock_tu.TIMEZONE = TIMEZONE
            result = manager._get_ha_statistics_forecast()

        # Hour 10 (periods 40-43) should each be 10.0 / 4 = 2.5
        for period in range(40, 44):
            assert abs(result[period] - 2.5) < 0.001


class TestHAStatisticsPartialData:
    """Verify behavior with incomplete data."""

    def test_partial_days_still_produces_forecast(self):
        """3 of 7 days having data should still work."""
        hourly_kwh = [2.0] * 24
        stats = _make_hourly_stats(hourly_kwh, days=3)
        controller = MockHomeAssistantController()
        stat_id = "sensor.load_energy_total"
        manager = _create_manager_with_stats(controller, {stat_id: stats})

        with patch("core.bess.battery_system_manager.time_utils") as mock_tu:
            mock_tu.today.return_value = datetime(2026, 5, 12, tzinfo=TIMEZONE).date()
            mock_tu.TIMEZONE = TIMEZONE
            result = manager._get_ha_statistics_forecast()

        assert len(result) == 96
        assert abs(sum(result) - 48.0) < 0.01  # 2.0 * 24 = 48 kWh/day

    def test_no_data_raises_error(self):
        """Empty statistics should raise HAStatisticsUnavailableError."""
        controller = MockHomeAssistantController()
        stat_id = "sensor.load_energy_total"
        manager = _create_manager_with_stats(controller, {stat_id: []})

        with patch("core.bess.battery_system_manager.time_utils") as mock_tu:
            mock_tu.today.return_value = datetime(2026, 5, 12, tzinfo=TIMEZONE).date()
            mock_tu.TIMEZONE = TIMEZONE
            with pytest.raises(HAStatisticsUnavailableError):
                manager._get_ha_statistics_forecast()

    def test_empty_response_raises_error(self):
        """No matching statistic_id in response should raise."""
        controller = MockHomeAssistantController()
        manager = _create_manager_with_stats(controller, {})

        with patch("core.bess.battery_system_manager.time_utils") as mock_tu:
            mock_tu.today.return_value = datetime(2026, 5, 12, tzinfo=TIMEZONE).date()
            mock_tu.TIMEZONE = TIMEZONE
            with pytest.raises(HAStatisticsUnavailableError):
                manager._get_ha_statistics_forecast()

    def test_too_few_hours_raises_error(self):
        """Fewer than 12 hours with data should raise."""
        # Only provide data for hours 0-10 (11 hours)
        stats = []
        base_date = datetime(2026, 5, 5, 0, 0, tzinfo=TIMEZONE)
        for day in range(7):
            for hour in range(11):
                start = (base_date + timedelta(days=day)).replace(hour=hour)
                start_ms = int(start.timestamp() * 1000)
                stats.append(
                    {
                        "start": start_ms,
                        "end": start_ms,
                        "change": 1.0,
                    }
                )

        controller = MockHomeAssistantController()
        stat_id = "sensor.load_energy_total"
        manager = _create_manager_with_stats(controller, {stat_id: stats})

        with patch("core.bess.battery_system_manager.time_utils") as mock_tu:
            mock_tu.today.return_value = datetime(2026, 5, 12, tzinfo=TIMEZONE).date()
            mock_tu.TIMEZONE = TIMEZONE
            with pytest.raises(HAStatisticsUnavailableError, match="11/24 hours"):
                manager._get_ha_statistics_forecast()


class TestHAStatisticsTrimmedMean:
    """Verify outlier-robust trimmed mean averaging."""

    def test_ev_spike_filtered_out(self):
        """A single-day EV charging spike should be trimmed from the average."""
        # 7 days: 6 normal days at 1.0 kWh/h, 1 day with 10.0 kWh spike at hour 22
        base_date = datetime(2026, 5, 5, 0, 0, tzinfo=TIMEZONE)
        entries = []
        for day in range(7):
            day_start = base_date + timedelta(days=day)
            for hour in range(24):
                start = day_start.replace(hour=hour)
                start_ms = int(start.timestamp() * 1000)
                end_ms = int(start.replace(minute=59, second=59).timestamp() * 1000)
                # Spike on day 3, hour 22
                kwh = 10.0 if (day == 3 and hour == 22) else 1.0
                entries.append({"start": start_ms, "end": end_ms, "change": kwh})

        controller = MockHomeAssistantController()
        stat_id = "sensor.load_energy_total"
        manager = _create_manager_with_stats(controller, {stat_id: entries})

        with patch("core.bess.battery_system_manager.time_utils") as mock_tu:
            mock_tu.today.return_value = datetime(2026, 5, 12, tzinfo=TIMEZONE).date()
            mock_tu.TIMEZONE = TIMEZONE
            result = manager._get_ha_statistics_forecast()

        # Hour 22 = periods 88-91.  Without trimming: (6*1.0 + 10.0)/7 = 2.28
        # With trimming (drop min+max from 7 values): mean of [1,1,1,1,1] = 1.0
        hour_22_quarter = result[88]
        assert abs(hour_22_quarter - 0.25) < 0.01  # 1.0 kWh/h / 4 = 0.25 kWh/qh

    def test_uniform_data_unaffected_by_trimming(self):
        """Trimming identical values should produce the same result as plain mean."""
        hourly_kwh = [2.0] * 24
        stats = _make_hourly_stats(hourly_kwh)
        controller = MockHomeAssistantController()
        stat_id = "sensor.load_energy_total"
        manager = _create_manager_with_stats(controller, {stat_id: stats})

        with patch("core.bess.battery_system_manager.time_utils") as mock_tu:
            mock_tu.today.return_value = datetime(2026, 5, 12, tzinfo=TIMEZONE).date()
            mock_tu.TIMEZONE = TIMEZONE
            result = manager._get_ha_statistics_forecast()

        assert abs(sum(result) - 48.0) < 0.01  # 2.0 * 24 = 48 kWh/day


class TestHAStatisticsDispatch:
    """Verify the consumption strategy dispatch works."""

    def test_ha_statistics_strategy_dispatches_correctly(self):
        """consumption_strategy='ha_statistics' should use the HA statistics path."""
        hourly_kwh = [1.5] * 24
        stats = _make_hourly_stats(hourly_kwh)
        controller = MockHomeAssistantController()
        stat_id = "sensor.load_energy_total"
        manager = _create_manager_with_stats(controller, {stat_id: stats})

        with patch("core.bess.battery_system_manager.time_utils") as mock_tu:
            mock_tu.today.return_value = datetime(2026, 5, 12, tzinfo=TIMEZONE).date()
            mock_tu.TIMEZONE = TIMEZONE
            result = manager._get_consumption_profile()

        assert len(result) == 96
        assert abs(sum(result) - 36.0) < 0.01  # 1.5 * 24 = 36 kWh/day

    def test_missing_sensor_config_raises(self):
        """Missing lifetime_load_consumption sensor should raise."""
        controller = MockHomeAssistantController()
        manager = _create_manager_with_stats(controller, {})
        controller.sensors = {}  # Clear sensor mappings

        with patch("core.bess.battery_system_manager.time_utils") as mock_tu:
            mock_tu.today.return_value = datetime(2026, 5, 12, tzinfo=TIMEZONE).date()
            mock_tu.TIMEZONE = TIMEZONE
            with pytest.raises(HAStatisticsUnavailableError):
                manager._get_ha_statistics_forecast()

    def test_missing_sensor_falls_back_from_dispatch(self):
        """Dispatch should fall back to fixed when sensor is not configured."""
        controller = MockHomeAssistantController()
        manager = _create_manager_with_stats(controller, {})
        controller.sensors = {}
        manager.home_settings.default_hourly = 3.0

        # Override mock to raise like the real controller does for missing sensors
        def strict_resolve(sensor_key):
            raise ValueError(f"No entity ID configured for sensor '{sensor_key}'")

        controller._resolve_entity_id = strict_resolve

        result = manager._get_consumption_profile()
        assert len(result) == 96
        assert all(v == 3.0 / 4.0 for v in result)

    def test_fallback_to_fixed_on_insufficient_data(self):
        """Dispatch should fall back to fixed profile when data is insufficient."""
        # Only 11 hours of data — below the 12-hour minimum
        stats = []
        base_date = datetime(2026, 5, 5, 0, 0, tzinfo=TIMEZONE)
        for day in range(7):
            for hour in range(11):
                start = (base_date + timedelta(days=day)).replace(hour=hour)
                start_ms = int(start.timestamp() * 1000)
                stats.append({"start": start_ms, "end": start_ms, "change": 1.0})

        controller = MockHomeAssistantController()
        stat_id = "sensor.load_energy_total"
        manager = _create_manager_with_stats(controller, {stat_id: stats})
        manager.home_settings.default_hourly = 4.0

        with patch("core.bess.battery_system_manager.time_utils") as mock_tu:
            mock_tu.today.return_value = datetime(2026, 5, 12, tzinfo=TIMEZONE).date()
            mock_tu.TIMEZONE = TIMEZONE
            result = manager._get_consumption_profile()

        assert len(result) == 96
        assert all(v == 4.0 / 4.0 for v in result)


class TestManagedLoadsSubtraction:
    """Issue #706: managed_load_sensors excludes a load from the baseline."""

    def test_forecast_reflects_residual_after_subtracting_managed_load(self) -> None:
        """A flat managed load subtracted from a flat base halves the forecast."""
        hourly_kwh = [2.0] * 24
        ev_hourly_kwh = [1.0] * 24

        base_stats = _make_hourly_stats(hourly_kwh)
        ev_stats = _make_hourly_stats(ev_hourly_kwh)

        controller = MockHomeAssistantController()
        stat_id = "sensor.load_energy_total"
        ev_stat_id = "sensor.ev_charger_energy_total"
        manager = _create_manager_with_stats(
            controller, {stat_id: base_stats, ev_stat_id: ev_stats}
        )
        manager.home_settings.managed_load_sensors = [ev_stat_id]

        with patch("core.bess.battery_system_manager.time_utils") as mock_tu:
            mock_tu.today.return_value = datetime(2026, 5, 12, tzinfo=TIMEZONE).date()
            mock_tu.TIMEZONE = TIMEZONE
            result = manager._get_ha_statistics_forecast()

        # 2.0 kWh/h base - 1.0 kWh/h EV = 1.0 kWh/h residual = 0.25 kWh/quarter
        assert len(result) == 96
        assert all(v == pytest.approx(0.25) for v in result)

    def test_no_managed_loads_leaves_forecast_unchanged(self) -> None:
        """Baseline behaviour is unaffected when managed_load_sensors is empty."""
        hourly_kwh = [2.0] * 24
        stats = _make_hourly_stats(hourly_kwh)
        controller = MockHomeAssistantController()
        stat_id = "sensor.load_energy_total"
        manager = _create_manager_with_stats(controller, {stat_id: stats})
        assert manager.home_settings.managed_load_sensors == []

        with patch("core.bess.battery_system_manager.time_utils") as mock_tu:
            mock_tu.today.return_value = datetime(2026, 5, 12, tzinfo=TIMEZONE).date()
            mock_tu.TIMEZONE = TIMEZONE
            result = manager._get_ha_statistics_forecast()

        assert all(v == pytest.approx(0.5) for v in result)

    def test_missing_managed_load_statistics_raises(self) -> None:
        """A configured managed-load sensor with no statistics data is a hard error,
        not a silent skip -- the residual would otherwise silently overstate load."""
        hourly_kwh = [2.0] * 24
        base_stats = _make_hourly_stats(hourly_kwh)

        controller = MockHomeAssistantController()
        stat_id = "sensor.load_energy_total"
        # No entry for the EV sensor's statistic_id in the mock response.
        manager = _create_manager_with_stats(controller, {stat_id: base_stats})
        manager.home_settings.managed_load_sensors = ["sensor.ev_charger_energy_total"]

        with patch("core.bess.battery_system_manager.time_utils") as mock_tu:
            mock_tu.today.return_value = datetime(2026, 5, 12, tzinfo=TIMEZONE).date()
            mock_tu.TIMEZONE = TIMEZONE
            with pytest.raises(ManagedLoadsError):
                manager._get_ha_statistics_forecast()


class TestQuarterlyProfileExtraction:
    """The pure statistics -> profile transform, shared with scripts/knee_oracle.py.

    It is module-level precisely so the oracle harness scores the forecast
    production really held rather than a second implementation of the trimming
    rule (#602/#687/#381). These pin the contract that harness depends on.
    """

    def test_returns_96_periods_and_counts_hours_with_data(self) -> None:
        stats = _make_hourly_stats([0.4] * 24)

        profile, hours_with_data = ha_statistics_quarterly_profile(stats, TIMEZONE)

        assert len(profile) == 96
        assert hours_with_data == 24
        assert profile == pytest.approx([0.1] * 96)

    def test_hours_without_samples_are_zero_and_uncounted(self) -> None:
        """A gap must be visible to the caller, not smoothed into a real value.

        The caller raises on too few hours; a zero that silently counted as
        data would let a mostly-empty window through as a valid profile.
        """
        all_stats = _make_hourly_stats([0.4] * 24)
        stats = [
            entry
            for entry in all_stats
            if datetime.fromtimestamp(entry["start"] / 1000, tz=TIMEZONE).hour < 10
        ]

        profile, hours_with_data = ha_statistics_quarterly_profile(stats, TIMEZONE)

        assert hours_with_data == 10
        assert profile[40:] == pytest.approx([0.0] * 56)

    def test_trimmed_mean_drops_min_and_max_at_seven_samples(self) -> None:
        """The behaviour that makes this a central estimate, not a reserve.

        Seven identical nights plus one spike: the spike is discarded. Correct
        for forecasting a day's cost, and the reason the terminal knee
        under-sizes an overnight reserve on a boiler night (#381).
        """
        stats = _make_hourly_stats([0.2] * 24, days=6)
        spike = _make_hourly_stats([0.9] * 24, days=1)
        for entry in spike:
            entry["start"] += 7 * 24 * 3600 * 1000

        profile, _ = ha_statistics_quarterly_profile(stats + spike, TIMEZONE)

        # mean of the middle five 0.2 samples -- the 0.9 never lands
        assert profile[0] == pytest.approx(0.05)

    def test_production_forecast_agrees_with_the_shared_transform(self) -> None:
        """The extraction must not have changed what production computes."""
        stats = _make_hourly_stats([0.1 * h for h in range(24)])
        expected, _ = ha_statistics_quarterly_profile(stats, TIMEZONE)

        controller = MockHomeAssistantController()
        stat_id = "sensor.load_energy_total"
        manager = _create_manager_with_stats(controller, {stat_id: stats})

        assert manager._get_ha_statistics_forecast() == pytest.approx(expected)


_COUNTER_ENTITIES = {
    "lifetime_solar_energy": "sensor.pv_total",
    "lifetime_import_from_grid": "sensor.grid_import_total",
    "lifetime_export_to_grid": "sensor.grid_export_total",
    "lifetime_battery_charged": "sensor.battery_charged_total",
    "lifetime_battery_discharged": "sensor.battery_discharged_total",
}


def _create_manager_without_load_sensor(
    stats_response: dict, sensors: dict[str, str] | None = None
) -> BatterySystemManager:
    """A manager whose controller resolves sensors like the real one does:
    an unmapped key raises instead of falling back to a dummy entity ID."""
    controller = MockHomeAssistantController()
    manager = _create_manager_with_stats(controller, stats_response)
    controller.sensors = dict(_COUNTER_ENTITIES if sensors is None else sensors)

    def strict_resolve(sensor_key: str) -> tuple[str, str]:
        if sensor_key not in controller.sensors:
            raise ValueError(f"No entity ID configured for sensor '{sensor_key}'")
        return controller.sensors[sensor_key], "configured"

    controller._resolve_entity_id = strict_resolve  # type: ignore[method-assign]
    return manager


def _run_forecast(manager: BatterySystemManager) -> list[float]:
    with patch("core.bess.battery_system_manager.time_utils") as mock_tu:
        mock_tu.today.return_value = datetime(2026, 5, 12, tzinfo=TIMEZONE).date()
        mock_tu.TIMEZONE = TIMEZONE
        return manager._get_ha_statistics_forecast()


def _counter_stats(
    solar: list[float],
    grid_import: list[float],
    grid_export: list[float],
    charged: list[float],
    discharged: list[float],
) -> dict[str, list[dict]]:
    return {
        "sensor.pv_total": _make_hourly_stats(solar),
        "sensor.grid_import_total": _make_hourly_stats(grid_import),
        "sensor.grid_export_total": _make_hourly_stats(grid_export),
        "sensor.battery_charged_total": _make_hourly_stats(charged),
        "sensor.battery_discharged_total": _make_hourly_stats(discharged),
    }


class TestDerivedLoadHistory:
    """Without a load-consumption sensor, ha_statistics derives the load history
    from the five lifetime counters every platform already maps, so the
    strategy works immediately with full recorder history."""

    def test_forecast_follows_energy_balance_of_the_counters(self) -> None:
        solar = [0.0] * 24
        solar[12] = 3.0
        stats = _counter_stats(
            solar=solar,
            grid_import=[1.5] * 24,
            grid_export=[0.5 if h == 12 else 0.0 for h in range(24)],
            charged=[1.0 if h == 12 else 0.0 for h in range(24)],
            discharged=[0.0 if h == 12 else 0.5 for h in range(24)],
        )
        manager = _create_manager_without_load_sensor(stats)

        result = _run_forecast(manager)

        # Noon: 3.0 + 1.5 + 0.0 - 1.0 - 0.5 = 3.0 kWh/h. Other hours:
        # 0.0 + 1.5 + 0.5 - 0.0 - 0.0 = 2.0 kWh/h.
        assert len(result) == 96
        assert result[12 * 4] == pytest.approx(0.75)
        assert result[3 * 4] == pytest.approx(0.5)
        assert sum(result) == pytest.approx(3.0 + 23 * 2.0)

    def test_managed_load_is_subtracted_from_derived_history(self) -> None:
        stats = _counter_stats(
            solar=[0.0] * 24,
            grid_import=[3.0] * 24,
            grid_export=[0.0] * 24,
            charged=[0.0] * 24,
            discharged=[0.0] * 24,
        )
        stats["sensor.ev_charger_energy_total"] = _make_hourly_stats([1.0] * 24)
        manager = _create_manager_without_load_sensor(stats)
        manager.home_settings.managed_load_sensors = ["sensor.ev_charger_energy_total"]

        result = _run_forecast(manager)

        assert all(v == pytest.approx(0.5) for v in result)

    def test_configured_load_sensor_takes_precedence(self) -> None:
        stats = _counter_stats(
            solar=[0.0] * 24,
            grid_import=[4.0] * 24,
            grid_export=[0.0] * 24,
            charged=[0.0] * 24,
            discharged=[0.0] * 24,
        )
        stats["sensor.load_energy_total"] = _make_hourly_stats([2.0] * 24)
        manager = _create_manager_without_load_sensor(
            stats,
            sensors={
                **_COUNTER_ENTITIES,
                "lifetime_load_consumption": "sensor.load_energy_total",
            },
        )

        result = _run_forecast(manager)

        assert all(v == pytest.approx(0.5) for v in result)

    def test_unmapped_counter_makes_strategy_unavailable(self) -> None:
        sensors = dict(_COUNTER_ENTITIES)
        del sensors["lifetime_battery_charged"]
        stats = _counter_stats(*([[1.0] * 24] * 5))
        manager = _create_manager_without_load_sensor(stats, sensors=sensors)

        with pytest.raises(HAStatisticsUnavailableError, match="battery_charged"):
            _run_forecast(manager)

    def test_counter_without_statistics_makes_strategy_unavailable(self) -> None:
        stats = _counter_stats(*([[1.0] * 24] * 5))
        del stats["sensor.battery_discharged_total"]
        manager = _create_manager_without_load_sensor(stats)

        with pytest.raises(HAStatisticsUnavailableError):
            _run_forecast(manager)

    def test_hour_missing_from_one_counter_is_not_derived_from_the_rest(
        self,
    ) -> None:
        """Deriving an hour from four counters would drop a whole term (here
        the battery charge), overstating load — the hour must be left out."""
        stats = _counter_stats(
            solar=[0.0] * 24,
            grid_import=[3.0] * 24,
            grid_export=[0.0] * 24,
            charged=[1.0] * 24,
            discharged=[0.0] * 24,
        )
        stats["sensor.battery_charged_total"] = [
            e
            for e in stats["sensor.battery_charged_total"]
            if datetime.fromtimestamp(e["start"] / 1000, TIMEZONE).hour != 5
        ]
        manager = _create_manager_without_load_sensor(stats)

        result = _run_forecast(manager)

        assert result[5 * 4] == pytest.approx(0.0)
        assert result[6 * 4] == pytest.approx(0.5)

    def test_inconsistent_hour_never_forecasts_negative_load(self) -> None:
        stats = _counter_stats(
            solar=[0.0] * 24,
            grid_import=[1.0] * 24,
            grid_export=[0.0] * 24,
            charged=[3.0 if h == 2 else 0.0 for h in range(24)],
            discharged=[0.0] * 24,
        )
        manager = _create_manager_without_load_sensor(stats)

        result = _run_forecast(manager)

        assert result[2 * 4] == pytest.approx(0.0)
        assert result[3 * 4] == pytest.approx(0.25)


class TestDerivedLoadHistoryReviewFindings:
    """Review findings on #941."""

    def test_debug_export_carries_each_counters_raw_stats(self) -> None:
        """A replay derives the history again from the five counters, so the
        export must hold their raw stats, not only the derived result (#941)."""
        stats = _counter_stats(*([[1.0] * 24] * 5))
        manager = _create_manager_without_load_sensor(stats)

        with patch("core.bess.battery_system_manager.time_utils") as mock_tu:
            mock_tu.today.return_value = datetime(2026, 5, 12, tzinfo=TIMEZONE).date()
            mock_tu.TIMEZONE = TIMEZONE
            export = manager.get_ha_statistics_for_debug_export()

        assert export is not None
        assert set(export["source_stats"]) == set(_COUNTER_ENTITIES.values())
        assert export["source_stats"]["sensor.pv_total"] == stats["sensor.pv_total"]

    def test_derived_history_is_fetched_once_per_day(self) -> None:
        """The window is [today-7, today), fixed for the whole day, so the five
        counters need not be re-queried on every prediction fetch — users on
        another strategy pay for it through the side-by-side comparison (#941)."""
        stats = _counter_stats(*([[1.0] * 24] * 5))
        manager = _create_manager_without_load_sensor(stats)
        controller = manager._controller
        assert controller is not None
        queries: list[list[str]] = []
        original = controller.get_statistics_during_period

        def counting(statistic_ids: list[str], *args: Any, **kwargs: Any) -> dict:
            queries.append(statistic_ids)
            return original(statistic_ids, *args, **kwargs)

        controller.get_statistics_during_period = counting  # type: ignore[method-assign]

        _run_forecast(manager)
        _run_forecast(manager)

        assert len(queries) == len(LOAD_BALANCE_COUNTERS)

    def test_mapped_load_sensor_without_history_falls_through_to_derived(
        self,
    ) -> None:
        """A just-mapped load sensor has no recorder history yet; the counters
        do. Same rule as the lifetime reading, which derives when the sensor
        is absent or unreadable (#941)."""
        stats = _counter_stats(
            solar=[0.0] * 24,
            grid_import=[2.0] * 24,
            grid_export=[0.0] * 24,
            charged=[0.0] * 24,
            discharged=[0.0] * 24,
        )
        manager = _create_manager_without_load_sensor(
            stats,
            sensors={
                **_COUNTER_ENTITIES,
                "lifetime_load_consumption": "sensor.new_load_energy_total",
            },
        )

        result = _run_forecast(manager)

        assert all(v == pytest.approx(0.5) for v in result)

    def test_energy_shifted_across_an_hour_boundary_keeps_the_daily_total(
        self,
    ) -> None:
        """3 kWh charged from the grid just before 02:00: the import lands in
        hour 1, the charge in hour 2. Flooring hour 2 at 0 alone would leave
        hour 1 overstated; carrying the deficit back keeps the total (#941)."""
        grid_import = [1.0] * 24
        grid_import[1] += 3.0
        stats = _counter_stats(
            solar=[0.0] * 24,
            grid_import=grid_import,
            grid_export=[0.0] * 24,
            charged=[3.0 if h == 2 else 0.0 for h in range(24)],
            discharged=[0.0] * 24,
        )
        manager = _create_manager_without_load_sensor(stats)

        result = _run_forecast(manager)

        assert sum(result) == pytest.approx(24 * 1.0)
        assert all(v >= 0.0 for v in result)

    def test_recorder_row_without_change_is_an_absent_hour(self) -> None:
        """A {start, sum}-only row (e.g. after a statistics repair) must not
        crash the derivation outside the strategy's fallback (#941)."""
        stats = _counter_stats(*([[1.0] * 24] * 5))
        del stats["sensor.pv_total"][5]["change"]
        manager = _create_manager_without_load_sensor(stats)

        result = _run_forecast(manager)

        assert len(result) == 96


def _counting_queries(manager: BatterySystemManager) -> list[list[str]]:
    controller = manager._controller
    assert controller is not None
    queries: list[list[str]] = []
    original = controller.get_statistics_during_period

    def counting(statistic_ids: list[str], *args: Any, **kwargs: Any) -> dict:
        queries.append(statistic_ids)
        return original(statistic_ids, *args, **kwargs)

    controller.get_statistics_during_period = counting  # type: ignore[method-assign]
    return queries


def remap(manager: BatterySystemManager, **changes: str | None) -> None:
    """Change sensor mappings; None unmaps the key."""
    controller = manager._controller
    assert controller is not None
    sensors = {**controller.sensors, **changes}
    controller.sensors = {k: v for k, v in sensors.items() if v is not None}


class TestDerivedLoadHistoryReReview:
    """Re-review findings on #941."""

    def test_load_sensor_with_too_little_history_falls_through_to_derived(
        self,
    ) -> None:
        """A sensor mapped this morning has a few hours; the counters have 7
        days. Choosing the sensor only to fail the 12-hour check would leave
        the forecast on the fixed profile for a day (#941)."""
        stats = _counter_stats(
            solar=[0.0] * 24,
            grid_import=[2.0] * 24,
            grid_export=[0.0] * 24,
            charged=[0.0] * 24,
            discharged=[0.0] * 24,
        )
        stats["sensor.new_load_energy_total"] = _make_hourly_stats([9.0] * 24)[-3:]
        manager = _create_manager_without_load_sensor(
            stats,
            sensors={
                **_COUNTER_ENTITIES,
                "lifetime_load_consumption": "sensor.new_load_energy_total",
            },
        )

        result = _run_forecast(manager)

        assert all(v == pytest.approx(0.5) for v in result)

    def test_unusable_load_sensor_is_reported_on_the_dashboard(self) -> None:
        """A mapped load sensor without recorder history (a typo, no
        state_class) is a configuration error; falling through to the
        counters must not hide it (rules.md: failures reach the tracker)."""
        stats = _counter_stats(*([[1.0] * 24] * 5))
        manager = _create_manager_without_load_sensor(
            stats,
            sensors={
                **_COUNTER_ENTITIES,
                "lifetime_load_consumption": "sensor.typo_energy_total",
            },
        )

        _run_forecast(manager)

        assert manager._runtime_failure_tracker.has_active_failure(
            "HA_STATISTICS_LOAD_SENSOR"
        )

    def test_history_missing_its_last_hour_is_not_cached(self) -> None:
        """A fetch just after midnight, before HA compiled the 23:00 hour,
        must not freeze that gap until the next midnight (#941)."""
        stats = _counter_stats(*([[1.0] * 24] * 5))
        for entries in stats.values():
            entries.pop()
        manager = _create_manager_without_load_sensor(stats)
        queries = _counting_queries(manager)

        _run_forecast(manager)
        _run_forecast(manager)

        assert len(queries) == 2 * len(LOAD_BALANCE_COUNTERS)

    def test_remapped_counter_is_not_served_from_the_cache(self) -> None:
        stats = _counter_stats(*([[1.0] * 24] * 5))
        stats["sensor.new_pv_total"] = stats["sensor.pv_total"]
        manager = _create_manager_without_load_sensor(stats)
        queries = _counting_queries(manager)

        _run_forecast(manager)
        remap(manager, lifetime_solar_energy="sensor.new_pv_total")
        _run_forecast(manager)

        assert ["sensor.new_pv_total"] in queries

    def test_unmapped_counter_is_not_served_from_the_cache(self) -> None:
        stats = _counter_stats(*([[1.0] * 24] * 5))
        manager = _create_manager_without_load_sensor(stats)

        _run_forecast(manager)
        remap(manager, lifetime_battery_charged=None)

        with pytest.raises(HAStatisticsUnavailableError, match="unmapped"):
            _run_forecast(manager)

    def test_deficit_is_taken_from_the_high_neighbour_after_it(self) -> None:
        """Charge lands in hour 1 and its grid import in hour 2: the high hour
        is the one after the negative hour, not before (#941)."""
        grid_import = [1.0] * 24
        grid_import[2] += 3.0
        stats = _counter_stats(
            solar=[0.0] * 24,
            grid_import=grid_import,
            grid_export=[0.0] * 24,
            charged=[3.0 if h == 1 else 0.0 for h in range(24)],
            discharged=[0.0] * 24,
        )
        manager = _create_manager_without_load_sensor(stats)

        result = _run_forecast(manager)

        assert result[0 * 4] == pytest.approx(0.25)
        assert result[1 * 4] == pytest.approx(0.0)
        assert result[2 * 4] == pytest.approx(0.5)
        assert sum(result) == pytest.approx(24 * 1.0)

    def test_load_sensor_warning_clears_when_the_sensor_is_unmapped(self) -> None:
        """Unmapping the unusable sensor — what the warning suggests — must
        clear it; the derived history is then the intended source (#941)."""
        stats = _counter_stats(*([[1.0] * 24] * 5))
        manager = _create_manager_without_load_sensor(
            stats,
            sensors={
                **_COUNTER_ENTITIES,
                "lifetime_load_consumption": "sensor.typo_energy_total",
            },
        )
        _run_forecast(manager)

        remap(manager, lifetime_load_consumption=None)
        _run_forecast(manager)

        assert not manager._runtime_failure_tracker.has_active_failure(
            "HA_STATISTICS_LOAD_SENSOR"
        )

    def test_load_sensor_warning_clears_when_the_strategy_changes(self) -> None:
        """On another strategy the sensor's recorder history does not matter;
        the side-by-side comparison still reaches here and must clear it."""
        stats = _counter_stats(*([[1.0] * 24] * 5))
        manager = _create_manager_without_load_sensor(
            stats,
            sensors={
                **_COUNTER_ENTITIES,
                "lifetime_load_consumption": "sensor.typo_energy_total",
            },
        )
        _run_forecast(manager)

        manager.home_settings.consumption_strategy = "fixed"
        _run_forecast(manager)

        assert not manager._runtime_failure_tracker.has_active_failure(
            "HA_STATISTICS_LOAD_SENSOR"
        )

    def test_unusable_load_sensor_is_logged_at_error(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """rules.md: continuing on a fallback requires the failure to reach the
        tracker and be logged at ERROR."""
        stats = _counter_stats(*([[1.0] * 24] * 5))
        manager = _create_manager_without_load_sensor(
            stats,
            sensors={
                **_COUNTER_ENTITIES,
                "lifetime_load_consumption": "sensor.typo_energy_total",
            },
        )

        with caplog.at_level("ERROR", logger="core.bess.battery_system_manager"):
            _run_forecast(manager)

        assert any("sensor.typo_energy_total" in r.message for r in caplog.records)

    def test_load_sensor_warning_waits_for_a_successful_derivation(self) -> None:
        """The warning says the history was derived from the counters; if the
        derivation fails, that would contradict the fixed-profile fallback
        banner shown alongside it (#941)."""
        stats = _counter_stats(*([[1.0] * 24] * 5))
        del stats["sensor.pv_total"]
        manager = _create_manager_without_load_sensor(
            stats,
            sensors={
                **_COUNTER_ENTITIES,
                "lifetime_load_consumption": "sensor.typo_energy_total",
            },
        )

        with pytest.raises(HAStatisticsUnavailableError):
            _run_forecast(manager)

        assert not manager._runtime_failure_tracker.has_active_failure(
            "HA_STATISTICS_LOAD_SENSOR"
        )

    def test_unusable_load_sensor_is_logged_at_error_once(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Every forecast call re-checks the sensor; an ERROR each time would
        flood the log while the warning is already on the dashboard."""
        stats = _counter_stats(*([[1.0] * 24] * 5))
        manager = _create_manager_without_load_sensor(
            stats,
            sensors={
                **_COUNTER_ENTITIES,
                "lifetime_load_consumption": "sensor.typo_energy_total",
            },
        )

        with caplog.at_level("ERROR", logger="core.bess.battery_system_manager"):
            _run_forecast(manager)
            _run_forecast(manager)

        errors = [r for r in caplog.records if "sensor.typo_energy_total" in r.message]
        assert len(errors) == 1
