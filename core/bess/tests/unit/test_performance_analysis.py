"""BSM serves performance analyses from one cache keyed by what they read."""

import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import core.bess.battery_system_manager as bsm_module
from core.bess import time_utils
from core.bess.battery_system_manager import BatterySystemManager
from core.bess.daily_view_builder import DailyView
from core.bess.daily_view_store import DailyViewStore
from core.bess.models import EnergyData, PeriodData
from core.bess.performance_hindsight import PerformanceAnalysis
from core.bess.price_manager import MockSource
from core.bess.tests.helpers import pinned_datetime_class
from core.bess.tests.unit.test_performance_hindsight import WEEK, synthetic_week


def _manager(mock_controller: Any, path: Path) -> BatterySystemManager:
    manager = BatterySystemManager(
        controller=mock_controller,
        price_source=MockSource([1.0] * 96),
        addon_options={"inverter": {"platform": "growatt_server_min"}},
    )
    manager.daily_view_store = DailyViewStore(path)
    return manager


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> list[date]:
    calls: list[date] = []
    real = bsm_module.analyze_period

    def counting(
        store: DailyViewStore, anchor: date, *args: Any, **kwargs: Any
    ) -> PerformanceAnalysis:
        calls.append(anchor)
        return real(store, anchor, *args, **kwargs)

    monkeypatch.setattr(bsm_module, "analyze_period", counting)
    return calls


def test_an_analysis_is_reused_until_its_history_or_settings_change(
    tmp_path: Path, mock_controller: Any, counted: list[date]
) -> None:
    manager = _manager(mock_controller, tmp_path)
    manager.battery_settings = synthetic_week(manager.daily_view_store).battery
    manager.analyze_performance(WEEK, "week")
    manager.analyze_performance(WEEK, "week")
    assert len(counted) == 1
    view = manager.daily_view_store.load_day(date(2026, 9, 8))
    assert view is not None
    view.periods[0].energy.home_consumption += 0.1
    manager.daily_view_store.save_day(view)
    manager.analyze_performance(WEEK, "week")
    assert len(counted) == 2
    manager.battery_settings.cycle_cost_per_kwh += 0.01
    manager.analyze_performance(WEEK, "week")
    assert len(counted) == 3


def test_concurrent_requests_compute_an_analysis_once(
    tmp_path: Path, mock_controller: Any, counted: list[date]
) -> None:
    manager = _manager(mock_controller, tmp_path)
    manager.battery_settings = synthetic_week(manager.daily_view_store).battery
    threads = [
        threading.Thread(target=manager.analyze_performance, args=(WEEK, "week"))
        for _ in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert counted == [WEEK]


def test_without_a_date_the_newest_comparable_period_is_returned(
    tmp_path: Path,
    mock_controller: Any,
    counted: list[date],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        time_utils,
        "datetime",
        pinned_datetime_class(datetime(2026, 9, 23, 12, tzinfo=time_utils.TIMEZONE)),
    )
    manager = _manager(mock_controller, tmp_path)
    manager.battery_settings = synthetic_week(manager.daily_view_store).battery
    # A newer week whose only stored day has no usable observations.
    newer = date(2026, 9, 14)
    manager.daily_view_store.save_day(DailyView(newer, [], 0, 0, 0))
    result = manager.analyze_performance(None, "week")
    assert counted[:2] == [newer, WEEK]
    assert result.start_date == WEEK.isoformat()
    assert result.comparison is not None


def _pin(monkeypatch: pytest.MonkeyPatch, day: date) -> None:
    monkeypatch.setattr(
        time_utils,
        "datetime",
        pinned_datetime_class(
            datetime(day.year, day.month, day.day, 12, tzinfo=time_utils.TIMEZONE)
        ),
    )


def test_a_reused_analysis_lists_periods_saved_after_it(
    tmp_path: Path,
    mock_controller: Any,
    counted: list[date],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pin(monkeypatch, date(2026, 9, 23))
    manager = _manager(mock_controller, tmp_path)
    manager.battery_settings = synthetic_week(manager.daily_view_store).battery
    manager.analyze_performance(WEEK, "week")
    manager.daily_view_store.save_day(DailyView(date(2026, 9, 21), [], 0, 0, 0))
    result = manager.analyze_performance(WEEK, "week")
    assert counted == [WEEK]
    assert "2026-09-21" in result.available_periods


def test_the_analysis_evicted_first_is_the_least_recently_used(
    tmp_path: Path,
    mock_controller: Any,
    counted: list[date],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = _manager(mock_controller, tmp_path)
    monkeypatch.setattr(manager, "PERFORMANCE_CACHE_SIZE", 2)
    older, oldest = date(2026, 8, 31), date(2026, 8, 24)
    for anchor in (WEEK, older, WEEK, oldest, WEEK):
        manager.analyze_performance(anchor, "week")
    assert counted == [WEEK, older, oldest]


def test_without_a_saved_month_the_previous_month_is_reported(
    tmp_path: Path,
    mock_controller: Any,
    counted: list[date],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pin(monkeypatch, date(2026, 9, 23))
    manager = _manager(mock_controller, tmp_path)
    result = manager.analyze_performance(None, "month")
    assert result.start_date == "2026-08-01"


def test_without_a_date_at_most_the_newest_four_periods_are_tried(
    tmp_path: Path,
    mock_controller: Any,
    counted: list[date],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pin(monkeypatch, date(2026, 9, 23))
    manager = _manager(mock_controller, tmp_path)
    # Six completed weeks, none with a usable observation.
    weeks = [date(2026, 9, 14) - timedelta(weeks=n) for n in range(6)]
    for monday in weeks:
        manager.daily_view_store.save_day(DailyView(monday, [], 0, 0, 0))
    result = manager.analyze_performance(None, "week")
    assert counted == weeks[:4]
    assert result.start_date == weeks[0].isoformat()
    assert result.comparison is None
    # A chosen date is not limited to the newest periods.
    manager.analyze_performance(weeks[5], "week")
    assert counted[-1] == weeks[5]


def test_an_analysis_runs_outside_the_cache_lock_and_once_per_key(
    tmp_path: Path, mock_controller: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(mock_controller, tmp_path)
    manager.battery_settings = synthetic_week(manager.daily_view_store).battery
    real = bsm_module.analyze_period
    started, release = threading.Event(), threading.Event()
    calls: list[date] = []

    def slow(
        store: DailyViewStore, anchor: date, *args: Any, **kwargs: Any
    ) -> PerformanceAnalysis:
        calls.append(anchor)
        if anchor == WEEK:
            started.set()
            assert release.wait(10)
        return real(store, anchor, *args, **kwargs)

    monkeypatch.setattr(bsm_module, "analyze_period", slow)
    results: list[PerformanceAnalysis] = []

    def request(anchor: date) -> None:
        results.append(manager.analyze_performance(anchor, "week"))

    first = threading.Thread(target=request, args=(WEEK,))
    first.start()
    assert started.wait(10)
    # The same key waits for the running analysis instead of repeating it.
    same = threading.Thread(target=request, args=(WEEK,))
    same.start()
    # Another period is served while the first is still being computed.
    other = threading.Thread(target=request, args=(date(2026, 8, 31),))
    other.start()
    other.join(10)
    assert not other.is_alive()
    assert first.is_alive() and same.is_alive()
    release.set()
    first.join(10)
    same.join(10)
    assert calls == [WEEK, date(2026, 8, 31)]
    assert len(results) == 3
    assert results[1] == results[2]
    # And the finished analysis is cached for later requests.
    manager.analyze_performance(WEEK, "week")
    assert calls == [WEEK, date(2026, 8, 31)]


def test_a_failed_analysis_is_not_cached(
    tmp_path: Path, mock_controller: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(mock_controller, tmp_path)
    calls: list[date] = []

    def failing(store: DailyViewStore, anchor: date, *_: Any, **__: Any) -> Any:
        calls.append(anchor)
        raise RuntimeError("unreadable history")

    monkeypatch.setattr(bsm_module, "analyze_period", failing)
    for _ in range(2):
        with pytest.raises(RuntimeError):
            manager.analyze_performance(WEEK, "week")
    assert calls == [WEEK, WEEK]
    assert not manager._performance_pending


def test_only_the_next_days_opening_row_invalidates_a_completed_period(
    tmp_path: Path,
    mock_controller: Any,
    counted: list[date],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pin(monkeypatch, date(2026, 9, 14))
    manager = _manager(mock_controller, tmp_path)
    manager.battery_settings = synthetic_week(
        manager.daily_view_store, start=WEEK
    ).battery
    store = manager.daily_view_store
    following = WEEK + timedelta(days=7)
    rows = [
        PeriodData(
            index,
            EnergyData(0, 0.2, 0, 0, 0.2, 0, 0, 0),
            time_utils.period_start(following, index),
            "actual",
        )
        for index in range(3)
    ]
    store.save_day(DailyView(following, rows, 0, 3, 0))
    manager.analyze_performance(WEEK, "week")
    # Today's later quarters are recorded: the completed week is unchanged.
    view = store.load_day(following)
    assert view is not None
    view.periods[2].energy.home_consumption += 0.3
    view.periods.append(
        PeriodData(
            3,
            EnergyData(0, 0.2, 0, 0, 0.2, 0, 0, 0),
            time_utils.period_start(following, 3),
            "actual",
        )
    )
    store.save_day(view)
    manager.analyze_performance(WEEK, "week")
    assert counted == [WEEK]
    # The opening row can set the week's closing level, so it does count.
    view.periods[0].energy.battery_soe_start = 0.5
    store.save_day(view)
    manager.analyze_performance(WEEK, "week")
    assert counted == [WEEK, WEEK]


def test_settings_saved_during_an_analysis_change_neither_it_nor_its_key(
    tmp_path: Path, mock_controller: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(mock_controller, tmp_path)
    manager.battery_settings = synthetic_week(manager.daily_view_store).battery
    configured = manager.battery_settings.total_capacity
    real = bsm_module.analyze_period
    models: list[Any] = []

    def saved_meanwhile(
        store: DailyViewStore, anchor: date, model: Any, **kwargs: Any
    ) -> PerformanceAnalysis:
        models.append(model)
        before = repr(model)
        # A settings save lands while the analysis runs.
        if len(models) == 1:
            manager.battery_settings.update(total_capacity=configured * 2)
            manager.home_settings.update(currency="NOK")
        assert repr(model) == before
        return real(store, anchor, model, **kwargs)

    monkeypatch.setattr(bsm_module, "analyze_period", saved_meanwhile)
    first = manager.analyze_performance(WEEK, "week")
    assert first.battery_model is not None
    assert first.battery_model.capacity_kwh == configured
    assert first.currency != "NOK"
    # The new settings are a new key; the old result is not served for them.
    second = manager.analyze_performance(WEEK, "week")
    assert len(models) == 2
    assert second.battery_model is not None
    assert second.battery_model.capacity_kwh == configured * 2
    assert second.currency == "NOK"


def test_the_current_period_key_reads_the_clock_once_around_midnight(
    tmp_path: Path,
    mock_controller: Any,
    counted: list[date],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`now` is read just before midnight; any later clock read is after it."""
    manager = _manager(mock_controller, tmp_path)
    manager.battery_settings = synthetic_week(manager.daily_view_store).battery
    before = datetime(2026, 9, 9, 23, 59, 59, 999000, tzinfo=time_utils.TIMEZONE)
    monkeypatch.setattr(
        time_utils,
        "datetime",
        pinned_datetime_class(before + timedelta(milliseconds=2)),
    )
    monkeypatch.setattr(time_utils, "now", lambda: before)
    result = manager.analyze_performance(WEEK, "week")
    assert counted == [WEEK]
    assert result.in_progress is True


def test_the_period_in_progress_is_listed_on_its_first_day(
    tmp_path: Path, mock_controller: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pin(monkeypatch, date(2026, 9, 14))
    manager = _manager(mock_controller, tmp_path)
    manager.battery_settings = synthetic_week(manager.daily_view_store).battery
    # Today's live file is not history, so no saved day is in this week.
    manager.daily_view_store.save_day(DailyView(date(2026, 9, 14), [], 0, 0, 0))
    result = manager.analyze_performance(WEEK, "week")
    assert result.available_periods == ["2026-09-14", WEEK.isoformat()]


def test_a_settings_snapshot_taken_mid_save_derives_its_own_limits(
    tmp_path: Path,
    mock_controller: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = _manager(mock_controller, tmp_path)
    manager.battery_settings = synthetic_week(manager.daily_view_store).battery
    models: list[Any] = []

    def capture(store: DailyViewStore, anchor: date, model: Any, **_: Any) -> Any:
        models.append(model)
        raise RuntimeError("stop after the snapshot")

    monkeypatch.setattr(bsm_module, "analyze_period", capture)
    live = manager.battery_settings
    live.min_soc = 10
    # update() has set the new capacity but not yet re-derived the limits.
    live.total_capacity = live.total_capacity * 2
    with pytest.raises(RuntimeError):
        manager.analyze_performance(WEEK, "week")
    snapshot = models[0].battery
    assert snapshot is not live
    assert snapshot.min_soe_kwh == pytest.approx(snapshot.total_capacity * 0.10)
    assert snapshot.max_soe_kwh == pytest.approx(
        snapshot.total_capacity * snapshot.max_soc / 100
    )
