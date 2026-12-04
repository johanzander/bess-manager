"""A completed day must not remain 95 actual quarters plus one prediction."""

import os
import threading
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from core.bess import time_utils
from core.bess.battery_system_manager import BatterySystemManager
from core.bess.daily_view_builder import DailyView
from core.bess.daily_view_store import DailyViewStore
from core.bess.exceptions import HistoricalDataUnavailableError
from core.bess.ha_recorder_helper import get_sensor_data_batch
from core.bess.models import DecisionData, EconomicData, EnergyData, PeriodData
from core.bess.price_manager import MockSource
from core.bess.sensor_collector import SensorCollector
from core.bess.settings import BatterySettings
from core.bess.tests.helpers import pinned_datetime_class
from core.bess.tests.unit.test_sensor_collector_gapfill import (
    _entity_map,
    _make_ha_controller,
)


def _pin(monkeypatch: pytest.MonkeyPatch, day: date, minute: int = 0) -> None:
    tz = ZoneInfo("Europe/Helsinki")
    monkeypatch.setattr(time_utils, "TIMEZONE", tz)
    monkeypatch.setattr(
        time_utils,
        "datetime",
        pinned_datetime_class(
            datetime.combine(day, datetime.min.time(), tzinfo=tz)
            + timedelta(minutes=minute)
        ),
    )


def _manager(mock_controller: Any, path: Path) -> BatterySystemManager:
    manager = BatterySystemManager(
        controller=mock_controller,
        price_source=MockSource([1.0] * 96),
        addon_options={"inverter": {"platform": "growatt_server_min"}},
    )
    manager.daily_view_store = DailyViewStore(path)
    return manager


def _unfinished(
    manager: BatterySystemManager, day: date, closing_intent: str = "IDLE"
) -> None:
    count = time_utils.get_period_count(day)
    rows = []
    for index in range(count):
        energy = EnergyData(
            0,
            0.25,
            0,
            0,
            0.25,
            0,
            manager.battery_settings.min_soe_kwh,
            manager.battery_settings.min_soe_kwh,
        )
        rows.append(
            PeriodData(
                index,
                energy,
                time_utils.period_start(day, index),
                "predicted" if index == count - 1 else "actual",
                EconomicData.from_energy_data(energy, 0.173, -0.01),
                DecisionData(
                    strategic_intent=closing_intent if index == count - 1 else "IDLE"
                ),
            )
        )
    manager.daily_view_store.save_day(
        DailyView(day, rows, 0, count - 1, 1, finalization_pending=True)
    )


@pytest.mark.parametrize(
    "day,count",
    [(date(2026, 11, 9), 96), (date(2026, 3, 29), 92), (date(2026, 10, 25), 100)],
)
def test_midnight_finalizes_previous_day_using_its_original_price(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mock_controller: Any,
    day: date,
    count: int,
) -> None:
    _pin(monkeypatch, day + timedelta(days=1))
    manager = _manager(mock_controller, tmp_path)
    _unfinished(manager, day)
    monkeypatch.setattr(
        manager.sensor_collector,
        "collect_energy_data",
        MagicMock(
            return_value=EnergyData(
                0,
                0.31,
                0,
                0,
                0.31,
                0,
                manager.battery_settings.min_soe_kwh,
                manager.battery_settings.min_soe_kwh,
            )
        ),
    )
    manager.finalize_previous_days()
    view = manager.daily_view_store.load_day(day)
    assert view is not None
    assert view.actual_count == count
    assert view.predicted_count == 0
    assert not view.finalization_pending
    assert view.periods[-1].energy.home_consumption == pytest.approx(0.31)
    assert view.periods[-1].economic.grid_cost == pytest.approx(0.31 * 0.173)
    assert view.periods[-1].timestamp == time_utils.period_start(day, count - 1)


def test_delayed_recorder_retries_after_restart_without_relabelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mock_controller: Any
) -> None:
    day = date(2026, 11, 9)
    _pin(monkeypatch, day + timedelta(days=1))
    manager = _manager(mock_controller, tmp_path)
    _unfinished(manager, day)
    path = tmp_path / f"{day}.json"
    original = path.read_bytes()
    monkeypatch.setattr(
        manager.sensor_collector,
        "collect_energy_data",
        MagicMock(side_effect=HistoricalDataUnavailableError("recorder not ready")),
    )
    manager.finalize_previous_days()
    assert path.read_bytes() == original
    _pin(monkeypatch, day + timedelta(days=2), 15)
    restarted = _manager(mock_controller, tmp_path)
    monkeypatch.setattr(
        restarted.sensor_collector,
        "collect_energy_data",
        MagicMock(
            return_value=EnergyData(
                0,
                0.4,
                0,
                0,
                0.4,
                0,
                restarted.battery_settings.min_soe_kwh,
                restarted.battery_settings.min_soe_kwh,
            )
        ),
    )
    restarted.finalize_previous_days()
    view = restarted.daily_view_store.load_day(day)
    assert view is not None and view.actual_count == 96
    assert view.periods[-1].energy.grid_imported == pytest.approx(0.4)


def test_past_collection_does_not_corrupt_today_cache_or_use_live_soc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    day = date(2026, 11, 9)
    _pin(monkeypatch, day + timedelta(days=1), 30)
    ha = _make_ha_controller()
    manager_settings = BatterySettings(total_capacity=21)
    collector = SensorCollector(ha, manager_settings)
    readings = {
        value: 100.0
        for key, value in _entity_map().items()
        if key.startswith("lifetime_")
    }
    readings["soc_entity"] = 50
    end = {**readings, "import_entity": 100.3}
    live_now = {**readings, "import_entity": 200.0}
    live_later = {**readings, "import_entity": 200.4}
    monkeypatch.setattr(
        collector,
        "_get_period_readings_from_live_sensors",
        MagicMock(side_effect=[live_now, live_later]),
    )
    collector.warm_readings_cache()
    monkeypatch.setattr(
        collector, "_get_period_readings", MagicMock(side_effect=[end, readings])
    )
    ha.get_battery_soc.side_effect = AssertionError(
        "No live SOC substitution for historical periods"
    )
    energy = collector.collect_energy_data(95, target_date=day)
    assert energy.grid_imported == pytest.approx(0.3)
    # Today's next quarter still measures from today's live baseline.
    today_energy = collector.collect_energy_data(1)
    assert today_energy.grid_imported == pytest.approx(0.4)
    del end["soc_entity"]
    monkeypatch.setattr(
        collector, "_get_period_readings", MagicMock(side_effect=[end, readings])
    )
    with pytest.raises(HistoricalDataUnavailableError):
        collector.collect_energy_data(95, target_date=day)


@pytest.mark.parametrize(
    "day,count", [(date(2026, 3, 29), 92), (date(2026, 10, 25), 100)]
)
def test_recorder_uses_elapsed_quarters_and_includes_the_midnight_boundary(
    monkeypatch: pytest.MonkeyPatch, day: date, count: int
) -> None:
    _pin(monkeypatch, day + timedelta(days=1))
    controller = MagicMock()
    history = [
        [
            {
                "entity_id": "sensor.counter",
                "state": "100",
                "last_changed": time_utils.period_start(day, 0).isoformat(),
            },
            {
                "state": "101",
                "last_changed": time_utils.period_start(day, count).isoformat(),
            },
        ]
    ]
    # Exercise a recorder that excludes end_time, as range queries can do.
    controller.get_history_period.side_effect = lambda ids, start, end: [
        [
            entry
            for entry in history[0]
            if datetime.fromisoformat(entry["last_changed"]).timestamp()
            < datetime.fromisoformat(end).timestamp()
        ]
    ]
    result = get_sensor_data_batch(controller, ["counter"], day)
    assert len(result["data"]) == count
    assert result["data"][count - 1]["sensor.counter"] == 101


def test_a_day_whose_retries_passed_while_stopped_is_reported_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mock_controller: Any
) -> None:
    day = date(2026, 11, 9)
    _pin(monkeypatch, day + timedelta(days=1))
    manager = _manager(mock_controller, tmp_path)
    _unfinished(manager, day)
    # The add-on was stopped for a month; the recorder (10 days' retention by
    # default) no longer has the day.
    _pin(monkeypatch, day + timedelta(days=30))
    restarted = _manager(mock_controller, tmp_path)
    collect = MagicMock()
    monkeypatch.setattr(restarted.sensor_collector, "collect_energy_data", collect)
    restarted.finalize_previous_days()
    collect.assert_not_called()
    assert not restarted.daily_view_store.load_day(day).finalization_pending  # type: ignore[union-attr]
    assert len(_closing_failures(restarted)) == 1


def test_the_schedule_update_never_reads_past_days_from_the_recorder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mock_controller: Any
) -> None:
    """A recorder problem with a past day must not be able to cost battery control."""
    day = date(2026, 11, 9)
    _pin(monkeypatch, day + timedelta(days=1))
    manager = _manager(mock_controller, tmp_path)
    _unfinished(manager, day)
    real_collect = manager.sensor_collector.collect_energy_data
    past_day_requests: list[date] = []

    def collect(period: int, target_date: date | None = None) -> EnergyData:
        if target_date is not None and target_date < time_utils.today():
            past_day_requests.append(target_date)
            raise RuntimeError("recorder exploded")
        return real_collect(period, target_date)

    monkeypatch.setattr(manager.sensor_collector, "collect_energy_data", collect)
    manager.update_battery_schedule(0)
    assert past_day_requests == []
    view = manager.daily_view_store.load_day(day)
    assert view is not None and view.finalization_pending


def test_a_failed_save_keeps_the_previous_day_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mock_controller: Any
) -> None:
    day = date(2026, 11, 9)
    _pin(monkeypatch, day + timedelta(days=1))
    manager = _manager(mock_controller, tmp_path)
    _unfinished(manager, day)
    path = tmp_path / f"{day}.json"
    original = path.read_bytes()
    view = manager.daily_view_store.load_day(day)
    assert view is not None

    def fail_midway(obj: Any, f: Any, **kwargs: Any) -> None:
        f.write('{"date": ')
        raise OSError("disk full")

    monkeypatch.setattr("core.bess.daily_view_store.json.dump", fail_midway)
    assert manager.daily_view_store.save_day(view) is False
    assert path.read_bytes() == original
    assert list(tmp_path.glob("*.tmp")) == []


def _energy(manager: BatterySystemManager, imported: float) -> EnergyData:
    soe = manager.battery_settings.min_soe_kwh
    return EnergyData(0, imported, 0, 0, imported, 0, soe, soe)


@pytest.mark.parametrize("closing_source", ["predicted", "missing"])
def test_only_a_priced_closing_quarter_is_finalized(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mock_controller: Any,
    closing_source: str,
) -> None:
    """A placeholder row has no price, so recorder energy would be costed at zero."""
    day = date(2026, 11, 9)
    _pin(monkeypatch, day, 23 * 60 + 50)
    manager = _manager(mock_controller, tmp_path)
    _unfinished(manager, day)
    stored = manager.daily_view_store.load_day(day)
    assert stored is not None
    if closing_source == "missing":
        placeholder = replace(
            stored.periods[-1], data_source="missing", economic=EconomicData()
        )
        stored = replace(stored, periods=[*stored.periods[:-1], placeholder])
    with (
        patch.object(
            manager.schedule_store, "get_latest_schedule", return_value=MagicMock()
        ),
        patch.object(manager, "get_current_daily_view", return_value=stored),
    ):
        manager._persist_today_view()

    _pin(monkeypatch, day + timedelta(days=1), 22)
    monkeypatch.setattr(
        manager.sensor_collector,
        "collect_energy_data",
        MagicMock(return_value=_energy(manager, 0.31)),
    )
    manager.finalize_previous_days()
    closing = manager.daily_view_store.load_day(day).periods[-1]  # type: ignore[union-attr]
    if closing_source == "predicted":
        assert closing.data_source == "actual"
        assert closing.economic.grid_cost == pytest.approx(0.31 * 0.173)
    else:
        assert closing.data_source == "missing"
        assert closing.economic.grid_cost == 0


def test_finalized_closing_quarter_keeps_its_planned_intent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mock_controller: Any
) -> None:
    day = date(2026, 11, 9)
    _pin(monkeypatch, day + timedelta(days=1))
    manager = _manager(mock_controller, tmp_path)
    _unfinished(manager, day, closing_intent="GRID_CHARGING")
    monkeypatch.setattr(
        manager.sensor_collector,
        "collect_energy_data",
        MagicMock(return_value=_energy(manager, 0.31)),
    )
    manager.finalize_previous_days()
    closing = manager.daily_view_store.load_day(day).periods[-1]  # type: ignore[union-attr]
    assert closing.data_source == "actual"
    assert closing.decision.strategic_intent == "GRID_CHARGING"
    assert closing.decision.observed_intent is not None


def test_finalization_rereads_a_batch_loaded_before_the_recorder_caught_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mock_controller: Any
) -> None:
    day = date(2026, 11, 9)
    _pin(monkeypatch, day + timedelta(days=1))
    manager = _manager(mock_controller, tmp_path)
    _unfinished(manager, day)
    collector = SensorCollector(_make_ha_controller(), manager.battery_settings)
    manager.sensor_collector = collector
    closing = time_utils.get_period_count(day) - 1

    def batch(closing_import: float) -> dict:
        base = {
            f"sensor.{value}": 100.0
            for key, value in _entity_map().items()
            if key.startswith("lifetime_")
        }
        base["sensor.soc_entity"] = 50
        return {
            "status": "success",
            "data": {
                closing - 1: base,
                closing: {**base, "sensor.import_entity": closing_import},
            },
        }

    with patch(
        "core.bess.sensor_collector.get_sensor_data_batch",
        return_value=batch(100.1),
    ):
        # Loaded just after midnight, before the last readings were committed.
        assert collector._get_period_readings(closing, day) is not None
    _pin(monkeypatch, day + timedelta(days=1), 7)
    with patch(
        "core.bess.sensor_collector.get_sensor_data_batch",
        return_value=batch(100.3),
    ):
        manager.finalize_previous_days()
    finalized = manager.daily_view_store.load_day(day).periods[-1]  # type: ignore[union-attr]
    assert finalized.data_source == "actual"
    assert finalized.energy.grid_imported == pytest.approx(0.3)


def test_a_day_that_fails_unexpectedly_does_not_block_newer_days(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mock_controller: Any
) -> None:
    older, newer = date(2026, 11, 8), date(2026, 11, 9)
    _pin(monkeypatch, newer + timedelta(days=1))
    manager = _manager(mock_controller, tmp_path)
    _unfinished(manager, older)
    _unfinished(manager, newer)

    def collect(period: int, target_date: date | None = None) -> EnergyData:
        if target_date == older:
            raise RuntimeError("unexpected recorder payload")
        return _energy(manager, 0.31)

    monkeypatch.setattr(manager.sensor_collector, "collect_energy_data", collect)
    manager.finalize_previous_days()
    assert manager.daily_view_store.load_day(older).finalization_pending  # type: ignore[union-attr]
    assert not manager.daily_view_store.load_day(newer).finalization_pending  # type: ignore[union-attr]


def _closing_failures(manager: BatterySystemManager) -> list[Any]:
    return [
        f
        for f in manager._runtime_failure_tracker.get_active_failures()
        if f.category == "CLOSING_QUARTER_FINALIZATION"
    ]


def test_a_failed_save_leaves_the_day_pending_for_the_next_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mock_controller: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    day = date(2026, 11, 9)
    _pin(monkeypatch, day + timedelta(days=1))
    manager = _manager(mock_controller, tmp_path)
    _unfinished(manager, day)
    monkeypatch.setattr(
        manager.sensor_collector,
        "collect_energy_data",
        MagicMock(return_value=_energy(manager, 0.31)),
    )

    def disk_full(obj: Any, f: Any, **kwargs: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("core.bess.daily_view_store.json.dump", disk_full)
    with caplog.at_level("INFO"):
        manager.finalize_previous_days()
    assert "finalized from the recorder" not in caplog.text
    monkeypatch.undo()
    view = DailyViewStore(tmp_path).load_day(day)
    assert view is not None and view.finalization_pending


def _run_every_quarter(
    manager: BatterySystemManager, monkeypatch: pytest.MonkeyPatch, day: date
) -> None:
    for minute in range(7, 24 * 60, 60):
        _pin(monkeypatch, day, minute)
        manager.finalize_previous_days()


@pytest.mark.parametrize(
    "failure",
    [HistoricalDataUnavailableError("recorder not ready"), ValueError("bad row")],
)
def test_a_day_that_never_finalizes_is_reported_once_when_its_retries_run_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mock_controller: Any,
    failure: Exception,
) -> None:
    day = date(2026, 11, 9)
    _pin(monkeypatch, day + timedelta(days=1))
    manager = _manager(mock_controller, tmp_path)
    _unfinished(manager, day)
    monkeypatch.setattr(
        manager.sensor_collector,
        "collect_energy_data",
        MagicMock(side_effect=failure),
    )
    retry_days = BatterySystemManager.CLOSING_QUARTER_RETRY_DAYS
    for days_later in range(1, retry_days + 1):
        _run_every_quarter(manager, monkeypatch, day + timedelta(days=days_later))
        assert _closing_failures(manager) == []

    _pin(monkeypatch, day + timedelta(days=retry_days + 1), 7)
    manager.finalize_previous_days()
    reported = _closing_failures(manager)
    assert len(reported) == 1 and reported[0].occurrence_count == 1
    manager._runtime_failure_tracker.dismiss_failure(reported[0].id)
    _run_every_quarter(manager, monkeypatch, day + timedelta(days=retry_days + 1))
    assert _closing_failures(manager) == []


def test_each_given_up_day_is_reported_under_its_own_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mock_controller: Any
) -> None:
    first, second = date(2026, 11, 8), date(2026, 11, 9)
    _pin(monkeypatch, second + timedelta(days=1))
    manager = _manager(mock_controller, tmp_path)
    _unfinished(manager, first)
    _unfinished(manager, second)
    monkeypatch.setattr(
        manager.sensor_collector,
        "collect_energy_data",
        MagicMock(side_effect=HistoricalDataUnavailableError("recorder purged")),
    )
    retry_days = BatterySystemManager.CLOSING_QUARTER_RETRY_DAYS
    for given_up in (first, second):
        _pin(monkeypatch, given_up + timedelta(days=retry_days + 1), 7)
        manager.finalize_previous_days()
    reported = _closing_failures(manager)
    assert len(reported) == 2
    for failed_day in (first, second):
        assert any(
            failed_day.isoformat() in f.operation
            and failed_day.isoformat() in f.error_message
            for f in reported
        )


def test_concurrent_updates_to_a_past_day_both_survive(tmp_path: Path) -> None:
    """The finalize job and the Octopoints backfill rewrite past days from different threads."""
    store = DailyViewStore(tmp_path)
    day = date(2026, 11, 9)
    store.save_day(DailyView(day, [], 0, 0, 0, finalization_pending=True))
    first_loaded = threading.Event()
    release_first = threading.Event()

    def slow_change(view: DailyView) -> DailyView:
        first_loaded.set()
        release_first.wait(timeout=5)
        return replace(view, total_savings=7.0)

    first = threading.Thread(target=store.update_day, args=(day, slow_change))
    first.start()
    assert first_loaded.wait(timeout=5)
    second = threading.Thread(
        target=store.update_day,
        args=(day, lambda view: replace(view, finalization_pending=False)),
    )
    second.start()
    second.join(timeout=0.2)
    release_first.set()
    first.join(timeout=5)
    second.join(timeout=5)
    view = store.load_day(day)
    assert view is not None
    assert view.total_savings == 7.0
    assert not view.finalization_pending


def _collector() -> SensorCollector:
    return SensorCollector(_make_ha_controller(), BatterySettings(total_capacity=21))


def test_a_past_day_read_just_after_midnight_is_reread_for_energy_and_power(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    day = date(2026, 11, 9)
    _pin(monkeypatch, day + timedelta(days=1), 1)
    collector = _collector()

    def power(kwh: float) -> dict:
        return {
            "status": "success",
            "data": {95: {"sensor.discharge_power_entity": kwh}},
        }

    def energy(soc: float) -> dict:
        return {"status": "success", "data": {95: {"sensor.soc_entity": soc}}}

    with (
        patch(
            "core.bess.sensor_collector.get_power_sensor_data_batch",
            return_value=power(0.1),
        ),
        patch(
            "core.bess.sensor_collector.get_sensor_data_batch",
            return_value=energy(40),
        ),
    ):
        collector._get_power_based_flows(95, day)
        collector._get_period_readings(95, day)
    _pin(monkeypatch, day + timedelta(days=1), 7)
    with (
        patch(
            "core.bess.sensor_collector.get_power_sensor_data_batch",
            return_value=power(0.4),
        ),
        patch(
            "core.bess.sensor_collector.get_sensor_data_batch",
            return_value=energy(55),
        ),
    ):
        flows = collector._get_power_based_flows(95, day)
        readings = collector._get_period_readings(95, day)
    assert flows == {"battery_discharged": pytest.approx(0.4)}
    assert readings is not None and readings["soc_entity"] == 55


def test_a_fetch_that_started_before_midnight_is_not_taken_as_the_whole_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    day = date(2026, 11, 9)
    _pin(monkeypatch, day, 24 * 60 - 1)
    collector = _collector()

    def slow_fetch(controller: Any, sensors: Any, target_date: date) -> dict:
        _pin(monkeypatch, day + timedelta(days=1), 10)  # returns after midnight
        return {"status": "success", "data": {94: {"sensor.soc_entity": 40}}}

    with patch("core.bess.sensor_collector.get_sensor_data_batch", slow_fetch):
        collector._get_period_readings(94, day)
    fetch = MagicMock(
        return_value={"status": "success", "data": {95: {"sensor.soc_entity": 55}}}
    )
    with patch("core.bess.sensor_collector.get_sensor_data_batch", fetch):
        readings = collector._get_period_readings(95, day)
    assert fetch.call_count == 1
    assert readings is not None and readings["soc_entity"] == 55


def test_a_read_that_runs_past_midnight_still_reads_the_requested_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    day = date(2026, 11, 9)
    _pin(monkeypatch, day + timedelta(days=1), 23 * 60 + 59)
    collector = _collector()
    requested: list[date] = []

    def fetch(controller: Any, sensors: Any, target_date: date) -> dict:
        requested.append(target_date)
        _pin(monkeypatch, day + timedelta(days=2), 1)  # the clock passes midnight
        return {"status": "success", "data": {95: {"sensor.soc_entity": 50}}}

    with (
        patch("core.bess.sensor_collector.get_sensor_data_batch", fetch),
        pytest.raises(HistoricalDataUnavailableError),
    ):
        collector.collect_energy_data(95, target_date=day)
    assert requested and set(requested) == {day}


def test_a_batch_discarded_by_another_thread_mid_read_is_still_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    day = date(2026, 11, 9)
    _pin(monkeypatch, day + timedelta(days=1))
    collector = _collector()
    real_load = collector._load_batch

    def load_then_discarded(target_date: date) -> dict | None:
        batch = real_load(target_date)
        collector._discard_batch(target_date)  # the other scheduler thread
        return batch

    monkeypatch.setattr(collector, "_load_batch", load_then_discarded)
    with patch(
        "core.bess.sensor_collector.get_sensor_data_batch",
        return_value={"status": "success", "data": {95: {"sensor.soc_entity": 50}}},
    ):
        readings = collector._get_period_readings(95, day)
    assert readings is not None and readings["soc_entity"] == 50


def test_a_failed_recorder_load_is_retried_on_the_next_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    day = date(2026, 11, 9)
    _pin(monkeypatch, day + timedelta(days=1))
    collector = _collector()
    fetch = MagicMock(
        side_effect=[
            {"status": "error", "message": "recorder busy"},
            {"status": "success", "data": {95: {"sensor.soc_entity": 50}}},
        ]
    )
    with patch("core.bess.sensor_collector.get_sensor_data_batch", fetch):
        assert collector._get_period_readings(95, day) is None
        assert collector._get_period_readings(95, day) is not None


def test_a_gap_in_todays_history_does_not_refetch_the_day_per_period(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    day = date(2026, 11, 9)
    _pin(monkeypatch, day, 12 * 60)
    collector = SensorCollector(
        _make_ha_controller(), BatterySettings(total_capacity=21)
    )
    fetch = MagicMock(
        return_value={"status": "success", "data": {0: {"sensor.soc_entity": 50}}}
    )
    with patch("core.bess.sensor_collector.get_sensor_data_batch", fetch):
        for period in range(1, 6):
            assert collector._get_period_readings(period, day) is None
    assert fetch.call_count == 1


def test_the_closing_quarter_is_not_also_counted_in_the_next_days_first_quarter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mock_controller: Any
) -> None:
    day = date(2026, 11, 9)
    _pin(monkeypatch, day, 23 * 60 + 45)
    manager = _manager(mock_controller, tmp_path)
    collector = _collector()
    manager.sensor_collector = collector
    counters = {
        value: 100.0
        for key, value in _entity_map().items()
        if key.startswith("lifetime_")
    }
    counters["soc_entity"] = 50

    def live(imported: float) -> dict[str, float]:
        return {**counters, "import_entity": imported}

    monkeypatch.setattr(
        collector,
        "_get_period_readings_from_live_sensors",
        MagicMock(side_effect=[live(200.0), live(201.0), live(201.3)]),
    )
    collector.warm_readings_cache()  # the 23:45 reading
    _pin(monkeypatch, day + timedelta(days=1))
    manager._handle_special_cases(0, prepare_next_day=False, is_first_run=False)
    _pin(monkeypatch, day + timedelta(days=1), 15)
    first_quarter = collector.collect_energy_data(0)
    # 23:45-00:00 (1.0 kWh) is the previous day's closing quarter.
    assert first_quarter.grid_imported == pytest.approx(0.3)


def test_saved_days_keep_the_usual_file_mode(tmp_path: Path) -> None:
    previous = os.umask(0o022)
    try:
        store = DailyViewStore(tmp_path)
        store.save_day(DailyView(date(2026, 11, 9), [], 0, 0, 0))
    finally:
        os.umask(previous)
    mode = (tmp_path / "2026-11-09.json").stat().st_mode & 0o777
    assert mode == 0o644
