"""Tests for SolaxModbusGrowattController single-segment TOU approach.

Verifies that the Modbus controller:
- Uses a single TOU segment (slot 1) instead of 9
- Only writes TOU segment when mode changes
- Disables legacy segments 2-9 on startup
- Correctly maps strategic intents to TOU modes
"""

from unittest.mock import patch

import pytest  # type: ignore

from core.bess.dp_schedule import DPSchedule
from core.bess.settings import BatterySettings
from core.bess.solax_modbus_growatt_controller import SolaxModbusGrowattController
from core.bess.tests.conftest import MockHomeAssistantController
from core.bess.tests.helpers import make_target, pinned_datetime_class
from core.bess.time_utils import TIMEZONE


def hourly_to_quarterly(
    hourly_intents: dict[int, str], default: str = "IDLE"
) -> list[str]:
    """Convert hourly strategic intents to quarterly (96 periods)."""
    quarterly = [default] * 96
    for hour, intent in hourly_intents.items():
        for period in range(hour * 4, (hour + 1) * 4):
            quarterly[period] = intent
    return quarterly


def make_schedule(intents: list[str]) -> DPSchedule:
    """Create a minimal DPSchedule with strategic intents."""
    return DPSchedule(
        actions=[0.0] * len(intents),
        state_of_energy=[25.0] * (len(intents) + 1),
        prices=[0.1] * len(intents),
        original_dp_results={"strategic_intent": intents},
    )


@pytest.fixture
def battery_settings():
    return BatterySettings(
        total_capacity=50.0,
        max_charge_power_kw=5.0,
        max_discharge_power_kw=5.0,
        min_soc=10.0,
        max_soc=95.0,
        cycle_cost_per_kwh=0.05,
    )


@pytest.fixture
def controller(battery_settings):
    return SolaxModbusGrowattController(battery_settings)


@pytest.fixture
def mock_ha():
    return MockHomeAssistantController()


class TestApplyIntents:
    """Test that apply_intents stores intents without computing TOU intervals."""

    def test_stores_strategic_intents(self, controller):
        intents = hourly_to_quarterly({2: "GRID_CHARGING", 18: "LOAD_SUPPORT"})
        schedule = make_schedule(intents)

        controller.apply_intents(schedule, current_period=0)

        assert controller.strategic_intents == intents
        assert controller.current_schedule is schedule

    def test_no_9_segment_tou_computation(self, controller):
        """Single-segment controller should NOT build 9-segment TOU intervals."""
        intents = hourly_to_quarterly(
            dict.fromkeys(range(12), "GRID_CHARGING")  # 12 hours of charging
        )
        schedule = make_schedule(intents)

        controller.apply_intents(schedule, current_period=0)

        # Should not have built multi-segment TOU intervals
        # (parent would create multiple segments for 12 hours of charging)
        assert len(controller.tou_intervals) <= 1


class TestApplyPeriod:
    """Test per-period mode updates via apply_period."""

    def _apply_at_period(self, controller, mock_ha, period, intent):
        """Helper: set strategic intents and call apply_period for a given period."""
        from datetime import datetime

        hour = period // 4
        minute = (period % 4) * 15

        with patch(
            "core.bess.time_utils.datetime",
            pinned_datetime_class(datetime(2026, 5, 20, hour, minute, tzinfo=TIMEZONE)),
        ):
            grid_charge, discharge_rate, block_passive_charging = (
                controller.compute_rates_for_period(period, 0.0)
            )
            controller.apply_period(
                mock_ha,
                make_target(
                    period_index=period,
                    intent=intent,
                    grid_charge=grid_charge,
                    discharge_rate=discharge_rate,
                    block_passive_charging=block_passive_charging,
                ),
            )

    def test_mode_follows_the_target_not_the_arrays(
        self,
        controller: SolaxModbusGrowattController,
        mock_ha: MockHomeAssistantController,
    ) -> None:
        """#952: the TOU mode comes from the target the manager derived from
        the time-keyed plan. At 23:55 the arrays hold tomorrow's plan, so a
        lookup by quarter index would set the wrong day's mode."""
        controller.apply_intents(make_schedule(["IDLE"] * 96), current_period=0)

        controller.apply_period(
            mock_ha,
            make_target(period_index=95, intent="GRID_CHARGING", grid_charge=True),
        )

        assert mock_ha.calls["tou_segments"][-1]["batt_mode"] == "battery_first"

    def test_mode_changes_trigger_tou_write(self, controller, mock_ha):
        """TOU segment should be written when mode changes."""
        intents = hourly_to_quarterly({0: "IDLE", 2: "GRID_CHARGING", 4: "IDLE"})
        schedule = make_schedule(intents)
        controller.apply_intents(schedule, current_period=0)

        # Period 0 (00:00): IDLE -> load_first
        # Initial mode is None, so first period should trigger a write
        self._apply_at_period(controller, mock_ha, 0, "IDLE")
        assert len(mock_ha.calls["tou_segments"]) == 1
        seg = mock_ha.calls["tou_segments"][-1]
        assert seg["enabled"] is False  # load_first disables segment

        # Period 8 (02:00): GRID_CHARGING -> battery_first
        self._apply_at_period(controller, mock_ha, 8, "GRID_CHARGING")
        assert len(mock_ha.calls["tou_segments"]) == 2
        seg = mock_ha.calls["tou_segments"][-1]
        assert seg["batt_mode"] == "battery_first"
        assert seg["enabled"] is True
        assert seg["start_time"] == "00:00"
        assert seg["end_time"] == "23:59"

    def test_same_mode_skips_write(self, controller, mock_ha):
        """No TOU write when mode hasn't changed."""
        intents = hourly_to_quarterly({0: "IDLE"})
        schedule = make_schedule(intents)
        controller.apply_intents(schedule, current_period=0)

        # First apply: writes because _last_written_tou_mode is None
        self._apply_at_period(controller, mock_ha, 0, "IDLE")
        initial_writes = len(mock_ha.calls["tou_segments"])

        # Second apply same mode: no new TOU write
        self._apply_at_period(controller, mock_ha, 4, "IDLE")
        assert len(mock_ha.calls["tou_segments"]) == initial_writes

    def test_mode_is_restored_after_a_failed_write_that_landed(
        self,
        controller: SolaxModbusGrowattController,
        mock_ha: MockHomeAssistantController,
    ) -> None:
        """#875: a segment write can error and still reach the inverter, so
        the mode after a failed write is unknown and the next one must be sent."""
        schedule = make_schedule(hourly_to_quarterly({2: "GRID_CHARGING"}))
        controller.apply_intents(schedule, current_period=0)
        self._apply_at_period(controller, mock_ha, 0, "IDLE")

        register: list[str] = []

        def landed_then_errored(**kwargs: object) -> None:
            register.append(str(kwargs["batt_mode"]))
            raise RuntimeError("500 Server Error")

        def landed(**kwargs: object) -> None:
            register.append(str(kwargs["batt_mode"]))

        mock_ha.set_tou_segment_via_entities = landed_then_errored  # type: ignore[method-assign,assignment]
        self._apply_at_period(controller, mock_ha, 8, "GRID_CHARGING")

        mock_ha.set_tou_segment_via_entities = landed  # type: ignore[method-assign,assignment]
        self._apply_at_period(controller, mock_ha, 16, "IDLE")

        assert register == ["battery_first", "load_first"]

    def test_unchanged_mode_logs_skip_at_info(
        self,
        controller: SolaxModbusGrowattController,
        mock_ha: MockHomeAssistantController,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """#717: a period that leaves the TOU mode unchanged must still leave an
        INFO trace. The 2026-08-19 report had load_first already active on the
        neighbouring periods, so no segment write was issued and the bundle
        showed nothing at all about the TOU mode for that hour."""
        import logging

        intents = hourly_to_quarterly({0: "IDLE"})
        schedule = make_schedule(intents)
        controller.apply_intents(schedule, current_period=0)
        controller._last_written_tou_mode = "load_first"  # already at target

        with caplog.at_level(
            logging.INFO, logger="core.bess.solax_modbus_growatt_controller"
        ):
            self._apply_at_period(controller, mock_ha, 4, "IDLE")

        assert len(mock_ha.calls["tou_segments"]) == 0  # no write, as expected
        assert any(
            r.levelno == logging.INFO
            and "tou segment 1 mode" in r.getMessage().lower()
            and "unchanged" in r.getMessage().lower()
            for r in caplog.records
        )

    def test_grid_first_mode(self, controller, mock_ha):
        """BATTERY_EXPORT should set grid_first mode."""
        intents = hourly_to_quarterly({10: "BATTERY_EXPORT"})
        schedule = make_schedule(intents)
        controller.apply_intents(schedule, current_period=0)

        # Set initial mode
        controller._last_written_tou_mode = "load_first"

        self._apply_at_period(controller, mock_ha, 40, "BATTERY_EXPORT")
        seg = mock_ha.calls["tou_segments"][-1]
        assert seg["batt_mode"] == "grid_first"
        assert seg["enabled"] is True

    def test_full_mode_cycle(self, controller, mock_ha):
        """Test complete cycle: load_first -> battery_first -> grid_first -> load_first."""
        intents = hourly_to_quarterly(
            {
                0: "IDLE",
                2: "GRID_CHARGING",
                6: "BATTERY_EXPORT",
                10: "LOAD_SUPPORT",
            }
        )
        schedule = make_schedule(intents)
        controller.apply_intents(schedule, current_period=0)

        modes_written = []

        # Period 0: IDLE -> load_first
        self._apply_at_period(controller, mock_ha, 0, "IDLE")
        modes_written.append(controller._last_written_tou_mode)

        # Period 8: GRID_CHARGING -> battery_first
        self._apply_at_period(controller, mock_ha, 8, "GRID_CHARGING")
        modes_written.append(controller._last_written_tou_mode)

        # Period 24: BATTERY_EXPORT -> grid_first
        self._apply_at_period(controller, mock_ha, 24, "BATTERY_EXPORT")
        modes_written.append(controller._last_written_tou_mode)

        # Period 40: LOAD_SUPPORT -> load_first
        self._apply_at_period(controller, mock_ha, 40, "LOAD_SUPPORT")
        modes_written.append(controller._last_written_tou_mode)

        assert modes_written == [
            "load_first",
            "battery_first",
            "grid_first",
            "load_first",
        ]

    def test_per_period_always_sets_grid_charge_and_discharge(
        self, controller, mock_ha
    ):
        """grid_charge and discharge_rate are always written, regardless of mode change."""
        intents = hourly_to_quarterly({0: "GRID_CHARGING"})
        schedule = make_schedule(intents)
        controller.apply_intents(schedule, current_period=0)

        self._apply_at_period(controller, mock_ha, 0, "GRID_CHARGING")

        assert len(mock_ha.calls["grid_charge"]) == 1
        assert mock_ha.calls["grid_charge"][-1] is True
        assert len(mock_ha.calls["discharge_rate"]) == 1

    def test_load_first_writes_zero_ems_discharge_rate(self, controller, mock_ha):
        """EMS discharge rate=0 must be written in load_first mode (experimental).

        #166 previously gated this write out, on the unconfirmed theory that
        writing discharge_rate=0 to the EMS register disables the inverter's
        native self-use discharge. That gate left SOLAR_STORAGE/IDLE with a
        stale discharge_rate register (reported against #200 by Doodlehusse).
        This beta build removes the gate to test on real GEN4 hardware — it
        now writes unconditionally, same as GrowattMinController's cloud path.
        """
        intents = hourly_to_quarterly({0: "IDLE"})
        schedule = make_schedule(intents)
        controller.apply_intents(schedule, current_period=0)
        controller._last_written_tou_mode = "load_first"

        self._apply_at_period(controller, mock_ha, 0, "IDLE")

        assert mock_ha.calls["discharge_rate"] == [0]

    def test_load_first_writes_nonzero_load_support_discharge_rate(
        self, controller, mock_ha
    ):
        """LOAD_SUPPORT's real discharge rate must reach the inverter.

        Regression test for #200: LOAD_SUPPORT maps to load_first, same as
        IDLE, and both now write discharge_rate unconditionally (see
        test_load_first_writes_zero_ems_discharge_rate above).
        """
        from datetime import datetime

        intents = hourly_to_quarterly({0: "LOAD_SUPPORT"})
        schedule = make_schedule(intents)
        controller.apply_intents(schedule, current_period=0)
        controller._last_written_tou_mode = "load_first"

        with patch(
            "core.bess.time_utils.datetime",
            pinned_datetime_class(datetime(2026, 5, 20, 0, 0, tzinfo=TIMEZONE)),
        ):
            # -2.0 kW discharge -> non-zero discharge_rate for LOAD_SUPPORT
            grid_charge, discharge_rate, block_passive_charging = (
                controller.compute_rates_for_period(0, -2.0)
            )
            assert discharge_rate > 0  # sanity: scenario must produce a rate
            controller.apply_period(
                mock_ha,
                make_target(
                    grid_charge=grid_charge,
                    discharge_rate=discharge_rate,
                    block_passive_charging=block_passive_charging,
                ),
            )

        assert mock_ha.calls["discharge_rate"] == [discharge_rate]


class TestWriteScheduleToHardware:
    """Test sync_to_hardware initialises segment 1."""

    def test_sets_initial_mode(self, controller, mock_ha):
        intents = hourly_to_quarterly({2: "GRID_CHARGING"})
        schedule = make_schedule(intents)
        controller.apply_intents(schedule, current_period=0)

        writes, _disables = controller.sync_to_hardware(mock_ha, effective_period=8)

        assert writes == 1
        seg = mock_ha.calls["tou_segments"][-1]
        assert seg["segment_id"] == 1
        assert seg["batt_mode"] == "battery_first"
        assert seg["enabled"] is True
        assert seg["start_time"] == "00:00"
        assert seg["end_time"] == "23:59"

    def test_idle_schedule_disables_segment(self, controller, mock_ha):
        intents = hourly_to_quarterly({})  # all IDLE
        schedule = make_schedule(intents)
        controller.apply_intents(schedule, current_period=0)

        controller.sync_to_hardware(mock_ha, effective_period=0)

        seg = mock_ha.calls["tou_segments"][-1]
        assert seg["enabled"] is False

    def test_seeds_mode_tracker(self, controller, mock_ha):
        intents = hourly_to_quarterly({5: "BATTERY_EXPORT"})
        schedule = make_schedule(intents)
        controller.apply_intents(schedule, current_period=0)

        controller.sync_to_hardware(mock_ha, effective_period=20)

        assert controller._last_written_tou_mode == "grid_first"


class TestReadAndInitialize:
    """Test read_and_initialize_from_hardware with migration cleanup."""

    def test_seeds_mode_from_segment_1(self, controller, mock_ha):
        """Should read segment 1 and seed _last_written_tou_mode."""
        mock_ha.read_tou_segments_from_entities = lambda: [
            {
                "segment_id": 1,
                "batt_mode": "battery_first",
                "start_time": "00:00",
                "end_time": "23:59",
                "enabled": True,
            }
        ]

        controller.read_and_initialize_from_hardware(mock_ha, current_hour=10)

        assert controller._last_written_tou_mode == "battery_first"

    def test_defaults_to_load_first_when_disabled(self, controller, mock_ha):
        mock_ha.read_tou_segments_from_entities = lambda: [
            {
                "segment_id": 1,
                "batt_mode": "load_first",
                "start_time": "00:00",
                "end_time": "00:00",
                "enabled": False,
            }
        ]

        controller.read_and_initialize_from_hardware(mock_ha, current_hour=10)

        assert controller._last_written_tou_mode == "load_first"

    def test_disables_legacy_segments_2_through_9(self, controller, mock_ha):
        """Legacy segments from 9-segment setup should be disabled on startup."""
        mock_ha.read_tou_segments_from_entities = lambda: [
            {
                "segment_id": 1,
                "batt_mode": "battery_first",
                "start_time": "02:00",
                "end_time": "05:59",
                "enabled": True,
            },
            {
                "segment_id": 2,
                "batt_mode": "grid_first",
                "start_time": "18:00",
                "end_time": "20:59",
                "enabled": True,
            },
            {
                "segment_id": 3,
                "batt_mode": "battery_first",
                "start_time": "22:00",
                "end_time": "23:59",
                "enabled": True,
            },
        ]

        controller.initialize_hardware(mock_ha)

        # Segments 2 and 3 should have been disabled
        disable_calls = [
            c
            for c in mock_ha.calls["tou_segments"]
            if c["segment_id"] >= 2 and c["enabled"] is False
        ]
        assert len(disable_calls) == 2
        disabled_ids = {c["segment_id"] for c in disable_calls}
        assert disabled_ids == {2, 3}

    def test_skips_already_disabled_legacy_segments(self, controller, mock_ha):
        """Already-disabled segments should not be written to."""
        mock_ha.read_tou_segments_from_entities = lambda: [
            {
                "segment_id": 1,
                "batt_mode": "load_first",
                "start_time": "00:00",
                "end_time": "00:00",
                "enabled": False,
            },
            {
                "segment_id": 2,
                "batt_mode": "load_first",
                "start_time": "00:00",
                "end_time": "00:00",
                "enabled": False,
            },
        ]

        controller.initialize_hardware(mock_ha)

        # No disable writes should have been made (both already disabled)
        assert len(mock_ha.calls["tou_segments"]) == 0

    def test_handles_no_segments_found(self, controller, mock_ha):
        """Gracefully handles case where no entities are configured."""
        mock_ha.read_tou_segments_from_entities = lambda: []

        controller.read_and_initialize_from_hardware(mock_ha, current_hour=10)

        assert controller._last_written_tou_mode == "load_first"


class TestEvaluateIntents:
    """Test apply_intents/evaluate_intents (schedule-based comparison)."""

    def test_no_change_when_intents_identical(self, controller, battery_settings):
        intents = hourly_to_quarterly({2: "GRID_CHARGING"})
        controller.apply_intents(make_schedule(intents), current_period=0)

        differs, _reason = controller.evaluate_intents(make_schedule(intents))

        assert differs is False

    def test_detects_change_when_intents_differ(self, controller, battery_settings):
        controller.apply_intents(
            make_schedule(hourly_to_quarterly({2: "GRID_CHARGING"})), current_period=0
        )

        differs, _reason = controller.evaluate_intents(
            make_schedule(hourly_to_quarterly({10: "BATTERY_EXPORT"}))
        )

        assert differs is True

    def test_respects_from_period(self, controller, battery_settings):
        controller.apply_intents(
            make_schedule(hourly_to_quarterly({0: "GRID_CHARGING"})), current_period=0
        )

        differs, _ = controller.evaluate_intents(
            make_schedule(hourly_to_quarterly({})), current_period=8
        )

        assert differs is False


class TestDisplayMethods:
    """Test TOU display/API methods."""

    def test_get_daily_tou_settings_with_active_mode(self, controller):
        controller._last_written_tou_mode = "battery_first"
        controller._update_tou_display_state()

        settings = controller.get_daily_TOU_settings()
        assert len(settings) == 1
        assert settings[0]["batt_mode"] == "battery_first"
        assert settings[0]["segment_id"] == 1

    def test_get_daily_tou_settings_load_first(self, controller):
        controller._last_written_tou_mode = "load_first"
        controller._update_tou_display_state()

        settings = controller.get_daily_TOU_settings()
        assert len(settings) == 0

    def test_get_all_tou_segments_no_schedule(self, controller):
        segments = controller.get_all_tou_segments()
        assert len(segments) == 1
        assert segments[0]["is_default"] is True
        assert segments[0]["batt_mode"] == "load_first"

    def test_get_all_tou_segments_with_schedule(self, controller):
        intents = hourly_to_quarterly(
            {2: "GRID_CHARGING", 6: "IDLE", 18: "LOAD_SUPPORT"}
        )
        schedule = make_schedule(intents)
        controller.apply_intents(schedule, current_period=0)

        segments = controller.get_all_tou_segments()
        # Should have groups for each intent run
        assert len(segments) > 0
        # Verify battery_first group exists for hour 2
        battery_first_segs = [s for s in segments if s["batt_mode"] == "battery_first"]
        assert len(battery_first_segs) > 0


class TestNoGrowattCloudReadOnThisPlatform:
    """This controller subclasses GrowattMinController but talks modbus.

    It overrides every method that would otherwise reach the growatt_server
    cloud services, so anything added to the parent that reads the inverter
    that way is inherited straight into a SystemConfigurationError here —
    there is no Growatt device_id on a solax_modbus install. That killed the
    whole schedule update, not just the read (issue #554).
    """

    class _ExplodingReader(MockHomeAssistantController):
        def read_inverter_time_segments(self):
            raise AssertionError(
                "growatt_server read attempted on a solax_modbus platform"
            )

    @pytest.mark.parametrize("control_mode", ["tou", "vpp"])
    def test_reconciliation_does_not_read_the_growatt_cloud(
        self, battery_settings, control_mode
    ):
        controller = SolaxModbusGrowattController(
            battery_settings, control_mode=control_mode
        )

        writes, disables = controller.reconcile_hardware(
            self._ExplodingReader(), effective_period=34
        )

        assert (writes, disables) == (0, 0), "Wrote through a path it cannot use"
