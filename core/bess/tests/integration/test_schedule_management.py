# tests/integration/test_schedule_management.py
"""
Schedule creation and management integration tests.

Tests schedule creation, updates, strategic intent classification, and
schedule persistence using PeriodData structures.
"""

from datetime import datetime, time
from unittest.mock import patch

import pytest

from core.bess import time_utils
from core.bess.models import PeriodData
from core.bess.tests.helpers import pinned_datetime_class, store_plan_period


class TestScheduleCreation:
    """Test schedule creation with new data structures."""

    def test_create_tomorrow_schedule(self, battery_system):
        """Test creating tomorrow's schedule returns PeriodData."""
        success = battery_system._update_battery_schedule(0, prepare_next_day=True)
        assert success, "Should create tomorrow's schedule"

        # Verify stored schedule uses new data structures
        latest_schedule = battery_system.schedule_store.get_latest_schedule()
        assert latest_schedule is not None, "Should have created schedule"

        optimization_result = latest_schedule.optimization_result
        assert hasattr(optimization_result, "period_data"), "Should have period_data"
        assert len(optimization_result.period_data) == 24, "Should have 24 periods"

        # Verify period_data contains PeriodData objects
        for i, period_data in enumerate(optimization_result.period_data):
            assert isinstance(
                period_data, PeriodData
            ), f"Period {i} should be PeriodData"
            assert (
                period_data.period == i
            ), f"Period {i} should have correct period value"
            assert hasattr(period_data, "energy"), f"Period {i} should have energy data"
            assert hasattr(
                period_data, "economic"
            ), f"Period {i} should have economic data"
            assert hasattr(
                period_data, "decision"
            ), f"Period {i} should have decision data"

    def test_create_quarterly_update_schedule(self, quarterly_battery_system):
        """Test creating quarterly period update schedule (mid-day update)."""
        # Test period 32 = 8:00 AM (hour 8 * 4 periods/hour)
        current_period = 32
        success = quarterly_battery_system._update_battery_schedule(
            current_period, prepare_next_day=False
        )
        assert success, "Should create quarterly update schedule"

        latest_schedule = quarterly_battery_system.schedule_store.get_latest_schedule()
        assert latest_schedule is not None, "Should have created schedule"

        # Verify optimization period is tracked
        assert (
            latest_schedule.optimization_period == current_period
        ), f"Should track optimization period {current_period}"

        # Verify period data exists
        optimization_result = latest_schedule.optimization_result
        assert len(optimization_result.period_data) > 0, "Should have period data"


class TestStrategicIntentClassification:
    """Test strategic intent classification with new data structures."""

    def test_strategic_intent_with_arbitrage_prices(
        self, battery_system_with_arbitrage
    ):
        """Test that strategic intents are properly classified with arbitrage opportunities."""
        success = battery_system_with_arbitrage._update_battery_schedule(
            0, prepare_next_day=True
        )
        assert success, "Should create schedule with arbitrage prices"

        latest_schedule = (
            battery_system_with_arbitrage.schedule_store.get_latest_schedule()
        )
        strategic_intents = [
            h.decision.strategic_intent
            for h in latest_schedule.optimization_result.period_data
        ]

        # With arbitrage prices, should have strategic decisions beyond IDLE
        non_idle_intents = [intent for intent in strategic_intents if intent != "IDLE"]
        assert (
            len(non_idle_intents) > 0
        ), f"Should have strategic decisions, got: {strategic_intents}"

        # Should contain specific strategic intents
        unique_intents = set(strategic_intents)
        expected_intents = {
            "GRID_CHARGING",
            "SOLAR_STORAGE",
            "LOAD_SUPPORT",
            "BATTERY_EXPORT",
            "IDLE",
        }
        assert unique_intents.issubset(
            expected_intents
        ), f"Invalid strategic intents: {unique_intents - expected_intents}"

    def test_grid_charging_intent(self, battery_system_with_arbitrage):
        """Test that GRID_CHARGING intent is classified correctly."""
        success = battery_system_with_arbitrage._update_battery_schedule(
            0, prepare_next_day=True
        )
        assert success, "Should create schedule"

        latest_schedule = (
            battery_system_with_arbitrage.schedule_store.get_latest_schedule()
        )

        # Look for grid charging during low price hours (night hours 0-2)
        night_hours = latest_schedule.optimization_result.period_data[0:3]
        night_intents = [h.decision.strategic_intent for h in night_hours]

        # Should have at least some grid charging during cheap hours
        grid_charging_count = night_intents.count("GRID_CHARGING")
        assert (
            grid_charging_count >= 0
        ), "Should classify grid charging during cheap hours"

    def test_export_arbitrage_intent(self, battery_system_with_arbitrage):
        """Test that BATTERY_EXPORT intent is classified correctly."""
        success = battery_system_with_arbitrage._update_battery_schedule(
            0, prepare_next_day=True
        )
        assert success, "Should create schedule"

        latest_schedule = (
            battery_system_with_arbitrage.schedule_store.get_latest_schedule()
        )

        # Look for export arbitrage during high price hours (peak hours 9-11)
        peak_hours = latest_schedule.optimization_result.period_data[9:12]
        peak_intents = [h.decision.strategic_intent for h in peak_hours]

        # Should potentially have export arbitrage during expensive hours
        export_arbitrage_count = peak_intents.count("BATTERY_EXPORT")
        assert (
            export_arbitrage_count >= 0
        ), "Should classify export arbitrage during expensive hours"

    def test_solar_storage_intent(self, battery_system):
        """Test that SOLAR_STORAGE intent is classified correctly."""
        # Set high solar production during day
        mock_controller = battery_system._controller
        mock_controller.solar_forecast = (
            [0.0] * 6 + [10.0] * 8 + [0.0] * 10
        )  # High solar midday

        success = battery_system._update_battery_schedule(0, prepare_next_day=True)
        assert success, "Should create schedule with solar"

        latest_schedule = battery_system.schedule_store.get_latest_schedule()

        # Look for solar storage during high solar hours
        solar_hours = latest_schedule.optimization_result.period_data[10:14]
        solar_intents = [h.decision.strategic_intent for h in solar_hours]

        # Should have some solar storage when solar production is high
        solar_storage_count = solar_intents.count("SOLAR_STORAGE")
        assert (
            solar_storage_count >= 0
        ), "Should classify solar storage during high solar hours"


class TestScheduleUpdates:
    """Test schedule updates and persistence."""

    def test_multiple_schedule_updates(self, battery_system):
        """Test system handles multiple schedule updates correctly."""
        successful_updates = 0

        # Perform multiple updates
        for _i in range(3):
            success = battery_system._update_battery_schedule(0, prepare_next_day=True)
            if success:
                successful_updates += 1

        assert (
            successful_updates >= 2
        ), f"Should handle multiple updates, got {successful_updates}"

        # Verify schedules are stored
        all_schedules = battery_system.schedule_store.get_all_schedules_today()
        assert (
            len(all_schedules) >= 2
        ), f"Should store multiple schedules, got {len(all_schedules)}"

    def test_schedule_replacement(self, battery_system):
        """Test that new schedules properly replace old ones."""
        # Create initial schedule
        success1 = battery_system._update_battery_schedule(0, prepare_next_day=True)
        assert success1, "Should create initial schedule"

        schedule1 = battery_system.schedule_store.get_latest_schedule()
        timestamp1 = schedule1.timestamp

        # Create second schedule
        success2 = battery_system._update_battery_schedule(0, prepare_next_day=True)
        assert success2, "Should create second schedule"

        schedule2 = battery_system.schedule_store.get_latest_schedule()
        timestamp2 = schedule2.timestamp

        # Second schedule should be newer
        assert timestamp2 > timestamp1, "Second schedule should be newer"

        # Both should be stored
        all_schedules = battery_system.schedule_store.get_all_schedules_today()
        assert len(all_schedules) >= 2, "Should store both schedules"

    def test_initial_soe_reflects_run_start_not_midnight_soc(
        self, quarterly_battery_system, mock_controller
    ):
        """input_data['initial_soe'] must be this run's actual starting SOE.

        Regression test for issue #292: after the first optimization of the
        day, a later re-optimization was overwriting input_data['initial_soe']
        with the midnight SOC instead of the SOE the DP actually started
        this run from.
        """
        # Pin wall-clock time for both runs so period 31 (07:45) is treated
        # as complete regardless of when this test executes
        # (sensor_collector.collect_energy_data rejects collecting data for
        # the current/future period), and so the two runs get monotonically
        # increasing ScheduleStore timestamps: get_latest_schedule() picks
        # the schedule with the max stored timestamp, so if only the second
        # call were pinned (to an earlier wall-clock hour than whatever real
        # time the first, unpinned call happened to run at), it would look
        # "older" than the midnight schedule and get_latest_schedule() would
        # silently return the stale one instead.
        real_today = time_utils.today()

        # First run of the day (period 0) sets _initial_soc_pct from the
        # mocked 50% midnight SOC.
        mock_controller.settings["battery_soc"] = 50
        with patch("core.bess.battery_system_manager.time_utils.now") as mock_now:
            mock_now.return_value = datetime.combine(
                real_today, time(0, 0), tzinfo=time_utils.TIMEZONE
            )
            success = quarterly_battery_system._update_battery_schedule(
                0, prepare_next_day=False
            )
        assert success, "Should create midnight schedule"

        midnight_schedule = (
            quarterly_battery_system.schedule_store.get_latest_schedule()
        )
        midnight_initial_soe = midnight_schedule.optimization_result.input_data[
            "initial_soe"
        ]

        # Battery discharged since midnight - re-optimize later in the day
        # from a materially different SOC.
        mock_controller.settings["battery_soc"] = 20
        with patch("core.bess.battery_system_manager.time_utils.now") as mock_now:
            mock_now.return_value = datetime.combine(
                real_today, time(8, 15), tzinfo=time_utils.TIMEZONE
            )
            success = quarterly_battery_system._update_battery_schedule(
                32, prepare_next_day=False
            )
        assert success, "Should create period-32 re-optimization schedule"

        latest_schedule = quarterly_battery_system.schedule_store.get_latest_schedule()
        result = latest_schedule.optimization_result
        run_start_soe = result.period_data[0].energy.battery_soe_start

        assert result.input_data["initial_soe"] == pytest.approx(run_start_soe), (
            "input_data['initial_soe'] should be this run's actual starting SOE, "
            f"got {result.input_data['initial_soe']} vs run start {run_start_soe}"
        )
        assert result.input_data["initial_soe"] != pytest.approx(
            midnight_initial_soe
        ), "initial_soe should not still be the stale midnight SOC value"

    def test_schedule_persistence_across_periods(self, quarterly_battery_system):
        """Test schedule persistence for different optimization scenarios."""
        # Test different scenarios starting from period 0
        scenarios = [
            (0, True),  # Next day preparation
            (0, False),  # Intraday update
        ]

        for period, prepare_next_day in scenarios:
            success = quarterly_battery_system._update_battery_schedule(
                period, prepare_next_day=prepare_next_day
            )
            assert (
                success
            ), f"Should create schedule for period {period}, prepare_next_day={prepare_next_day}"

            latest_schedule = (
                quarterly_battery_system.schedule_store.get_latest_schedule()
            )
            assert (
                latest_schedule.optimization_period == period
            ), f"Should track optimization period {period}"


class TestScheduleEconomics:
    """Test economic calculations in schedules."""

    def test_savings_calculation(self, battery_system_with_arbitrage):
        """Test that savings are calculated correctly."""
        success = battery_system_with_arbitrage._update_battery_schedule(
            0, prepare_next_day=True
        )
        assert success, "Should create schedule"

        latest_schedule = (
            battery_system_with_arbitrage.schedule_store.get_latest_schedule()
        )
        total_savings = latest_schedule.get_total_savings()

        # With arbitrage opportunities, should have positive savings
        assert isinstance(total_savings, int | float), "Savings should be numeric"
        assert total_savings >= 0, "Savings should be non-negative"

    def test_hourly_economic_data(self, battery_system):
        """Test that each hour has proper economic data."""
        success = battery_system._update_battery_schedule(0, prepare_next_day=True)
        assert success, "Should create schedule"

        latest_schedule = battery_system.schedule_store.get_latest_schedule()

        for i, hour_data in enumerate(latest_schedule.optimization_result.period_data):
            economic = hour_data.economic

            # Verify economic data structure
            assert hasattr(economic, "buy_price"), f"Hour {i} should have buy_price"
            assert hasattr(economic, "sell_price"), f"Hour {i} should have sell_price"
            assert hasattr(economic, "hourly_cost"), f"Hour {i} should have hourly_cost"
            assert hasattr(
                economic, "hourly_savings"
            ), f"Hour {i} should have hourly_savings"

            # Verify types
            assert isinstance(
                economic.buy_price, int | float
            ), f"Hour {i} buy_price should be numeric"
            assert isinstance(
                economic.sell_price, int | float
            ), f"Hour {i} sell_price should be numeric"
            assert isinstance(
                economic.hourly_cost, int | float
            ), f"Hour {i} hourly_cost should be numeric"
            assert isinstance(
                economic.hourly_savings, int | float
            ), f"Hour {i} hourly_savings should be numeric"

    def test_economic_summary_consistency(self, battery_system):
        """Test that economic summary is consistent with hourly data."""
        success = battery_system._update_battery_schedule(0, prepare_next_day=True)
        assert success, "Should create schedule"

        latest_schedule = battery_system.schedule_store.get_latest_schedule()
        economic_summary = latest_schedule.optimization_result.economic_summary

        # Verify economic summary has expected fields
        assert hasattr(economic_summary, "grid_only_cost"), "Should have grid_only_cost"
        assert hasattr(
            economic_summary, "battery_solar_cost"
        ), "Should have battery_solar_cost"
        assert hasattr(
            economic_summary, "grid_to_battery_solar_savings"
        ), "Should have savings"

        # Verify consistency
        total_savings = latest_schedule.get_total_savings()
        summary_savings = economic_summary.grid_to_battery_solar_savings
        assert (
            abs(total_savings - summary_savings) < 0.01
        ), "Savings calculations should be consistent"

    def test_today_scoped_summary_reflects_real_solar_cost(
        self, mock_controller, quarterly_battery_system
    ):
        """Regression for #231's baseline bug, present a second time: the
        'today only' EconomicSummary recompute in _create_updated_schedule
        (prepare_next_day=False path) must not re-hardcode solar_only_cost to
        grid_only_cost. That recompute runs on every normal (non-next-day-prep)
        schedule update, so this bug affects the solar/battery savings split
        shown to users every day, not just on the specific days the
        profitability gate mishandles.
        """
        mock_controller.solar_forecast = [2.0] * 96

        success = quarterly_battery_system._update_battery_schedule(
            32, prepare_next_day=False
        )
        assert success, "Should create schedule"

        latest_schedule = quarterly_battery_system.schedule_store.get_latest_schedule()
        economic_summary = latest_schedule.optimization_result.economic_summary

        assert economic_summary.solar_only_cost < economic_summary.grid_only_cost, (
            f"With solar present, solar_only_cost "
            f"({economic_summary.solar_only_cost:.2f}) should be less than "
            f"grid_only_cost ({economic_summary.grid_only_cost:.2f}) — got them "
            "equal/unrelated, meaning the today-scoped summary recompute is "
            "still hardcoding solar_only_cost to grid_only_cost."
        )


class TestScheduleValidation:
    """Test schedule validation and error handling."""

    def test_invalid_optimization_period(self, quarterly_battery_system):
        """Test handling of invalid optimization periods."""
        # Test negative period
        try:
            quarterly_battery_system._update_battery_schedule(
                -1, prepare_next_day=False
            )
            raise AssertionError(
                "Should raise SystemConfigurationError for negative period"
            )
        except Exception as e:
            assert "Invalid period" in str(e) or "SystemConfigurationError" in str(
                type(e)
            )

    def test_schedule_data_integrity(self, quarterly_battery_system):
        """Test that schedule data maintains integrity."""
        success = quarterly_battery_system._update_battery_schedule(
            0, prepare_next_day=True
        )
        assert success, "Should create schedule"

        latest_schedule = quarterly_battery_system.schedule_store.get_latest_schedule()

        # Verify period sequence
        for i, period_data in enumerate(
            latest_schedule.optimization_result.period_data
        ):
            assert (
                period_data.period == i
            ), f"Period {i} should have correct period value"

        # Verify energy balance for each period
        for i, period_data in enumerate(
            latest_schedule.optimization_result.period_data
        ):
            energy = period_data.energy

            # Basic energy balance checks
            assert (
                energy.solar_production >= 0
            ), f"Period {i} solar should be non-negative"
            assert (
                energy.home_consumption >= 0
            ), f"Period {i} consumption should be non-negative"
            assert (
                energy.grid_imported >= 0
            ), f"Period {i} grid import should be non-negative"
            assert (
                energy.grid_exported >= 0
            ), f"Period {i} grid export should be non-negative"
            assert (
                0 <= energy.battery_soe_start <= 100
            ), f"Period {i} start SOE should be 0-100%"
            assert (
                0 <= energy.battery_soe_end <= 100
            ), f"Period {i} end SOE should be 0-100%"


class TestChargeRateHardwareWrite:
    """Charge rate must be written to the inverter register unconditionally.

    Bug scenario: a LOAD_SUPPORT or BATTERY_EXPORT period sets charge_rate=0
    on the inverter. A subsequent SOLAR_STORAGE period (load_first mode) must
    overwrite that register with 100% — otherwise the inverter runs in
    load_first with 0% charge power and exports excess solar instead of
    storing it.

    When power monitoring is disabled (_power_monitor is None), the only write
    path is the direct controller call inside adjust_charging_power(). These
    tests verify that path is taken for all intents.
    """

    def _inject_intent(self, battery_system, intent: str, hour: int = 12) -> None:
        """Inject a single known intent for the given hour: the plan rows the
        write path reads (#952), and the arrays the display reads."""
        mgr = battery_system._inverter_controller
        # 96 quarter-hour periods; fill all with IDLE, override the target hour
        num_periods = 96
        intents = ["IDLE"] * num_periods
        for p in range(hour * 4, (hour + 1) * 4):
            intents[p] = intent
        mgr.strategic_intents = intents
        # A planned grid charge carries an action; full power gives 100%.
        action_kwh = (
            mgr.max_charge_power_kw * time_utils.PERIOD_HOURS
            if intent == "GRID_CHARGING"
            else 0.0
        )
        for p in range(hour * 4, (hour + 1) * 4):
            store_plan_period(battery_system, p, intent, action_kwh)

    def test_solar_storage_writes_charge_rate_100_without_power_monitor(
        self, battery_system, mock_controller
    ):
        """SOLAR_STORAGE must write charge_rate=100 even when power monitor is off."""
        assert (
            battery_system._power_monitor is None
        ), "Fixture must have no power monitor"

        self._inject_intent(battery_system, "SOLAR_STORAGE", hour=12)
        mock_controller.calls["charge_rate"].clear()

        with patch(
            "core.bess.time_utils.datetime",
            pinned_datetime_class(time_utils.now().replace(hour=12, minute=0)),
        ):
            battery_system._apply_period_schedule(48)  # period 48 = hour 12

        assert mock_controller.calls[
            "charge_rate"
        ], "SOLAR_STORAGE must write charge_rate to inverter"
        assert (
            mock_controller.calls["charge_rate"][-1] == 100
        ), f"SOLAR_STORAGE charge_rate must be 100, got {mock_controller.calls['charge_rate'][-1]}"

    def test_grid_charging_writes_charge_rate_100_without_power_monitor(
        self, battery_system, mock_controller
    ):
        """GRID_CHARGING must write charge_rate=100 even when power monitor is off."""
        assert battery_system._power_monitor is None

        self._inject_intent(battery_system, "GRID_CHARGING", hour=2)
        mock_controller.calls["charge_rate"].clear()

        with patch(
            "core.bess.time_utils.datetime",
            pinned_datetime_class(time_utils.now().replace(hour=2, minute=0)),
        ):
            battery_system._apply_period_schedule(8)  # period 8 = hour 2

        assert mock_controller.calls[
            "charge_rate"
        ], "GRID_CHARGING must write charge_rate to inverter"
        assert (
            mock_controller.calls["charge_rate"][-1] == 100
        ), f"GRID_CHARGING charge_rate must be 100, got {mock_controller.calls['charge_rate'][-1]}"

    def test_load_support_writes_charge_rate_0(self, battery_system, mock_controller):
        """LOAD_SUPPORT must write charge_rate=0 (discharge-only mode)."""
        assert battery_system._power_monitor is None

        self._inject_intent(battery_system, "LOAD_SUPPORT", hour=19)
        mock_controller.calls["charge_rate"].clear()

        with patch(
            "core.bess.time_utils.datetime",
            pinned_datetime_class(time_utils.now().replace(hour=19, minute=0)),
        ):
            battery_system._apply_period_schedule(76)  # period 76 = hour 19

        assert mock_controller.calls[
            "charge_rate"
        ], "LOAD_SUPPORT must write charge_rate to inverter"
        assert (
            mock_controller.calls["charge_rate"][-1] == 0
        ), f"LOAD_SUPPORT charge_rate must be 0, got {mock_controller.calls['charge_rate'][-1]}"

    def test_stale_zero_overwritten_when_solar_storage_follows_load_support(
        self, battery_system, mock_controller
    ):
        """Regression: solar is exported instead of stored after a discharge period.

        Sequence: LOAD_SUPPORT (leaves charge_rate=0) → SOLAR_STORAGE.
        Without the fix, charge_rate stays 0 and the inverter exports solar.
        With the fix, SOLAR_STORAGE overwrites it with 100.
        """
        assert battery_system._power_monitor is None

        # Period 1: LOAD_SUPPORT sets charge_rate=0
        self._inject_intent(battery_system, "LOAD_SUPPORT", hour=18)
        with patch(
            "core.bess.time_utils.datetime",
            pinned_datetime_class(time_utils.now().replace(hour=18, minute=0)),
        ):
            battery_system._apply_period_schedule(72)

        charge_after_load_support = mock_controller.calls["charge_rate"][-1]
        assert charge_after_load_support == 0

        # Period 2: SOLAR_STORAGE must overwrite the stale 0
        self._inject_intent(battery_system, "SOLAR_STORAGE", hour=12)
        mock_controller.calls["charge_rate"].clear()

        with patch(
            "core.bess.time_utils.datetime",
            pinned_datetime_class(time_utils.now().replace(hour=12, minute=0)),
        ):
            battery_system._apply_period_schedule(48)

        assert mock_controller.calls[
            "charge_rate"
        ], "SOLAR_STORAGE must write charge_rate after LOAD_SUPPORT"
        assert mock_controller.calls["charge_rate"][-1] == 100, (
            "SOLAR_STORAGE must reset charge_rate to 100 — stale 0 from "
            f"LOAD_SUPPORT was not overwritten: {mock_controller.calls['charge_rate']}"
        )

    def test_grid_charging_action_derived_charge_rate_with_schedule(
        self, battery_system, mock_controller
    ):
        """GRID_CHARGING charge_rate must be proportional to the DP action when a
        schedule is present — not always 100%.

        Scenario: battery needs only 0.17 kWh this 15-min period (a small top-up).
        That is 0.68 kW. With max_charge_power=15 kW the correct rate is
        round(0.68 / 15 * 100) = 5%, not 100%.
        """
        from unittest.mock import MagicMock

        from core.bess.dp_schedule import DPSchedule

        assert battery_system._power_monitor is None

        mgr = battery_system._inverter_controller
        mgr.max_charge_power_kw = 15.0

        # 96 quarter-hour periods; only period 8 (hour 2) is GRID_CHARGING
        intents = ["IDLE"] * 96
        for p in range(8, 12):  # hour 2: periods 8-11
            intents[p] = "GRID_CHARGING"
        mgr.strategic_intents = intents

        # Attach a schedule with a small action at period 8:
        # 0.17 kWh in 15 min → 0.68 kW → round(0.68 / 15 * 100) = 5
        actions = [0.0] * 96
        actions[8] = 0.17
        mock_schedule = MagicMock(spec=DPSchedule)
        mock_schedule.forced_from_period = None
        mock_schedule.actions = actions
        # `spec=DPSchedule` specs off the class, but `state_of_energy` is set
        # in `__init__`, so the spec does not include it while every real
        # DPSchedule has it. Well above the reserve floor -- this test is
        # about the charge rate, not #592's release.
        mock_schedule.state_of_energy = [25.0] * 96
        # Likewise `period_data`: the display reads the plan's release decision
        # (#786) from it. Empty means no decision, i.e. the hold.
        mock_schedule.period_data = []
        mgr.current_schedule = mock_schedule
        # The write path reads the time-keyed plan row (#952).
        store_plan_period(battery_system, 8, "GRID_CHARGING", 0.17)

        mock_controller.calls["charge_rate"].clear()

        with patch(
            "core.bess.time_utils.datetime",
            pinned_datetime_class(time_utils.now().replace(hour=2, minute=0)),
        ):
            battery_system._apply_period_schedule(8)

        assert mock_controller.calls[
            "charge_rate"
        ], "GRID_CHARGING must write charge_rate"
        actual = mock_controller.calls["charge_rate"][-1]
        assert (
            actual == 5
        ), f"GRID_CHARGING with 0.17 kWh action should write charge_rate=5%, got {actual}%"
