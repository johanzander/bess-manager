"""Decides which requests the add-on answers."""

import os
from collections.abc import Awaitable, Callable

import requests
from fastapi import Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from loguru import logger

# Fixed address the Supervisor proxies sidebar (ingress) traffic from:
# https://developers.home-assistant.io/docs/apps/presentation/#ingress
INGRESS_CLIENT = "172.30.32.2"
SUPERVISOR_AUTH_URL = "http://supervisor/auth"


def _is_home_assistant_user(authorization: str, supervisor_token: str) -> bool:
    """Ask Home Assistant whether the HTTP Basic credentials are valid."""
    response = requests.get(
        SUPERVISOR_AUTH_URL,
        headers={
            "Authorization": authorization,
            "X-Supervisor-Token": supervisor_token,
        },
        timeout=10,
    )
    return response.status_code == 200


async def require_home_assistant_user(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Answer sidebar requests, and others only with a Home Assistant account.

    Home Assistant has already signed in sidebar users. Outside the add-on
    (development, CI) there is no Supervisor to ask, so nothing is checked.
    """
    supervisor_token = os.getenv("HASSIO_TOKEN")
    if not supervisor_token:
        return await call_next(request)
    if request.client is not None and request.client.host == INGRESS_CLIENT:
        return await call_next(request)

    authorization = request.headers.get("Authorization", "")
    if authorization.lower().startswith("basic "):
        try:
            allowed = await run_in_threadpool(
                _is_home_assistant_user, authorization, supervisor_token
            )
        except requests.RequestException as e:
            logger.error(f"Could not check a sign-in with Home Assistant: {e}")
            return JSONResponse(
                status_code=503,
                content={"detail": "Could not check the sign-in with Home Assistant."},
            )
        if allowed:
            return await call_next(request)

    # No WWW-Authenticate header: a browser would answer it with a sign-in
    # prompt and then attach the credentials to later requests by itself.
    return JSONResponse(
        status_code=401,
        content={
            "detail": (
                "Open BESS Manager from the Home Assistant sidebar, or send a "
                "Home Assistant username and password (HTTP Basic)."
            )
        },
    )
