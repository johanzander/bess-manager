"""Which requests the add-on answers, with Home Assistant's replies faked."""

import json
from unittest.mock import MagicMock

import access_control
import pytest
import requests
import websocket
from fastapi import FastAPI
from fastapi.testclient import TestClient

_SIDEBAR = "172.30.32.2"
_HOME_ASSISTANT = "172.30.32.1"
_LAPTOP = "192.168.1.20"
_IS_ADMIN = {"admin-token": True, "user-token": False}


class _FakeCore:
    """Home Assistant's websocket: knows the tokens in _IS_ADMIN."""

    def __init__(self) -> None:
        self._replies: list[dict[str, object]] = [{"type": "auth_required"}]
        self._is_admin = False

    def send(self, message: str) -> None:
        request = json.loads(message)
        if request["type"] == "auth":
            known = request["access_token"] in _IS_ADMIN
            self._is_admin = _IS_ADMIN.get(request["access_token"], False)
            self._replies.append({"type": "auth_ok" if known else "auth_invalid"})
        elif request["type"] == "auth/current_user":
            self._replies.append({"result": {"is_admin": self._is_admin}})

    def recv(self) -> str:
        return json.dumps(self._replies.pop(0))

    def close(self) -> None:
        pass


@pytest.fixture(autouse=True)
def home_assistant(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Run as the add-on. Returns the websocket URLs that were opened."""
    opened: list[str] = []

    def _core_info(url: str, headers: dict[str, str], timeout: int) -> MagicMock:
        assert url == "http://supervisor/core/info"
        assert headers == {"Authorization": "Bearer supervisor-token"}
        return MagicMock(json=lambda: {"data": {"port": 8124, "ssl": True}})

    def _connect(url: str, **kwargs: object) -> _FakeCore:
        opened.append(url)
        return _FakeCore()

    monkeypatch.setenv("HASSIO_TOKEN", "supervisor-token")
    monkeypatch.setattr(access_control.requests, "get", _core_info)
    monkeypatch.setattr(access_control.websocket, "create_connection", _connect)
    return opened


def _force_mode_status(address: str, headers: dict[str, str] | None = None) -> int:
    app = FastAPI()
    app.middleware("http")(access_control.require_home_assistant_access)

    @app.put("/api/force-mode")
    def force_mode() -> dict[str, bool]:
        return {"ok": True}

    client = TestClient(app, client=(address, 50000))
    return client.put("/api/force-mode", headers=headers).status_code


def test_sidebar_requests_are_answered() -> None:
    assert _force_mode_status(_SIDEBAR) == 200


@pytest.mark.parametrize("address", [_LAPTOP, _HOME_ASSISTANT])
@pytest.mark.parametrize(
    ("authorization", "status"),
    [
        ("", 401),
        ("Bearer ", 401),
        ("Bearer unknown-token", 401),
        ("Bearer user-token", 401),
        ("Basic YmVzczpzZWNyZXQ=", 401),
        ("Bearer admin-token", 200),
    ],
)
def test_other_requests_need_an_administrators_token(
    address: str, authorization: str, status: int
) -> None:
    assert _force_mode_status(address, {"Authorization": authorization}) == status


def test_home_assistant_is_asked_on_the_port_it_uses(
    home_assistant: list[str],
) -> None:
    _force_mode_status(_HOME_ASSISTANT, {"Authorization": "Bearer admin-token"})
    assert home_assistant == ["wss://homeassistant:8124/api/websocket"]


def test_a_request_cannot_claim_to_come_from_the_sidebar() -> None:
    headers = {"X-Forwarded-For": _SIDEBAR, "X-Ingress-Path": "/api/hassio_ingress/x"}
    assert _force_mode_status(_LAPTOP, headers) == 401


@pytest.mark.parametrize(
    ("module", "function", "error"),
    [
        (access_control.requests, "get", requests.ConnectionError()),
        (access_control.websocket, "create_connection", ConnectionRefusedError()),
        (
            access_control.websocket,
            "create_connection",
            websocket.WebSocketTimeoutException(),
        ),
    ],
)
def test_requests_are_refused_when_home_assistant_cannot_be_asked(
    monkeypatch: pytest.MonkeyPatch, module: object, function: str, error: Exception
) -> None:
    monkeypatch.setattr(module, function, MagicMock(side_effect=error))
    headers = {"Authorization": "Bearer admin-token"}
    assert _force_mode_status(_HOME_ASSISTANT, headers) == 503


def test_nothing_is_checked_outside_the_add_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("HASSIO_TOKEN")
    assert _force_mode_status(_LAPTOP) == 200
