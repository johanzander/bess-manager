"""What a Growatt VPP percentage is a percentage of, per generation (#976).

GEN3: a SPH 10000 (10 kW inverter, 6.4 kW battery) moved ~500 W at +/-5%, so
the base is the inverter's rating. BESS scaled against the battery's limit, so
a planned 3.2 kW export went out as -50% and delivered 5 kW, and a
fuse-throttled grid charge overshot the headroom it was sized to.

GEN4: a 17 kW MID with a 10 kW battery charged at 10 kW x percent, so the base
is the battery's limit and the inverter's rating must not enter into it.

The simulated inverter's base is stated separately from the controller's, so
the export test asserts the outcome: a DP-optimized plan executed through the production
command path must cost what it planned (R == P) and follow the planned SoE.
"""

import pytest

from core.bess.dp_battery_algorithm import optimize_battery_schedule
from core.bess.exceptions import SystemConfigurationError
from core.bess.execution_model import PlatformCapabilities
from core.bess.settings import BatterySettings, HomeSettings
from core.bess.simulation.vpp_simulator import simulate_vpp
from core.bess.solax_modbus_growatt_controller import (
    SolaxModbusGrowattController,
    SolaxModbusGrowattSphController,
)
from core.bess.tests.conftest import MockHomeAssistantController
from core.bess.tests.helpers import make_battery_settings

DT = 0.25
RATED_KW = 10.0  # SPH 10000TL3 -- what vpp_power scales against
# What the inverter does with a percentage, stated here and not read from the
# controller under test, which would only compare a wrong base with itself.
GEN3_HARDWARE = PlatformCapabilities(
    discharge_resolution_kw=RATED_KW / 100, charge_resolution_kw=RATED_KW / 100
)
BATTERY_KW = 6.4  # ARK 12.5 kWh -- the battery's own limit


def _settings() -> BatterySettings:
    settings: BatterySettings = make_battery_settings(
        total_capacity=12.5,
        min_soc=10.0,
        max_charge_power_kw=BATTERY_KW,
        max_discharge_power_kw=BATTERY_KW,
        inverter_rated_power_kw=RATED_KW,
    )
    return settings


def _vpp_capabilities(settings: BatterySettings) -> PlatformCapabilities:
    return PlatformCapabilities.from_controller(
        SolaxModbusGrowattSphController(settings), settings
    )


def test_partial_export_executes_as_planned() -> None:
    """A partial BATTERY_EXPORT must deliver the planned power, not 1.56x it.

    Before #976 a -14% command was meant as 14% of 6.4 kW but the inverter
    applied it to 10 kW: the export periods over-delivered, the battery ran
    down early and the realized cost and SoE trajectory left the plan.
    """
    settings = _settings()
    n = 8
    buy = [1.0] * n
    buy[6] = 3.5
    sell = [0.1] * n
    sell[3] = 3.0
    home = [0.0] * n
    home[6] = 1.2
    solar = [0.0] * n
    initial_soe = 3.25

    result = optimize_battery_schedule(
        buy,
        sell,
        home,
        settings,
        solar_production=solar,
        initial_soe=initial_soe,
        period_duration_hours=DT,
        capabilities=_vpp_capabilities(settings),
    )
    intents = [p.decision.strategic_intent for p in result.period_data]
    actions_kw = []
    for p in result.period_data:
        assert p.decision.battery_action is not None
        actions_kw.append(p.decision.battery_action / DT)

    # The scenario must actually reach the branch under test: a partial
    # export, below the battery's own limit, where the base matters.
    partial_exports = [
        a
        for i, a in zip(intents, actions_kw, strict=True)
        if i == "BATTERY_EXPORT" and -BATTERY_KW + 1e-6 < a < -1e-6
    ]
    assert partial_exports, f"no partial export planned: {intents} {actions_kw}"

    sim = simulate_vpp(
        intents,
        actions_kw,
        solar,
        home,
        buy,
        sell,
        initial_soe,
        settings,
        DT,
        intra_period_discharge_allowed=[
            p.decision.intra_period_discharge_allowed for p in result.period_data
        ],
        controller=SolaxModbusGrowattSphController(settings),
        hardware=GEN3_HARDWARE,
    )

    planned_soe = [p.energy.battery_soe_end for p in result.period_data]
    realized_soe = [p.energy.battery_soe_end for p in sim.period_data]
    assert realized_soe == pytest.approx(planned_soe, abs=1e-6)
    assert result.economic_summary is not None
    assert sim.realized_cost == pytest.approx(
        result.economic_summary.battery_solar_cost, abs=1e-6
    )


def test_fuse_limited_grid_charge_commands_the_planned_power() -> None:
    """A fuse-throttled grid charge must command exactly the planned power.

    Asserted on the command, not an outcome, because no execution model can
    run it: `vpp_simulator`'s STORE branch is binary (full rate or hold), so a
    partial VPP charge raises there by design. The command is the right place
    anyway -- the plan is floored onto the command lattice precisely so that
    the written percentage, ceiled back up, lands on the plan and never above
    the import cap (Phase 4c). Before #976 the plan was floored onto a 6.4 kW
    lattice while the inverter executed a 10 kW one, so the write overshot the
    fuse headroom by the ratio of the two.
    """
    settings = _settings()
    n = 8
    buy = [0.2] * 4 + [3.0] * 4
    sell = [0.05] * n
    home = [0.5] * n  # 2 kW of house load beside a single-phase 16 A fuse
    solar = [0.0] * n
    home_settings = HomeSettings(
        max_fuse_current=16,
        voltage=230,
        phase_count=1,
        safety_margin=1.0,
        power_monitoring_enabled=True,
    )

    capabilities = _vpp_capabilities(settings)
    result = optimize_battery_schedule(
        buy,
        sell,
        home,
        settings,
        solar_production=solar,
        initial_soe=settings.min_soe_kwh,
        period_duration_hours=DT,
        capabilities=capabilities,
        home_settings=home_settings,
    )

    controller = SolaxModbusGrowattSphController(settings)
    controller.strategic_intents = [
        p.decision.strategic_intent for p in result.period_data
    ]
    throttled = 0
    for period, p in enumerate(result.period_data):
        if p.decision.strategic_intent != "GRID_CHARGING":
            continue
        assert p.decision.battery_action is not None
        planned_kw = p.decision.battery_action / DT
        if planned_kw >= BATTERY_KW - 1e-6:
            continue
        throttled += 1
        charge_rate = controller.compute_charge_rate(
            "GRID_CHARGING",
            controller.INTENT_TO_CONTROL["GRID_CHARGING"],
            planned_kw,
        )
        commanded_kw = charge_rate * RATED_KW / 100
        assert commanded_kw == pytest.approx(planned_kw, abs=1e-6), (
            f"period {period}: planned {planned_kw:.3f} kW, "
            f"commanded {charge_rate}% = {commanded_kw:.3f} kW"
        )
    assert throttled, "no fuse-throttled grid charge planned"


def test_gen4_scales_by_the_battery_limit_and_ignores_the_rating() -> None:
    """GEN4 must neither need nor use the rating: a 17 kW MID with a 10 kW
    battery charges at 100 W per percent, not 170 W."""
    settings = make_battery_settings(
        total_capacity=20.0,
        min_soc=10.0,
        max_charge_power_kw=10.0,
        max_discharge_power_kw=10.0,
        inverter_rated_power_kw=17.0,
    )
    capabilities = PlatformCapabilities.from_controller(
        SolaxModbusGrowattController(settings, control_mode="vpp"), settings
    )
    assert capabilities.charge_rate_step_kw(settings) == pytest.approx(0.1)
    assert capabilities.discharge_rate_step_kw(settings) == pytest.approx(0.1)

    settings.inverter_rated_power_kw = 0.0
    unset = PlatformCapabilities.from_controller(
        SolaxModbusGrowattController(settings, control_mode="vpp"), settings
    )
    assert unset == capabilities


def test_gen3_refuses_to_run_without_the_rating() -> None:
    settings = _settings()
    settings.inverter_rated_power_kw = 0.0
    with pytest.raises(SystemConfigurationError, match="Inverter Rated Power"):
        _vpp_capabilities(settings)


@pytest.mark.parametrize(
    ("rated_kw", "status", "shown"),
    [
        (10.0, "OK", "10 kW"),
        (0.0, "ERROR", "Not set"),
        (10000.0, "ERROR", "10000 kW"),  # watts typed into the kW field
        (5.0, "WARNING", "5 kW"),  # battery limit above the rating
    ],
)
def test_gen3_health_reports_the_rating(
    rated_kw: float, status: str, shown: str
) -> None:
    settings = _settings()
    settings.inverter_rated_power_kw = rated_kw
    ha = MockHomeAssistantController()
    [health] = SolaxModbusGrowattSphController(settings).check_health(ha)
    [row] = [c for c in health["checks"] if c["key"] == "inverter_rated_power_kw"]
    assert (row["status"], row["displayValue"]) == (status, shown)
    if status == "ERROR":
        assert health["status"] == "ERROR"
