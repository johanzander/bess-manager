"""Which requests the add-on answers, with Home Assistant's reply faked."""

import base64
from unittest.mock import MagicMock

import access_control
import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient

_SIDEBAR = "172.30.32.2"
_HOME_ASSISTANT = "172.30.32.1"
_LAPTOP = "192.168.1.20"


@pytest.fixture(autouse=True)
def home_assistant(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run as the add-on, with one Home Assistant account: bess / secret."""
    monkeypatch.setenv("HASSIO_TOKEN", "supervisor-token")
    valid = "Basic " + base64.b64encode(b"bess:secret").decode()

    def _auth(url: str, headers: dict[str, str], timeout: int) -> MagicMock:
        assert headers["X-Supervisor-Token"] == "supervisor-token"
        return MagicMock(status_code=200 if headers["Authorization"] == valid else 401)

    monkeypatch.setattr(access_control.requests, "get", _auth)


def _client(address: str) -> TestClient:
    app = FastAPI()
    app.middleware("http")(access_control.require_home_assistant_user)

    @app.put("/api/force-mode")
    def force_mode() -> dict[str, bool]:
        return {"ok": True}

    return TestClient(app, client=(address, 50000))


def test_sidebar_requests_are_answered() -> None:
    assert _client(_SIDEBAR).put("/api/force-mode").status_code == 200


@pytest.mark.parametrize("address", [_LAPTOP, _HOME_ASSISTANT])
def test_direct_requests_need_a_home_assistant_account(address: str) -> None:
    client = _client(address)
    assert client.put("/api/force-mode").status_code == 401
    assert client.put("/api/force-mode", auth=("bess", "wrong")).status_code == 401
    assert client.put("/api/force-mode", auth=("bess", "secret")).status_code == 200


def test_a_request_cannot_claim_to_come_from_the_sidebar() -> None:
    headers = {"X-Forwarded-For": _SIDEBAR, "X-Ingress-Path": "/api/hassio_ingress/x"}
    response = _client(_LAPTOP).put("/api/force-mode", headers=headers)
    assert response.status_code == 401


def test_direct_requests_are_refused_when_home_assistant_cannot_be_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _down(*args: object, **kwargs: object) -> None:
        raise requests.ConnectionError

    monkeypatch.setattr(access_control.requests, "get", _down)
    response = _client(_LAPTOP).put("/api/force-mode", auth=("bess", "secret"))
    assert response.status_code == 503


def test_nothing_is_checked_outside_the_add_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("HASSIO_TOKEN")
    assert _client(_LAPTOP).put("/api/force-mode").status_code == 200
