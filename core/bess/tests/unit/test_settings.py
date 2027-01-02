"""Test the new BatterySettings dataclass implementation."""

from dataclasses import replace

import pytest

from core.bess.settings import (
    BatterySettings,
    HomeSettings,
    PeakShavingSettings,
    PriceSettings,
    TemperatureDeratingSettings,
    apply_temperature_derating,
    interpolate_derating,
)


def test_battery_settings_properties():
    """Test that the battery settings properties are correctly set and accessible."""
    # Create with default values
    settings = BatterySettings()

    # Test that primary fields are set correctly
    assert settings.total_capacity == 30.0
    assert settings.min_soc == 10
    assert settings.max_soc == 100
    assert settings.max_charge_power_kw == 15.0
    assert settings.max_discharge_power_kw == 15.0

    # Test that computed fields are calculated correctly
    assert settings.reserved_capacity == 3.0  # 10% of 30

    # Test with custom values
    custom_settings = BatterySettings(
        total_capacity=50.0,
        min_soc=20,
        max_soc=90,
        max_charge_power_kw=10.0,
        max_discharge_power_kw=8.0,
        cycle_cost_per_kwh=0.25,
    )

    assert custom_settings.total_capacity == 50.0
    assert custom_settings.min_soc == 20
    assert custom_settings.max_soc == 90
    assert custom_settings.max_charge_power_kw == 10.0
    assert custom_settings.max_discharge_power_kw == 8.0

    # Test computed fields with custom values
    assert custom_settings.reserved_capacity == 10.0  # 20% of 50


def test_battery_settings_update():
    """Test the update method of BatterySettings."""
    settings = BatterySettings()

    # Update with canonical keys
    settings.update(
        total_capacity=40.0, min_soc=15, max_soc=95, max_charge_power_kw=12.0
    )

    assert settings.total_capacity == 40.0
    assert settings.min_soc == 15
    assert settings.max_soc == 95
    assert settings.max_charge_power_kw == 12.0

    # Verify computed fields are updated
    assert settings.reserved_capacity == 6.0  # 15% of 40

    # Update with canonical keys again
    settings.update(
        total_capacity=35.0, min_soc=20, max_soc=90, max_charge_power_kw=10.0
    )

    assert settings.total_capacity == 35.0
    assert settings.min_soc == 20
    assert settings.max_soc == 90
    assert settings.max_charge_power_kw == 10.0

    # Verify computed fields are updated again
    assert settings.reserved_capacity == 7.0  # 20% of 35


def test_battery_settings_from_ha_config():
    """Test creating BatterySettings from Home Assistant config."""
    settings = BatterySettings()

    # Test with valid config using only canonical keys
    config = {
        "battery": {
            "total_capacity": 40.0,
            "max_charge_power_kw": 12.0,
            "max_discharge_power_kw": 12.0,
            "cycle_cost_per_kwh": 0.35,
        }
    }

    settings.from_ha_config(config)

    assert settings.total_capacity == 40.0
    assert settings.max_charge_power_kw == 12.0
    assert settings.max_discharge_power_kw == 12.0
    assert settings.cycle_cost_per_kwh == 0.35

    # Verify computed fields
    assert settings.reserved_capacity == 4.0  # 10% of 40


def test_battery_settings_inverter_max_ac_power_defaults_off():
    """The AC cap defaults to 0 (disabled) so existing installs are unaffected."""
    settings = BatterySettings()

    assert settings.inverter_max_ac_power_kw == 0.0
    assert settings.inverter_ac_power_margin == 0.05

    settings.update(inverter_max_ac_power_kw=5.0, inverter_ac_power_margin=0.1)
    assert settings.inverter_max_ac_power_kw == 5.0
    assert settings.inverter_ac_power_margin == 0.1


def test_battery_settings_inverter_max_ac_power_validation():
    with pytest.raises(ValueError):
        BatterySettings(inverter_max_ac_power_kw=-1.0)

    with pytest.raises(ValueError):
        BatterySettings(inverter_ac_power_margin=1.0)

    with pytest.raises(ValueError):
        BatterySettings(inverter_ac_power_margin=-0.1)

    settings = BatterySettings()
    with pytest.raises(ValueError):
        settings.update(inverter_ac_power_margin=1.5)


def test_measured_efficiency_below_the_settings_floor_is_still_modelled() -> None:
    """The performance analysis copies the settings with efficiencies measured
    from history; a meter that reads low must not crash it (#1010)."""
    with pytest.raises(ValueError):
        BatterySettings().update(efficiency_discharge=0.4)

    measured = replace(BatterySettings(), efficiency_discharge=0.4)
    assert measured.efficiency_discharge == 0.4


def test_battery_settings_camelcase_no_longer_accepted():
    """BatterySettings.update() no longer translates camelCase — snake_case
    is the canonical, single format for both the startup and PATCH paths
    (issue #197, extended to Battery/Home in #219). CamelCase translation
    for API payloads belongs in the API layer, not here."""
    settings = BatterySettings()

    with pytest.raises(AttributeError):
        settings.update(totalCapacity=25.0)


def test_battery_settings_invalid_key_raises_error():
    """Test that update method raises AttributeError for invalid keys."""
    settings = BatterySettings()

    with pytest.raises(AttributeError) as exc_info:
        settings.update(invalid_key=123)

    assert "BatterySettings has no attribute 'invalid_key'" in str(exc_info.value)


def test_price_settings_update_snake_case():
    """PriceSettings.update() accepts the store's native snake_case keys."""
    settings = PriceSettings()

    settings.update(area="SE3", markup_rate=0.42, vat_multiplier=1.1)

    assert settings.area == "SE3"
    assert settings.markup_rate == 0.42
    assert settings.vat_multiplier == 1.1


def test_price_settings_camelcase_no_longer_accepted():
    """PriceSettings.update() no longer translates camelCase — snake_case
    is the canonical, single format for both the startup and PATCH paths
    (issue #197). CamelCase translation for API payloads belongs in the
    API layer, not here."""
    settings = PriceSettings()

    with pytest.raises(AttributeError):
        settings.update(markupRate=0.5)


def test_price_settings_has_no_min_profit_field() -> None:
    """min_profit was a dead PriceSettings field (issue #773): no code in
    core/ ever read it (the profitability-floor mechanism it once fed was
    removed from _compute_reward in an earlier Bellman-optimality refactor),
    it was never exposed via the wizard/frontend, and it only ever appeared
    in debug-bundle settings dumps, misleading users doing root-cause
    analysis from a bundle. Removed rather than kept as a documented no-op."""
    settings = PriceSettings()

    assert not hasattr(settings, "min_profit")


def test_battery_settings_update_rejects_method_names():
    """update() validates against dataclass fields, not hasattr() — a key
    matching a method/property name (e.g. 'update' itself) must raise, not
    silently overwrite the method via setattr."""
    settings = BatterySettings()

    with pytest.raises(AttributeError):
        settings.update(update=123)

    assert callable(settings.update)


def test_battery_settings_independent_charge_discharge_power():
    """Test that charge and discharge power can be set independently."""
    settings = BatterySettings()

    # Test both orderings - should give same result regardless of key order
    settings.update(max_charge_power_kw=10.0, max_discharge_power_kw=8.0)
    assert settings.max_charge_power_kw == 10.0
    assert settings.max_discharge_power_kw == 8.0

    # Test reverse order - should NOT have dict ordering bugs
    settings2 = BatterySettings()
    settings2.update(max_discharge_power_kw=8.0, max_charge_power_kw=10.0)
    assert settings2.max_charge_power_kw == 10.0
    assert settings2.max_discharge_power_kw == 8.0


def test_temperature_derating_defaults():
    """Test TemperatureDeratingSettings defaults."""
    settings = TemperatureDeratingSettings()
    assert settings.enabled is False
    assert len(settings.derating_curve) == 5
    assert settings.derating_curve[0] == (-1.0, 20.0)
    assert settings.derating_curve[-1] == (15.0, 100.0)


def test_temperature_derating_from_ha_config():
    """Test loading temperature derating settings from config."""
    settings = TemperatureDeratingSettings()
    config = {
        "battery": {
            "temperature_derating": {
                "enabled": True,
                "weather_entity": "weather.forecast_home",
                "derating_curve": [
                    [0, 0],
                    [10, 50],
                    [20, 100],
                ],
            }
        }
    }
    settings.from_ha_config(config)
    assert settings.enabled is True
    assert settings.weather_entity == "weather.forecast_home"
    assert len(settings.derating_curve) == 3
    assert settings.derating_curve[0] == (0.0, 0.0)
    assert settings.derating_curve[1] == (10.0, 50.0)
    assert settings.derating_curve[2] == (20.0, 100.0)


def test_temperature_derating_from_ha_config_disabled():
    """Test loading with derating disabled."""
    settings = TemperatureDeratingSettings()
    config = {"battery": {}}
    settings.from_ha_config(config)
    assert settings.enabled is False


def test_peak_shaving_defaults() -> None:
    """Test PeakShavingSettings defaults (disabled, Mon-Fri, 07:00-20:00)."""
    settings = PeakShavingSettings()
    assert settings.enabled is False
    assert settings.start_time == "07:00"
    assert settings.end_time == "20:00"
    assert settings.days == [0, 1, 2, 3, 4]
    assert settings.max_import_kw == 0.0
    assert settings.floor_kw == 0.0
    assert settings.all_day is False


def test_peak_shaving_from_ha_config() -> None:
    """Test loading peak-shaving settings from config."""
    settings = PeakShavingSettings()
    config = {
        "home": {
            "peak_shaving": {
                "enabled": True,
                "start_time": "06:00",
                "end_time": "22:00",
                "days": [0, 1, 2, 3, 4, 5, 6],
                "max_import_kw": 2.5,
                "floor_kw": 1.5,
                "all_day": True,
            }
        }
    }
    settings.from_ha_config(config)
    assert settings.all_day is True
    assert settings.enabled is True
    assert settings.start_time == "06:00"
    assert settings.end_time == "22:00"
    assert settings.days == [0, 1, 2, 3, 4, 5, 6]
    assert settings.max_import_kw == 2.5
    assert settings.floor_kw == 1.5


def test_peak_shaving_from_ha_config_disabled() -> None:
    """Test loading with peak-shaving unconfigured -- stays at defaults."""
    settings = PeakShavingSettings()
    config: dict = {"home": {}}
    settings.from_ha_config(config)
    assert settings.enabled is False


def test_interpolate_derating_below_range():
    """Test derating below the curve range returns lowest point value."""
    curve = [(-1.0, 0.0), (0.0, 20.0), (15.0, 100.0)]
    assert interpolate_derating(-10.0, curve) == 0.0
    assert interpolate_derating(-1.0, curve) == 0.0


def test_interpolate_derating_above_range():
    """Test derating above the curve range returns highest point value."""
    curve = [(-1.0, 0.0), (0.0, 20.0), (15.0, 100.0)]
    assert interpolate_derating(15.0, curve) == 100.0
    assert interpolate_derating(30.0, curve) == 100.0


def test_interpolate_derating_at_points():
    """Test derating at exact curve points."""
    curve = [(-1.0, 0.0), (0.0, 20.0), (5.0, 50.0), (10.0, 80.0), (15.0, 100.0)]
    assert interpolate_derating(0.0, curve) == 20.0
    assert interpolate_derating(5.0, curve) == 50.0
    assert interpolate_derating(10.0, curve) == 80.0


def test_interpolate_derating_between_points():
    """Test linear interpolation between curve points."""
    curve = [(0.0, 0.0), (10.0, 100.0)]
    assert interpolate_derating(5.0, curve) == 50.0
    assert interpolate_derating(2.5, curve) == 25.0
    assert interpolate_derating(7.5, curve) == 75.0


def test_interpolate_derating_empty_curve():
    """Test empty curve returns 100%."""
    assert interpolate_derating(10.0, []) == 100.0


def test_apply_temperature_derating():
    """Test applying derating to produce per-period charge power limits."""
    curve = [(0.0, 0.0), (10.0, 50.0), (20.0, 100.0)]
    max_power = 5.0
    temperatures = [0.0, 5.0, 10.0, 15.0, 20.0, 25.0]

    result = apply_temperature_derating(max_power, temperatures, curve)

    assert len(result) == 6
    assert result[0] == 0.0  # 0°C -> 0% -> 0kW
    assert result[1] == 1.25  # 5°C -> 25% -> 1.25kW
    assert result[2] == 2.5  # 10°C -> 50% -> 2.5kW
    assert result[3] == 3.75  # 15°C -> 75% -> 3.75kW
    assert result[4] == 5.0  # 20°C -> 100% -> 5kW
    assert result[5] == 5.0  # 25°C -> 100% -> 5kW


# === HomeSettings phase_count tests ===


def test_home_settings_phase_count_default():
    """Test phase_count defaults to 3."""
    settings = HomeSettings()
    assert settings.phase_count == 3


def test_home_settings_phase_count_single():
    """Test phase_count can be set to 1."""
    settings = HomeSettings(phase_count=1)
    assert settings.phase_count == 1


def test_home_settings_phase_count_invalid():
    """Test phase_count rejects invalid values."""
    with pytest.raises(AssertionError, match="phase_count must be 1 or 3"):
        HomeSettings(phase_count=2)

    with pytest.raises(AssertionError, match="phase_count must be 1 or 3"):
        HomeSettings(phase_count=0)


def test_home_settings_update_phase_count():
    """Test update() with phase_count (snake_case, the store's native format)."""
    settings = HomeSettings()
    assert settings.phase_count == 3

    settings.update(phase_count=1)
    assert settings.phase_count == 1


def test_home_settings_update_phase_count_invalid():
    """Test update() rejects invalid phase_count."""
    settings = HomeSettings()

    with pytest.raises(AssertionError, match="phase_count must be 1 or 3"):
        settings.update(phase_count=2)


def test_home_settings_camelcase_no_longer_accepted():
    """HomeSettings.update() no longer translates camelCase — snake_case
    is the canonical, single format for both the startup and PATCH paths
    (issue #197, extended to Battery/Home in #219)."""
    settings = HomeSettings()

    with pytest.raises(AttributeError):
        settings.update(phaseCount=1)


def test_home_settings_invalid_key_raises_error():
    settings = HomeSettings()

    with pytest.raises(AttributeError) as exc_info:
        settings.update(invalid_key=123)

    assert "HomeSettings has no attribute 'invalid_key'" in str(exc_info.value)


def test_home_settings_update_rejects_method_names():
    """update() validates against dataclass fields, not hasattr() — a key
    matching a method/property name (e.g. 'update' itself) must raise, not
    silently overwrite the method via setattr."""
    settings = HomeSettings()

    with pytest.raises(AttributeError):
        settings.update(update=123)

    assert callable(settings.update)


def test_home_settings_from_ha_config_phase_count():
    """Test from_ha_config reads phase_count."""
    settings = HomeSettings()
    config = {
        "home": {
            "max_fuse_current": 25,
            "voltage": 230,
            "safety_margin_factor": 1.0,
            "phase_count": 1,
            "consumption": 3.5,
            "currency": "GBP",
            "power_monitoring_enabled": False,
        }
    }
    settings.from_ha_config(config)
    assert settings.phase_count == 1


def test_home_settings_from_ha_config_phase_count_default():
    """Test from_ha_config defaults phase_count to 3."""
    settings = HomeSettings()
    config = {
        "home": {
            "consumption": 3.5,
            "currency": "SEK",
            "power_monitoring_enabled": False,
        }
    }
    settings.from_ha_config(config)
    assert settings.phase_count == 3
