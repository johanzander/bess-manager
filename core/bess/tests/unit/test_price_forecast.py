"""Tests for the price forecast that stands in until tomorrow's prices exist (#927)."""

from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from core.bess import time_utils
from core.bess.battery_system_manager import BatterySystemManager
from core.bess.exceptions import PriceDataUnavailableError, PriceForecastError
from core.bess.price_forecast import discover_forecast_entity, forecast_spot_prices
from core.bess.price_manager import MockSource, PriceManager
from core.bess.tests.conftest import MockSensorCollector

STOCKHOLM = ZoneInfo("Europe/Stockholm")
DAY = date(2026, 9, 16)  # the day conftest.py pins the clock to
QUARTER = timedelta(minutes=15)


@pytest.fixture(autouse=True)
def _stockholm(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    previous = time_utils.TIMEZONE
    time_utils.set_timezone("Europe/Stockholm")
    monkeypatch.setattr(time_utils, "today", lambda: DAY)
    monkeypatch.setattr(
        time_utils, "now", lambda: datetime(2026, 9, 16, 13, 30, tzinfo=STOCKHOLM)
    )
    yield
    time_utils.TIMEZONE = previous


def _starts(day: date) -> list[datetime]:
    return [
        time_utils.period_start(day, i).astimezone(UTC)
        for i in range(time_utils.get_period_count(day))
    ]


def _spot(day: date) -> list[float]:
    """Spot prices in SEK that differ every quarter and every day."""
    return [
        0.4 + 0.02 * ((i * 7 + day.day * 13) % 41) + 0.003 * (i % 4)
        for i in range(len(_starts(day)))
    ]


def _known(day: date) -> dict[datetime, float]:
    return dict(zip(_starts(day), _spot(day), strict=True))


def _as_sold(spot_sek: float) -> float:
    """A sensor in EUR with a surcharge and 25% VAT, rounded as spotforecast does."""
    return round((spot_sek / 11.2 + 0.03) * 1.25, 5)


def _hourly_sensor(
    *days: date,
    from_hour: int = 0,
    price_of: Callable[[float], float] = _as_sold,
) -> dict[str, Any]:
    """spotforecast's attribute layout."""
    prices = []
    for day in days:
        starts, spot = _starts(day), _spot(day)
        for i in range(0, len(starts), 4):
            local = starts[i].astimezone(STOCKHOLM)
            prices.append(
                {
                    "start": local.isoformat(),
                    "end": (starts[i] + 4 * QUARTER).astimezone(STOCKHOLM).isoformat(),
                    "price": price_of(sum(spot[i : i + 4]) / 4),
                    "origin": "market" if day == days[0] else "forecast",
                }
            )
    return {"prices": prices[from_hour:]}


def _hour_means(spot: list[float]) -> list[float]:
    return [sum(spot[i : i + 4]) / 4 for i in range(0, len(spot), 4) for _ in range(4)]


@pytest.mark.parametrize("from_hour", [0, 12, 20])
def test_sensor_in_another_currency_with_vat_gives_the_spot_price(
    from_hour: int,
) -> None:
    tomorrow = DAY + timedelta(days=1)
    result = forecast_spot_prices(
        _hourly_sensor(DAY, tomorrow, from_hour=from_hour), _known(DAY), tomorrow
    )
    assert result == pytest.approx(_hour_means(_spot(tomorrow)), abs=0.001)


@pytest.mark.parametrize(
    ("tomorrow", "periods"), [(date(2026, 3, 29), 92), (date(2026, 10, 25), 100)]
)
def test_every_period_is_priced_on_clock_change_days(
    tomorrow: date, periods: int
) -> None:
    today = tomorrow - timedelta(days=1)
    result = forecast_spot_prices(
        _hourly_sensor(today, tomorrow), _known(today), tomorrow
    )
    assert len(result) == periods
    assert result == pytest.approx(_hour_means(_spot(tomorrow)), abs=0.001)


def test_quarter_hour_sensor_keeps_its_resolution() -> None:
    """EpexPredictor lists quarter-hours as startsAt/total."""
    tomorrow = DAY + timedelta(days=1)
    attributes = {
        "prices": [
            {"startsAt": start.isoformat(), "total": spot / 11.2}
            for day in (DAY, tomorrow)
            for start, spot in _known(day).items()
        ]
    }
    result = forecast_spot_prices(attributes, _known(DAY), tomorrow)
    assert result == pytest.approx(_spot(tomorrow))


def test_nord_pool_style_template_sensor_is_read() -> None:
    tomorrow = DAY + timedelta(days=1)
    attributes = {
        name: [{"start": s.isoformat(), "value": p} for s, p in _known(day).items()]
        for name, day in (("raw_today", DAY), ("raw_tomorrow", tomorrow))
    }
    result = forecast_spot_prices(attributes, _known(DAY), tomorrow)
    assert result == pytest.approx(_spot(tomorrow))


def _unreadable() -> dict[str, Any]:
    return {"prices": None}


def _not_a_number() -> dict[str, Any]:
    attributes = _hourly_sensor(DAY, DAY + timedelta(days=1))
    attributes["prices"][0]["price"] = "unknown"
    return attributes


def _other_area() -> dict[str, Any]:
    attributes = _hourly_sensor(DAY, DAY + timedelta(days=1))
    for i, entry in enumerate(attributes["prices"]):
        entry["price"] += 0.004 * (i % 3)
    return attributes


def _upside_down() -> dict[str, Any]:
    return _hourly_sensor(DAY, DAY + timedelta(days=1), price_of=lambda p: -p)


def _too_little_of_today() -> dict[str, Any]:
    return _hourly_sensor(DAY, DAY + timedelta(days=1), from_hour=21)


def _ends_early() -> dict[str, Any]:
    return {"prices": _hourly_sensor(DAY, DAY + timedelta(days=1))["prices"][:-1]}


@pytest.mark.parametrize(
    "sensor",
    [
        _unreadable,
        _not_a_number,
        _other_area,
        _upside_down,
        _too_little_of_today,
        _ends_early,
    ],
)
def test_untrustworthy_sensor_is_refused(sensor: Callable[[], dict[str, Any]]) -> None:
    with pytest.raises(PriceForecastError):
        forecast_spot_prices(sensor(), _known(DAY), DAY + timedelta(days=1))


# --- PriceManager -----------------------------------------------------------


class _Market(MockSource):
    """A market that has published only the days in ``published``."""

    def __init__(self, *published: date) -> None:
        super().__init__([])
        self.published = set(published)

    def get_prices_for_date(self, target_date: date) -> list:
        if target_date not in self.published:
            raise PriceDataUnavailableError(target_date)
        return _spot(target_date)


def _manager(
    market: MockSource, source: Callable[[], dict[str, Any] | None] | None
) -> PriceManager:
    return PriceManager(
        price_source=market,
        markup_rate=0.08,
        vat_multiplier=1.25,
        additional_costs=0.5,
        tax_reduction=0.1,
        area="SE4",
        price_forecast_source=source,
    )


TOMORROW = DAY + timedelta(days=1)


def test_forecast_fills_in_tomorrow_until_the_real_prices_arrive() -> None:
    market = _Market(DAY)
    manager = _manager(market, lambda: _hourly_sensor(DAY, TOMORROW))

    manager.refresh_cache()
    planned = manager.get_cached_tomorrow_prices()
    spot = _hour_means(_spot(TOMORROW))
    assert all(entry["isForecast"] for entry in planned)
    assert [e["buyPrice"] for e in planned] == pytest.approx(
        [(p + 0.08) * 1.25 + 0.5 for p in spot], abs=0.002
    )
    assert [e["sellPrice"] for e in planned] == pytest.approx(
        [p + 0.1 for p in spot], abs=0.002
    )
    assert manager.get_tomorrow_prices() == []
    assert not any(e["isForecast"] for e in manager.get_cached_today_prices())

    market.published.add(TOMORROW)
    manager.refresh_cache()
    real = manager.get_cached_tomorrow_prices()
    assert [e["price"] for e in real] == _spot(TOMORROW)
    assert not any(e["isForecast"] for e in real)


def test_forecast_never_becomes_todays_price_at_midnight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = _manager(_Market(DAY), lambda: _hourly_sensor(DAY, TOMORROW))
    manager.refresh_cache()

    monkeypatch.setattr(time_utils, "today", lambda: TOMORROW)
    assert manager.get_cached_today_prices() == []
    assert manager.get_cached_tomorrow_prices() == []


def test_untrusted_sensor_drops_the_forecast_and_warns() -> None:
    sensor = {"attributes": _hourly_sensor(DAY, TOMORROW)}
    manager = _manager(_Market(DAY), lambda: sensor["attributes"])
    manager.refresh_cache()
    assert manager.get_cached_tomorrow_prices()
    assert _forecast_health(manager) == []

    sensor["attributes"] = _other_area()
    manager.refresh_cache()
    assert manager.get_cached_tomorrow_prices() == []
    (check,) = _forecast_health(manager)
    assert check["status"] == "WARNING"
    assert check["required"] is False
    assert "price area" in check["checks"][0]["error"]
    # Settings looks the status up by this key to mark the sensor's section.
    assert check["checks"][0]["key"] == "price_forecast"


def test_failed_read_keeps_the_forecast_and_warns() -> None:
    def read() -> dict[str, Any]:
        if failing:
            raise ConnectionError("HA is restarting")
        return _hourly_sensor(DAY, TOMORROW)

    failing = False
    manager = _manager(_Market(DAY), read)
    manager.refresh_cache()
    before = manager.get_cached_tomorrow_prices()

    failing = True
    manager.refresh_cache()
    assert manager.get_cached_tomorrow_prices() == before
    assert len(_forecast_health(manager)) == 1


def test_clearing_the_cache_forgets_the_forecast() -> None:
    manager = _manager(_Market(DAY), lambda: _hourly_sensor(DAY, TOMORROW))
    manager.refresh_cache()
    manager.clear_cache()
    assert manager.get_cached_tomorrow_prices() == []


def test_nothing_changes_without_a_sensor() -> None:
    manager = _manager(_Market(DAY), lambda: None)
    manager.refresh_cache()
    assert manager.get_cached_tomorrow_prices() == []
    assert _forecast_health(manager) == []


def _forecast_health(manager: PriceManager) -> list[dict[str, Any]]:
    return [c for c in manager.check_health() if c["name"] == "Price Forecast"]


# --- From Home Assistant ----------------------------------------------------


@pytest.mark.parametrize(
    ("configured", "expected_periods"), [("sensor.forecast", 96), ("", 0)]
)
def test_configured_sensor_reaches_the_plan(
    mock_controller: Any,
    monkeypatch: pytest.MonkeyPatch,
    configured: str,
    expected_periods: int,
) -> None:
    def state(entity_id: str) -> dict[str, Any]:
        assert entity_id == "sensor.forecast"
        return {"state": "0.1", "attributes": _hourly_sensor(DAY, TOMORROW)}

    monkeypatch.setattr(mock_controller, "get_entity_state_raw", state, raising=False)
    system = BatterySystemManager(
        controller=mock_controller,
        price_source=_Market(DAY),
        energy_provider_config={
            "provider": "nordpool_official",
            "price_forecast": {"entity": configured},
        },
        addon_options={},
    )
    system.price_manager.refresh_cache()
    assert len(system.price_manager.get_cached_tomorrow_prices()) == expected_periods


@pytest.mark.slow
@patch("core.bess.battery_system_manager.SensorCollector", MockSensorCollector)
def test_plan_marks_only_the_periods_it_priced_on_the_forecast(
    mock_controller: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        mock_controller,
        "get_entity_state_raw",
        lambda entity_id: {"attributes": _hourly_sensor(DAY, TOMORROW)},
        raising=False,
    )
    mock_controller.settings["battery_soc"] = 50
    system = BatterySystemManager(
        controller=mock_controller,
        price_source=_Market(DAY),
        energy_provider_config={
            "provider": "nordpool_official",
            "price_forecast": {"entity": "sensor.forecast"},
        },
        addon_options={"inverter": {"platform": "growatt_server_min"}},
    )
    system.price_manager.refresh_cache()

    assert system._update_battery_schedule(current_period=0, prepare_next_day=False)

    (schedule,) = system.schedule_store.get_all_schedules_today()
    marked = [p.is_forecast_price for p in schedule.optimization_result.period_data]
    assert marked == [False] * 96 + [True] * 96


def _registered(platform: str, unique_id: str, entity_id: str, **extra: Any) -> dict:
    return {
        "platform": platform,
        "unique_id": unique_id,
        "entity_id": entity_id,
        **extra,
    }


SE3 = _registered("spotforecast", "SE3_current_price", "sensor.price_se3")
SE4 = _registered("spotforecast", "SE4_current_price", "sensor.renamed_by_user")
EPEX = _registered("epexpredictor", "01ABC_prediction", "sensor.epex")


@pytest.mark.parametrize(
    ("registry", "area", "expected"),
    [
        ([SE3, SE4], "SE4", "sensor.renamed_by_user"),
        ([SE3, EPEX], None, "sensor.price_se3"),
        ([EPEX, SE4], "SE4", "sensor.renamed_by_user"),
        ([EPEX], "SE4", "sensor.epex"),
        ([{**SE4, "disabled_by": "user"}], "SE4", None),
        ([_registered("spotforecast", "SE4_forecast_issued", "sensor.x")], "SE4", None),
        ([_registered("template", "SE4_current_price", "sensor.x")], "SE4", None),
    ],
)
def test_discovery_finds_the_forecast_sensor(
    registry: list[dict], area: str | None, expected: str | None
) -> None:
    assert discover_forecast_entity(registry, area) == expected
