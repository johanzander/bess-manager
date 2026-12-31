"""Behavioral tests for the SolaX inverter controller.

Tests verify WHAT the system does, not HOW it does it internally.
"""

from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest

from core.bess.settings import BatterySettings
from core.bess.solax_controller import SolaxController


def make_intents(hourly: dict[int, str], default: str = "IDLE") -> list[str]:
    """Convert hourly intent map to 96 quarterly intents."""
    quarterly = [default] * 96
    for hour, intent in hourly.items():
        for p in range(hour * 4, (hour + 1) * 4):
            quarterly[p] = intent
    return quarterly


def make_schedule_mock(intents: list[str]) -> MagicMock:
    """Create a DPSchedule-like mock with the given intents."""
    schedule = MagicMock()
    schedule.forced_from_period = None
    schedule.original_dp_results = {"strategic_intent": intents}
    schedule.actions = [0.0] * len(intents)
    return schedule


@pytest.fixture
def battery_settings() -> BatterySettings:
    return BatterySettings(
        total_capacity=10.0,
        max_charge_power_kw=5.0,
        max_discharge_power_kw=5.0,
        min_soc=15.0,
        max_soc=95.0,
    )


@pytest.fixture
def controller(battery_settings: BatterySettings) -> SolaxController:
    return SolaxController(battery_settings=battery_settings)


@pytest.fixture
def solax_controller(battery_settings: BatterySettings) -> SolaxController:
    return SolaxController(battery_settings=battery_settings)


# ── Active TOU intervals ──────────────────────────────────────────────────────


class TestActiveTouIntervals:
    def test_active_tou_intervals_is_always_empty(
        self, controller: SolaxController
    ) -> None:
        assert controller.active_tou_intervals == []

    def test_active_tou_intervals_empty_after_schedule_loaded(
        self, controller: SolaxController
    ) -> None:
        intents = make_intents({2: "GRID_CHARGING", 20: "LOAD_SUPPORT"})
        controller.apply_intents(make_schedule_mock(intents))

        assert controller.active_tou_intervals == []


# ── apply_intents ───────────────────────────────────────────────────────────


class TestApplyIntents:
    def test_strategic_intents_stored_after_apply_intents(
        self, controller: SolaxController
    ) -> None:
        intents = make_intents({2: "GRID_CHARGING"})
        controller.apply_intents(make_schedule_mock(intents))

        assert controller.strategic_intents == intents

    def test_current_schedule_stored_after_apply_intents(
        self, controller: SolaxController
    ) -> None:
        schedule = make_schedule_mock(["IDLE"] * 96)
        controller.apply_intents(schedule)

        assert controller.current_schedule is schedule


# ── sync_to_hardware ────────────────────────────────────────────────


class TestWriteScheduleToHardware:
    def test_returns_zero_writes_zero_disables(
        self, controller: SolaxController
    ) -> None:
        mock_hw = MagicMock()
        writes, disables = controller.sync_to_hardware(mock_hw, 0)

        assert writes == 0
        assert disables == 0

    def test_does_not_call_any_hardware_method(
        self, controller: SolaxController
    ) -> None:
        mock_hw = MagicMock()
        controller.sync_to_hardware(mock_hw, 0)

        mock_hw.assert_not_called()


# ── _write_period_to_hardware: IDLE / SOLAR_STORAGE ──────────────────────────


class TestWritePeriodToHardwareDisablesVppForIdle:
    def test_idle_intent_disables_vpp(self, controller: SolaxController) -> None:
        mock_hw = MagicMock()
        controller._write_period_to_hardware(
            mock_hw, grid_charge=False, discharge_rate=0
        )

        mock_hw.set_solax_vpp_disabled.assert_called_once()
        mock_hw.set_solax_active_power_control.assert_not_called()

    def test_solar_storage_also_disables_vpp(self, controller: SolaxController) -> None:
        # SOLAR_STORAGE maps to grid_charge=False, discharge_rate=0
        mock_hw = MagicMock()
        controller._write_period_to_hardware(
            mock_hw, grid_charge=False, discharge_rate=0
        )

        mock_hw.set_solax_vpp_disabled.assert_called_once()


# ── _write_period_to_hardware: GRID_CHARGING ─────────────────────────────────


class TestWritePeriodToHardwareGridCharging:
    def test_grid_charging_calls_active_power_control(
        self, controller: SolaxController
    ) -> None:
        mock_hw = MagicMock()
        controller._write_period_to_hardware(
            mock_hw, grid_charge=True, discharge_rate=0
        )

        mock_hw.set_solax_active_power_control.assert_called_once()
        mock_hw.set_solax_vpp_disabled.assert_not_called()

    def test_grid_charging_power_is_positive_watts(
        self, controller: SolaxController
    ) -> None:
        mock_hw = MagicMock()
        controller._write_period_to_hardware(
            mock_hw, grid_charge=True, discharge_rate=0
        )

        watts = mock_hw.set_solax_active_power_control.call_args.args[0]
        assert watts > 0

    def test_grid_charging_power_matches_max_charge_setting(
        self, controller: SolaxController, battery_settings: BatterySettings
    ) -> None:
        mock_hw = MagicMock()
        controller._write_period_to_hardware(
            mock_hw, grid_charge=True, discharge_rate=0
        )

        expected_watts = int(battery_settings.max_charge_power_kw * 1000)
        watts = mock_hw.set_solax_active_power_control.call_args.args[0]
        assert watts == expected_watts

    def test_grid_charging_scales_to_plan_throttled_rate(
        self, controller: SolaxController, battery_settings: BatterySettings
    ) -> None:
        """#754: a fuse-throttled GRID_CHARGING plan must command the
        actual planned rate, not always max power -- same defect as
        SolaxModbusGrowattController's VPP path, independently present here
        since neither controller reads the plan's own action magnitude for
        charging.

        `charge_rate` is supplied by the caller (BatterySystemManager, which
        computes it from the exact period's action) rather than derived here
        from wall-clock time -- see `InverterController.apply_period`'s
        docstring for why a local re-derivation is unsafe under retry (#754
        code review).

        Command-level assertion, not an R==P scenario -- see the matching
        note on
        test_solax_modbus_growatt_vpp.py::test_grid_charging_writes_plan_throttled_rate:
        no execution model can express a distinct realized outcome for a
        throttled vs. full-rate charge command without changing shared DP
        physics (`_period_flows`/`_state_transition`), and SolaX has no
        `simulate_vpp`-equivalent execution model at all today."""
        mock_hw = MagicMock()
        controller._write_period_to_hardware(
            mock_hw,
            grid_charge=True,
            discharge_rate=0,
            # 0.4 kWh / 15 min == 1.6 kW, well below this fixture's 5.0 kW
            # max_charge_power_kw -- rounds up (Phase 4c) to 32%.
            charge_rate=32,
        )

        expected_watts = int(battery_settings.max_charge_power_kw * 0.32 * 1000)
        watts = mock_hw.set_solax_active_power_control.call_args.args[0]
        assert watts == expected_watts

    def test_grid_charging_ignores_current_wall_clock_period(
        self, controller: SolaxController, battery_settings: BatterySettings
    ) -> None:
        """#754 code review: a retried write (BatterySystemManager's +3/+8
        min retry) replays the *original* period's grid_charge and
        charge_rate together, frozen at the same time -- so the command
        must reflect the passed charge_rate regardless of what the wall
        clock says "now" is, even when the current period's own plan
        (period 9, GRID_CHARGING at a different rate) would suggest
        something else. Proves the fix no longer reads
        self.current_schedule/self.strategic_intents for this at all.
        """
        intents = make_intents({2: "GRID_CHARGING"})
        schedule = make_schedule_mock(intents)
        schedule.actions[9] = 3.2  # period 9's own, unrelated action -- ignored
        controller.apply_intents(schedule)

        mock_hw = MagicMock()
        with patch("core.bess.solax_controller.time_utils") as mock_time:
            # Wall clock says period 9, but this call replays period 8's
            # charge_rate (32%), as a retry would.
            mock_time.now.return_value = datetime(2026, 5, 20, 2, 15, 0)
            controller._write_period_to_hardware(
                mock_hw, grid_charge=True, discharge_rate=0, charge_rate=32
            )

        expected_watts = int(battery_settings.max_charge_power_kw * 0.32 * 1000)
        watts = mock_hw.set_solax_active_power_control.call_args.args[0]
        assert watts == expected_watts


# ── _write_period_to_hardware: LOAD_SUPPORT / BATTERY_EXPORT ───────────────


class TestWritePeriodToHardwareDischarge:
    def test_full_discharge_rate_calls_active_power_control(
        self, controller: SolaxController
    ) -> None:
        mock_hw = MagicMock()
        controller._write_period_to_hardware(
            mock_hw, grid_charge=False, discharge_rate=100
        )

        mock_hw.set_solax_active_power_control.assert_called_once()
        mock_hw.set_solax_vpp_disabled.assert_not_called()

    def test_full_discharge_rate_produces_negative_watts(
        self, controller: SolaxController
    ) -> None:
        mock_hw = MagicMock()
        controller._write_period_to_hardware(
            mock_hw, grid_charge=False, discharge_rate=100
        )

        watts = mock_hw.set_solax_active_power_control.call_args.args[0]
        assert watts < 0

    def test_full_discharge_equals_max_discharge_power(
        self, controller: SolaxController, battery_settings: BatterySettings
    ) -> None:
        mock_hw = MagicMock()
        controller._write_period_to_hardware(
            mock_hw, grid_charge=False, discharge_rate=100
        )

        expected_watts = -int(battery_settings.max_discharge_power_kw * 1000)
        watts = mock_hw.set_solax_active_power_control.call_args.args[0]
        assert watts == expected_watts

    def test_partial_discharge_rate_scales_proportionally(
        self, controller: SolaxController, battery_settings: BatterySettings
    ) -> None:
        mock_hw = MagicMock()
        controller._write_period_to_hardware(
            mock_hw, grid_charge=False, discharge_rate=50
        )

        expected_watts = -int(battery_settings.max_discharge_power_kw * 0.50 * 1000)
        watts = mock_hw.set_solax_active_power_control.call_args.args[0]
        assert watts == expected_watts

    def test_zero_discharge_rate_disables_vpp(
        self, controller: SolaxController
    ) -> None:
        mock_hw = MagicMock()
        controller._write_period_to_hardware(
            mock_hw, grid_charge=False, discharge_rate=0
        )

        mock_hw.set_solax_vpp_disabled.assert_called_once()
        mock_hw.set_solax_active_power_control.assert_not_called()


# ── evaluate_intents ──────────────────────────────────────────────────────────


class TestEvaluateIntentsSolax:
    def test_no_change_when_intents_identical(
        self, controller: SolaxController
    ) -> None:
        intents = make_intents({2: "GRID_CHARGING"})
        controller.apply_intents(make_schedule_mock(intents), current_period=0)

        differs, _ = controller.evaluate_intents(make_schedule_mock(intents))

        assert differs is False

    def test_detects_change_when_intents_differ(
        self, controller: SolaxController
    ) -> None:
        controller.apply_intents(
            make_schedule_mock(make_intents({2: "GRID_CHARGING"})), current_period=0
        )

        differs, reason = controller.evaluate_intents(
            make_schedule_mock(make_intents({10: "BATTERY_EXPORT"}))
        )

        assert differs is True
        assert reason

    def test_respects_from_period(self, controller: SolaxController) -> None:
        controller.apply_intents(
            make_schedule_mock(make_intents({0: "GRID_CHARGING"})), current_period=0
        )

        # Period 0-3 differs, but evaluate_intents starts at period 8 -> no diff
        differs, _ = controller.evaluate_intents(
            make_schedule_mock(make_intents({})), current_period=8
        )

        assert differs is False


# ── sync_soc_limits ───────────────────────────────────────────────────────────


class TestSyncSocLimits:
    def test_sync_soc_limits_calls_set_solax_min_soc_on_mismatch(
        self, controller: SolaxController, battery_settings: BatterySettings
    ) -> None:
        mock_hw = MagicMock()
        mock_hw.get_solax_power_control_mode.return_value = "Self Use Mode"
        mock_hw.get_solax_min_soc.return_value = int(battery_settings.min_soc) + 1
        controller.sync_soc_limits(mock_hw)

        mock_hw.set_solax_min_soc.assert_called_once_with(int(battery_settings.min_soc))

    def test_sync_soc_limits_uses_battery_settings_min_soc(
        self, battery_settings: BatterySettings
    ) -> None:
        battery_settings.min_soc = 20.0
        ctrl = SolaxController(battery_settings=battery_settings)
        mock_hw = MagicMock()
        mock_hw.get_solax_power_control_mode.return_value = "Self Use Mode"
        mock_hw.get_solax_min_soc.return_value = 10
        ctrl.sync_soc_limits(mock_hw)

        mock_hw.set_solax_min_soc.assert_called_once_with(20)

    def test_sync_soc_limits_skips_write_when_no_mismatch(
        self, controller: SolaxController, battery_settings: BatterySettings
    ) -> None:
        mock_hw = MagicMock()
        mock_hw.get_solax_power_control_mode.return_value = "Self Use Mode"
        mock_hw.get_solax_min_soc.return_value = int(battery_settings.min_soc)
        controller.sync_soc_limits(mock_hw)

        mock_hw.set_solax_min_soc.assert_not_called()


# ── initialize_hardware ────────────────────────────────────────────────────────


class TestInitializeHardware:
    def test_initialize_hardware_syncs_soc_limits(
        self, controller: SolaxController, battery_settings: BatterySettings
    ) -> None:
        mock_hw = MagicMock()
        mock_hw.get_solax_power_control_mode.return_value = "Self Use Mode"
        mock_hw.get_solax_min_soc.return_value = int(battery_settings.min_soc) + 1

        controller.initialize_hardware(mock_hw)

        mock_hw.set_solax_min_soc.assert_called_once_with(int(battery_settings.min_soc))


# ── check_health ──────────────────────────────────────────────────────────────


class TestCheckHealth:
    def test_returns_list(self, controller: SolaxController) -> None:
        mock_hw = MagicMock()
        mock_hw.get_solax_power_control_mode.return_value = "Self Use Mode"
        result = controller.check_health(mock_hw)
        assert isinstance(result, list)

    def test_ok_when_power_control_mode_readable(
        self, controller: SolaxController
    ) -> None:
        mock_hw = MagicMock()
        mock_hw.get_solax_power_control_mode.return_value = "Self Use Mode"
        result = controller.check_health(mock_hw)

        assert any(item["status"] == "OK" for item in result)

    def test_error_when_power_control_mode_returns_none(
        self, controller: SolaxController
    ) -> None:
        mock_hw = MagicMock()
        mock_hw.get_solax_power_control_mode.return_value = None
        result = controller.check_health(mock_hw)

        assert any(item["status"] == "ERROR" for item in result)

    def test_error_when_power_control_mode_raises(
        self, controller: SolaxController
    ) -> None:
        mock_hw = MagicMock()
        mock_hw.get_solax_power_control_mode.side_effect = ValueError(
            "entity not configured"
        )
        result = controller.check_health(mock_hw)

        assert any(item["status"] == "ERROR" for item in result)


# ── get_all_tou_segments ──────────────────────────────────────────────────────


class TestGetAllTouSegments:
    def test_returns_default_segment_when_no_schedule(
        self, controller: SolaxController
    ) -> None:
        segments = controller.get_all_tou_segments()

        assert len(segments) == 1
        assert segments[0]["is_default"] is True

    def test_returns_segments_from_loaded_schedule(
        self, controller: SolaxController
    ) -> None:
        intents = make_intents({2: "GRID_CHARGING", 20: "LOAD_SUPPORT"})
        controller.apply_intents(make_schedule_mock(intents))

        segments = controller.get_all_tou_segments()

        # Should have multiple segments, not the default placeholder
        assert len(segments) > 1
        assert all("is_default" not in seg for seg in segments)

    def test_all_segments_have_required_fields(
        self, controller: SolaxController
    ) -> None:
        intents = make_intents({2: "GRID_CHARGING"})
        controller.apply_intents(make_schedule_mock(intents))

        segments = controller.get_all_tou_segments()
        required_fields = {
            "segment_id",
            "start_time",
            "end_time",
            "vpp_power_pct",
            "vpp_remote_control",
            "enabled",
        }

        for segment in segments:
            assert required_fields.issubset(segment.keys())

    def test_get_all_tou_segments_solar_export_reflects_self_use_not_a_hold(
        self, solax_controller
    ) -> None:
        solax_controller.strategic_intents = ["SOLAR_EXPORT"] * 4
        solax_controller.current_schedule = None
        segments = solax_controller.get_all_tou_segments()
        assert len(segments) == 1
        segment = segments[0]
        assert "batt_mode" not in segment
        assert segment["vpp_power_pct"] == 0
        assert segment["vpp_remote_control"] is False  # SolaX's real (unfixed) behavior


# ── _vpp_display_state ────────────────────────────────────────────────────────


class TestVppDisplayState:
    """_vpp_display_state must mirror _write_period_to_hardware exactly —
    same three branches, same sign convention (power_pct as percent of
    max, matching the discharge_rate parameter it's built from)."""

    def test_grid_charge_shows_full_positive_power_remote_enabled(
        self, solax_controller
    ):
        power_pct, remote_control = solax_controller._vpp_display_state(
            grid_charge=True, discharge_rate=0
        )
        assert (power_pct, remote_control) == (100, True)

    def test_discharge_shows_negative_power_remote_enabled(self, solax_controller):
        power_pct, remote_control = solax_controller._vpp_display_state(
            grid_charge=False, discharge_rate=60
        )
        assert (power_pct, remote_control) == (-60, True)

    def test_idle_shows_zero_power_remote_disabled(self, solax_controller):
        """Matches _write_period_to_hardware's `set_solax_vpp_disabled()`
        branch (grid_charge=False, discharge_rate=0) -- self-use passthrough,
        NOT a grid-first hold. SolaX has no block_passive_charging
        equivalent (see TODO.md gap note)."""
        power_pct, remote_control = solax_controller._vpp_display_state(
            grid_charge=False, discharge_rate=0
        )
        assert (power_pct, remote_control) == (0, False)
