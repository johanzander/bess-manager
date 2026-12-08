"""LOAD_SUPPORT consults the intra-period discharge gate (#520).

    discharge_rate = max(plan_scaled, intra_period_discharge_gate(...))

DIRECTION CHANGE -- these assertions were inverted by #520. Between #393 and
#520 this file pinned the opposite property ("LOAD_SUPPORT's discharge_rate
never exceeds the plan-scaled baseline regardless of the gate"). Read this
before re-reverting on #393's reasoning:

#393 removed LOAD_SUPPORT from the gate as "a broad override of the #147
reservation pacing". That double-counts the reservation. The gate's input is
`decision.intra_period_discharge_allowed`, which the DP decides from dV/dSoE --
its own marginal value of stored energy (#526) -- so the future value the
pacing protects is already inside the comparison the DP made. Gate closed ->
import, reservation protected. Gate open -> the energy is worth more used now
than saved, so there is nothing being reserved. The gate does not override
reservation pacing; it evaluates it.

#393's headline "the gate evaluates true for 51/67 (~76%) of LOAD_SUPPORT
periods" measured gate-OPENNESS, not pacing-override: it means that in 76% of
those periods battery-now genuinely beat grid-now. The breadth is real --
corpus-wide, re-measured post-#526, the gate is open in 431 of 603
LOAD_SUPPORT periods (71.5%) and raises the ceiling in 427 of them -- and is
correct by the argument above, not despite it.

SOLAR_EXPORT/SOLAR_STORAGE are unaffected and predate all of this -- see
test_solar_export_discharge_gate.py / test_solar_storage_discharge_gate.py.
"""

from core.bess.battery_system_manager import BatterySystemManager
from core.bess.price_manager import MockSource
from core.bess.tests.conftest import MockHomeAssistantController
from core.bess.tests.helpers import store_plan_period

PERIOD = 20  # Arbitrary test period (quarter-hour slot)

# battery_action_kw = -3.0 kWh / 0.25h = -12.0 kW... use a smaller action so
# the baseline lands clearly between 0 and 100: -0.75 kWh over a 15-min period
# is -3.0 kW; scale_to_percent(3.0, max_discharge_power_kw=15.0) == 20.
BASELINE_ACTION_KWH = -0.75
BASELINE_DISCHARGE_RATE = 20


def _make_bsm(
    buy_prices: list[float],
) -> tuple[BatterySystemManager, MockHomeAssistantController]:
    controller = MockHomeAssistantController()
    bsm = BatterySystemManager(
        controller=controller,
        price_source=MockSource(buy_prices),
        addon_options={"inverter": {"platform": "growatt_server_min"}},
    )
    return bsm, controller


def _store_plan(bsm: BatterySystemManager, intent: str, *, allowed: bool) -> None:
    """Store PERIOD's plan row: the intent, the baseline discharge action and
    the DP's sub-period discharge authorization (#526 -- the BSM reads the
    decision, not the shadow price it was derived from). The write path reads
    this time-keyed row, not the controller's arrays (#952)."""
    store_plan_period(
        bsm, PERIOD, intent, BASELINE_ACTION_KWH, discharge_allowed=allowed
    )


class TestLoadSupportDischargeCap:
    """BSM-integration coverage: proves the gate fires for LOAD_SUPPORT in the
    real hardware-write path (_apply_period_schedule) -- raising the ceiling
    when the DP authorized sub-period discharge, leaving the plan-scaled
    baseline alone when it did not. Mirrors TestSolarExportDischargeGate's
    structure. (A period with no plan at all is not written: see
    test_period_reconcile.py.)"""

    def test_ceiling_raised_when_dp_authorizes(self):
        """DP authorized sub-period discharge -> gate open: the stored energy
        is worth less than buying now, so nothing is being reserved and the
        ceiling opens above the plan-scaled baseline to cover the deficit from
        the battery (#520)."""
        bsm, controller = _make_bsm(buy_prices=[2.0] * 96)
        _store_plan(bsm, "LOAD_SUPPORT", allowed=True)

        bsm._apply_period_schedule(PERIOD)

        assert controller.calls["discharge_rate"][-1] == 100

    def test_baseline_preserved_when_dp_withholds_authorization(self):
        """DP withheld authorization -> gate closed: the reserve is genuinely
        worth more later, so the deficit is bought from grid and the DP's own
        planned discharge (the baseline) is left exactly as planned -- neither
        raised nor lowered (lowering would regress #147)."""
        bsm, controller = _make_bsm(buy_prices=[0.2] * 96)
        _store_plan(bsm, "LOAD_SUPPORT", allowed=False)

        bsm._apply_period_schedule(PERIOD)

        assert controller.calls["discharge_rate"][-1] == BASELINE_DISCHARGE_RATE

    def test_battery_export_is_unaffected(self):
        """BATTERY_EXPORT has no deficit backstop (grid_first) -- it was never
        part of this gate and still isn't, even when the DP authorized
        sub-period discharge."""
        bsm, controller = _make_bsm(buy_prices=[2.0] * 96)
        _store_plan(bsm, "BATTERY_EXPORT", allowed=True)

        bsm._apply_period_schedule(PERIOD)

        assert controller.calls["discharge_rate"][-1] == BASELINE_DISCHARGE_RATE
