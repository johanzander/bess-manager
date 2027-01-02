"""Tests for GET /api/best-start, answered from a real optimizer run."""

import math
import sys
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from api import router
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.bess import time_utils
from core.bess.battery_system_manager import BatterySystemManager
from core.bess.price_manager import MockSource
from core.bess.tests.conftest import MockHomeAssistantController

_test_app = FastAPI()
_test_app.include_router(router)
_client = TestClient(_test_app, raise_server_exceptions=False)

LOAD = {"energyKwh": 2, "durationMinutes": 120}


def _new_system() -> BatterySystemManager:
    day = [1.0 + math.sin(i / 7) + i / 200 for i in range(96)]
    bsm = BatterySystemManager(
        controller=MockHomeAssistantController(),  # type: ignore[arg-type]
        price_source=MockSource(day),
        addon_options={"inverter": {"platform": "growatt_server_min"}},
    )
    # Small, so that each test's optimization is quick.
    bsm.battery_settings.update(
        total_capacity=5.0, max_charge_power_kw=3.0, max_discharge_power_kw=3.0
    )
    bsm.price_manager.refresh_cache()
    return bsm


@pytest.fixture()
def system() -> BatterySystemManager:
    """A served system that has run one real optimization."""
    bsm = _new_system()
    assert bsm.update_battery_schedule()
    _serve(bsm)
    return bsm


def _serve(bsm: BatterySystemManager) -> None:
    controller = MagicMock()
    controller.system = bsm
    sys.modules["app"].bess_controller = controller  # type: ignore[attr-defined]


def test_answers_from_the_latest_plan(system: BatterySystemManager) -> None:
    now = time_utils.now()

    response = _client.get("/api/best-start", params=LOAD)

    assert response.status_code == 200
    body = response.json()
    start = datetime.fromisoformat(body["start"])
    end = datetime.fromisoformat(body["end"])
    assert start > now
    assert end - start == timedelta(hours=2)
    assert end <= datetime.fromisoformat(body["pricesKnownUntil"])
    assert body["addedCost"] <= body["addedCostIfStartedNow"]
    assert body["currency"] == system.home_settings.currency


def test_asking_leaves_the_plan_alone(system: BatterySystemManager) -> None:
    before = system.recent_optimizer_run

    first = _client.get("/api/best-start", params=LOAD).json()

    assert system.recent_optimizer_run == before
    assert _client.get("/api/best-start", params=LOAD).json() == first


def test_no_plan_yet_is_unavailable() -> None:
    _serve(_new_system())
    assert _client.get("/api/best-start", params=LOAD).status_code == 503


def test_the_evening_plan_for_tomorrow_starts_at_midnight(
    system: BatterySystemManager,
) -> None:
    assert system.update_battery_schedule(prepare_next_day=True)
    body = _client.get("/api/best-start", params=LOAD).json()
    start = datetime.fromisoformat(body["start"])
    assert start.date() == time_utils.today() + timedelta(days=1)


def test_an_old_plan_is_not_answered_from(system: BatterySystemManager) -> None:
    later = time_utils.now() + timedelta(hours=1)
    with patch.object(time_utils, "now", return_value=later):
        response = _client.get("/api/best-start", params=LOAD)
    assert response.status_code == 503


def test_impossible_deadline_is_rejected(system: BatterySystemManager) -> None:
    soon = (time_utils.now() + timedelta(hours=1)).isoformat()
    response = _client.get("/api/best-start", params={**LOAD, "latestEnd": soon})
    assert response.status_code == 400


@pytest.mark.parametrize(
    "bad",
    [
        {"energyKwh": 0},
        {"energyKwh": "nan"},
        {"durationMinutes": 0},
        {"durationMinutes": 1441},
        {"latestEnd": "2027-01-03T07:00:00"},
    ],
)
def test_malformed_question_is_rejected(
    system: BatterySystemManager, bad: dict
) -> None:
    response = _client.get("/api/best-start", params={**LOAD, **bad})
    assert response.status_code == 422
