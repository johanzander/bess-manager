"""Tests for GET/PUT/DELETE /api/force-mode and the startup restore.

The system object is mocked: these verify what the API persists and tells the
system to do, not how the core applies a forced mode.
"""

import sys
import threading
from collections.abc import Iterator
from copy import deepcopy
from unittest.mock import MagicMock

import pytest
from api import router
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.bess.exceptions import SystemConfigurationError
from core.bess.force_mode import FORCE_MODE_REBUILD_FAILURE
from core.bess.period_target import ApplyTrigger

_test_app = FastAPI()
_test_app.include_router(router)
_client = TestClient(_test_app, raise_server_exceptions=False)

_SUPPORTED = frozenset({"IDLE", "LOAD_SUPPORT", "SOLAR_STORAGE"})
_CLEARED = {"mode": None, "activated_at": None}
# Long enough for a background replan that was started to have run; only a
# test asserting that no replan happens ever waits this out.
_NO_REPLAN_WAIT_S = 0.3


class _FakeSystem:
    """Mimics the force-mode surface of BatterySystemManager."""

    def __init__(self) -> None:
        self.is_configured = True
        self.supported_force_modes = _SUPPORTED
        self.force_mode: str | None = None
        self.set_force_mode = MagicMock(side_effect=self._set)
        self.refresh_prices = MagicMock()
        self.replanned = threading.Event()
        # Each call is logged in order, so a test can see which came first.
        self.steps: list[str] = []
        self.reconcile_current_period = MagicMock(side_effect=self._reconcile)
        self.adjust_charging_power = MagicMock(
            side_effect=lambda: self.steps.append("adjust")
        )
        self.update_battery_schedule = MagicMock(side_effect=self._replan)
        self.schedule_write_pending = False

    def _reconcile(self, trigger: object) -> bool:
        self.steps.append(f"reconcile:{trigger}")
        return True

    def _replan(self, **_kwargs: object) -> bool:
        self.steps.append("replan")
        self.replanned.set()
        return True

    def _set(self, mode: str | None) -> None:
        if mode is not None and mode not in self.supported_force_modes:
            raise SystemConfigurationError(f"unsupported {mode}")
        self.force_mode = mode


@pytest.fixture()
def controller() -> Iterator[MagicMock]:
    ctrl = MagicMock()
    ctrl.startup_complete = True
    ctrl.system = _FakeSystem()
    store = {"force_mode": deepcopy(_CLEARED)}
    ctrl.settings_store.get_section.side_effect = lambda name: dict(store[name])
    ctrl.settings_store.save_section.side_effect = lambda name, data: store.update(
        {name: dict(data)}
    )
    ctrl.store = store
    sys.modules["app"].bess_controller = ctrl  # type: ignore[attr-defined]
    yield ctrl


class TestGetForceMode:
    def test_inactive_by_default(self, controller: MagicMock) -> None:
        resp = _client.get("/api/force-mode")
        assert resp.status_code == 200
        assert resp.json() == {
            "active": False,
            "mode": None,
            "activatedAt": None,
            "supportedModes": ["IDLE", "LOAD_SUPPORT", "SOLAR_STORAGE"],
        }

    def test_reports_active_mode_and_activation_time(
        self, controller: MagicMock
    ) -> None:
        controller.system.force_mode = "IDLE"
        controller.store["force_mode"] = {
            "mode": "IDLE",
            "activated_at": "2026-09-16T10:00:00+02:00",
        }
        body = _client.get("/api/force-mode").json()
        assert body["active"] is True
        assert body["mode"] == "IDLE"
        assert body["activatedAt"] == "2026-09-16T10:00:00+02:00"

    def test_unconfigured_returns_503(self, controller: MagicMock) -> None:
        controller.system.is_configured = False
        assert _client.get("/api/force-mode").status_code == 503

    def test_starting_up_returns_503(self, controller: MagicMock) -> None:
        controller.startup_complete = False
        assert _client.get("/api/force-mode").status_code == 503


class TestPutForceMode:
    def test_activates_persists_and_replans(self, controller: MagicMock) -> None:
        resp = _client.put("/api/force-mode", json={"mode": "LOAD_SUPPORT"})

        assert resp.status_code == 200
        body = resp.json()
        assert body["active"] is True
        assert body["mode"] == "LOAD_SUPPORT"
        assert body["activatedAt"] is not None
        assert controller.system.force_mode == "LOAD_SUPPORT"
        assert controller.store["force_mode"]["mode"] == "LOAD_SUPPORT"
        assert controller.store["force_mode"]["activated_at"] == body["activatedAt"]
        assert controller.system.replanned.wait(5)

    def test_replan_does_not_refetch_prices(self, controller: MagicMock) -> None:
        _client.put("/api/force-mode", json={"mode": "LOAD_SUPPORT"})

        assert controller.system.replanned.wait(5)
        controller.system.refresh_prices.assert_not_called()

    def test_resending_the_active_mode_keeps_its_start_and_does_not_replan(
        self, controller: MagicMock
    ) -> None:
        controller.system.force_mode = "IDLE"
        controller.store["force_mode"] = {
            "mode": "IDLE",
            "activated_at": "2026-09-16T10:00:00+02:00",
        }

        resp = _client.put("/api/force-mode", json={"mode": "IDLE"})

        assert resp.status_code == 200
        assert resp.json()["activatedAt"] == "2026-09-16T10:00:00+02:00"
        assert controller.store["force_mode"]["activated_at"] == (
            "2026-09-16T10:00:00+02:00"
        )
        assert not controller.system.replanned.wait(_NO_REPLAN_WAIT_S)

    def test_unsupported_mode_returns_400_and_changes_nothing(
        self, controller: MagicMock
    ) -> None:
        resp = _client.put("/api/force-mode", json={"mode": "BATTERY_EXPORT"})

        assert resp.status_code == 400
        assert controller.system.force_mode is None
        assert controller.store["force_mode"] == _CLEARED
        assert not controller.system.replanned.wait(_NO_REPLAN_WAIT_S)

    def test_malformed_body_returns_422(self, controller: MagicMock) -> None:
        assert _client.put("/api/force-mode", json={}).status_code == 422
        assert _client.put("/api/force-mode", json={"mode": 3}).status_code == 422

    def test_unconfigured_returns_503(self, controller: MagicMock) -> None:
        controller.system.is_configured = False
        resp = _client.put("/api/force-mode", json={"mode": "IDLE"})
        assert resp.status_code == 503


class TestChangeReachesTheInverterFirst:
    """A set or clear reconciles the current period before the replan, so it
    takes effect even when the replan cannot complete (#952 spec §6.7)."""

    @pytest.mark.parametrize("method", ["put", "delete"])
    def test_the_current_period_is_reconciled_before_the_replan(
        self, controller: MagicMock, method: str
    ) -> None:
        if method == "delete":
            controller.system.force_mode = "IDLE"
            controller.store["force_mode"] = {"mode": "IDLE", "activated_at": "t"}
            _client.delete("/api/force-mode")
        else:
            _client.put("/api/force-mode", json={"mode": "IDLE"})

        assert controller.system.replanned.wait(5)
        assert controller.system.steps == [
            f"reconcile:{ApplyTrigger.FORCE_MODE}",
            "adjust",
            "replan",
        ]

    def test_a_reconcile_that_raises_is_reported_and_the_replan_still_runs(
        self, controller: MagicMock
    ) -> None:
        controller.system.reconcile_current_period.side_effect = ConnectionError(
            "inverter unreachable"
        )
        tracker = controller.ha_controller.failure_tracker

        _client.put("/api/force-mode", json={"mode": "IDLE"})

        assert controller.system.replanned.wait(5)
        assert tracker.record_failure.call_args.kwargs["category"] == (
            FORCE_MODE_REBUILD_FAILURE
        )


class TestDeleteForceMode:
    def test_clears_persists_and_replans(self, controller: MagicMock) -> None:
        controller.system.force_mode = "IDLE"
        controller.store["force_mode"] = {
            "mode": "IDLE",
            "activated_at": "2026-09-16T10:00:00+02:00",
        }

        resp = _client.delete("/api/force-mode")

        assert resp.status_code == 200
        assert resp.json()["active"] is False
        assert resp.json()["activatedAt"] is None
        assert controller.system.force_mode is None
        assert controller.store["force_mode"] == _CLEARED
        assert controller.system.replanned.wait(5)

    def test_replan_does_not_refetch_prices(self, controller: MagicMock) -> None:
        controller.system.force_mode = "IDLE"
        controller.store["force_mode"] = {"mode": "IDLE", "activated_at": "t"}

        _client.delete("/api/force-mode")

        assert controller.system.replanned.wait(5)
        controller.system.refresh_prices.assert_not_called()

    def test_clearing_when_nothing_is_forced_does_not_replan(
        self, controller: MagicMock
    ) -> None:
        resp = _client.delete("/api/force-mode")

        assert resp.status_code == 200
        assert resp.json()["active"] is False
        assert not controller.system.replanned.wait(_NO_REPLAN_WAIT_S)

    def test_unconfigured_returns_503(self, controller: MagicMock) -> None:
        controller.system.is_configured = False
        assert _client.delete("/api/force-mode").status_code == 503


def _raise_unreachable(**_kwargs: object) -> bool:
    raise ConnectionError("inverter unreachable")


class TestReplanFailure:
    """The response has already said the change took; if the replan behind it
    fails, the inverter keeps the old command until the next quarterly run,
    so the dashboard must say so."""

    @pytest.mark.parametrize(
        "replan",
        [_raise_unreachable, lambda **_kwargs: False, "schedule-write-pending"],
        ids=["raises", "does-not-complete", "schedule-write-pending"],
    )
    def test_a_failed_replan_after_a_clear_reaches_the_dashboard(
        self, controller: MagicMock, replan: object
    ) -> None:
        controller.system.force_mode = "IDLE"
        controller.store["force_mode"] = {"mode": "IDLE", "activated_at": "t"}
        if replan == "schedule-write-pending":
            # The update completes, but its TOU / period-list write failed and
            # waits for the next cycle: the inverter keeps the old schedule.
            controller.system.schedule_write_pending = True
        else:
            controller.system.update_battery_schedule.side_effect = replan
        reported = threading.Event()
        tracker = controller.ha_controller.failure_tracker
        tracker.record_failure.side_effect = lambda **_kwargs: reported.set()

        _client.delete("/api/force-mode")

        assert reported.wait(5)
        assert (
            tracker.record_failure.call_args.kwargs["category"]
            == FORCE_MODE_REBUILD_FAILURE
        )
