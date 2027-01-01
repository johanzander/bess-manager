"""Decides which requests the add-on answers."""

import json
import os
import ssl
from collections.abc import Awaitable, Callable

import requests
import websocket
from fastapi import Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from loguru import logger

# Fixed address the Supervisor proxies sidebar (ingress) traffic from:
# https://developers.home-assistant.io/docs/apps/presentation/#ingress
INGRESS_CLIENT = "172.30.32.2"
SUPERVISOR_CORE_INFO_URL = "http://supervisor/core/info"


def _is_administrator(access_token: str, supervisor_token: str) -> bool:
    """Ask Home Assistant whether the access token belongs to an administrator.

    Asks Home Assistant directly: the Supervisor's proxy to it only accepts the
    add-on's own token.
    """
    info = requests.get(
        SUPERVISOR_CORE_INFO_URL,
        headers={"Authorization": f"Bearer {supervisor_token}"},
        timeout=10,
    )
    info.raise_for_status()
    core = info.json()["data"]
    scheme = "wss" if core["ssl"] else "ws"
    ws = websocket.create_connection(
        f"{scheme}://homeassistant:{core['port']}/api/websocket",
        # The certificate is issued for the public name, not this internal one
        sslopt={"cert_reqs": ssl.CERT_NONE, "check_hostname": False},
        timeout=10,
    )
    try:
        ws.recv()  # auth_required
        ws.send(json.dumps({"type": "auth", "access_token": access_token}))
        if json.loads(ws.recv())["type"] != "auth_ok":
            return False
        ws.send(json.dumps({"id": 1, "type": "auth/current_user"}))
        user = json.loads(ws.recv())["result"]
        return user["is_admin"] is True
    finally:
        ws.close()


async def require_home_assistant_access(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Answer sidebar requests, and others only with an administrator's token.

    Home Assistant has already signed in sidebar users. Outside the add-on
    (development, CI) there is no Supervisor to ask, so nothing is checked.
    """
    supervisor_token = os.getenv("HASSIO_TOKEN")
    if not supervisor_token:
        return await call_next(request)
    if request.client is not None and request.client.host == INGRESS_CLIENT:
        return await call_next(request)

    scheme, _, access_token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() == "bearer" and access_token:
        try:
            allowed = await run_in_threadpool(
                _is_administrator, access_token.strip(), supervisor_token
            )
        except (requests.RequestException, websocket.WebSocketException, OSError) as e:
            logger.error(f"Could not check an access token with Home Assistant: {e}")
            return JSONResponse(
                status_code=503,
                content={"detail": "Could not check the token with Home Assistant."},
            )
        if allowed:
            return await call_next(request)

    return JSONResponse(
        status_code=401,
        content={
            "detail": (
                "Open BESS Manager from the Home Assistant sidebar, or send the "
                "access token of a Home Assistant administrator."
            )
        },
    )
