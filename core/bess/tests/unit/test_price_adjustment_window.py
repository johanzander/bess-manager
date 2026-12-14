from dataclasses import FrozenInstanceError

import pytest

from core.bess.settings import (
    PriceAdjustmentWindow,
    PriceSettings,
    parse_price_adjustment_windows,
)


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("06:00", "22:00"),
        ("22:00", "06:00"),
        ("00:00", "00:00"),
        ("06:15", "07:45"),
    ],
)
def test_parses_valid_window_ranges(start: str, end: str) -> None:
    windows = parse_price_adjustment_windows([{"start": start, "end": end}])

    assert windows == [PriceAdjustmentWindow(start=start, end=end)]


@pytest.mark.parametrize("op", ["any", "gt", "ge", "eq", "lt", "le"])
def test_parses_supported_spot_operators(op: str) -> None:
    windows = parse_price_adjustment_windows(
        [{"start": "06:00", "end": "22:00", "op": op, "threshold": 0.1}]
    )

    assert windows[0].op == op
    assert windows[0].threshold == 0.1


@pytest.mark.parametrize(
    ("window", "invalid_field"),
    [
        ({"start": "6:00", "end": "22:00"}, "start"),
        ({"start": "24:00", "end": "22:00"}, "start"),
        ({"start": "06:60", "end": "22:00"}, "start"),
        ({"start": "06:00", "end": "22:00", "op": "="}, "op"),
        ({"start": "06:00", "end": "22:00", "op": []}, "op"),
        ({"start": "06:00", "end": "22:00", "op": 1}, "op"),
        ({"start": "06:00", "end": "22:00", "extra": 1}, "extra"),
        ({"start": "06:00"}, "end"),
        ({"start": "06:00", "end": "22:00", "amount": True}, "amount"),
        ({"start": "06:00", "end": "22:00", "amount": "0.5"}, "amount"),
        (
            {"start": "06:00", "end": "22:00", "spot_factor": float("nan")},
            "spot_factor",
        ),
        ({"start": "06:00", "end": "22:00", "threshold": float("inf")}, "threshold"),
        (
            {"start": "06:00", "end": "22:00", "spot_factor": float("-inf")},
            "spot_factor",
        ),
    ],
)
def test_rejects_malformed_window_with_index_and_field(
    window: dict[str, object], invalid_field: str
) -> None:
    with pytest.raises(ValueError, match=rf"export_time_windows\[0\].{invalid_field}"):
        parse_price_adjustment_windows([window])


def test_rejects_non_object_window_with_index() -> None:
    with pytest.raises(ValueError, match=r"export_time_windows\[0\]"):
        parse_price_adjustment_windows([42])


@pytest.mark.parametrize(
    ("field", "start", "end", "endpoint"),
    [
        ("import_time_windows", "07:05", "07:10", "start"),
        ("export_time_windows", "07:00", "07:10", "end"),
    ],
)
def test_rejects_off_quarter_window_endpoints(
    field: str, start: str, end: str, endpoint: str
) -> None:
    with pytest.raises(
        ValueError, match=rf"{field}\[0\]\.{endpoint} must be on a quarter hour"
    ):
        parse_price_adjustment_windows([{"start": start, "end": end}], field)


def test_each_price_settings_instance_gets_an_independent_window_list() -> None:
    first = PriceSettings()
    second = PriceSettings()

    assert first.export_vat_multiplier == 1.0
    assert first.export_additional_costs == 0.0
    assert first.export_time_windows == []
    assert second.export_time_windows == []
    assert first.export_time_windows is not second.export_time_windows


def test_update_parses_windows_before_mutating_other_settings() -> None:
    settings = PriceSettings()

    with pytest.raises(ValueError):
        settings.update(
            area="SE3",
            markup_rate=0.5,
            export_time_windows=[{"start": "not-a-time", "end": "22:00"}],
        )

    assert settings.area == ""
    assert settings.markup_rate == 0.08
    assert settings.export_time_windows == []


def test_update_rejects_unknown_key_before_mutating_settings() -> None:
    settings = PriceSettings()

    with pytest.raises(AttributeError):
        settings.update(area="SE3", unknown_price_field=1)

    assert settings.area == ""


def test_price_adjustment_window_is_immutable() -> None:
    window = PriceAdjustmentWindow(start="06:00", end="22:00")

    with pytest.raises(FrozenInstanceError):
        window.amount = 0.1  # type: ignore[misc]
