"""Yandex Metrika API client with automatic OAuth token refresh.

Stores active ``access_token``, ``refresh_token`` and ``expires_at`` in a JSON state
file (default ``/home/mironoouv/logs/yandex-metrika-tokens.json``) and keeps ``.env``
in sync so backend restarts never revert to an expired token.

When a Metrika API request returns 401/403, ``metrika_get`` automatically exchanges
the ``refresh_token`` for a new token pair and retries the request once.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

import httpx

from apps.api.app.config import get_settings

log = logging.getLogger("metrika")

STATE_PATH = Path(os.environ.get("VOIDRP_METRIKA_STATE", "/home/mironoouv/logs/yandex-metrika-tokens.json"))
ENV_PATH = Path(os.environ.get("VOIDRP_BACKEND_ENV", "/home/mironoouv/minecraft/minecraft_backend/.env"))
OAUTH_TOKEN_URL = "https://oauth.yandex.ru/token"
METRIKA_STAT_URL = "https://api-metrika.yandex.net/stat/v1/data"

_refresh_lock: asyncio.Lock | None = None


def _get_lock() -> asyncio.Lock:
    global _refresh_lock
    if _refresh_lock is None:
        _refresh_lock = asyncio.Lock()
    return _refresh_lock


def load_token_state() -> dict[str, Any]:
    if STATE_PATH.is_file():
        try:
            data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:  # noqa: BLE001
            pass
    return {}


def _update_env_file(access_token: str, refresh_token: str) -> None:
    if not ENV_PATH.is_file():
        return
    try:
        content = ENV_PATH.read_text(encoding="utf-8")
        pairs = {"YANDEX_METRIKA_TOKEN": access_token}
        if refresh_token:
            pairs["YANDEX_METRIKA_REFRESH_TOKEN"] = refresh_token
        for key, val in pairs.items():
            if re.search(rf"^{key}=", content, re.M):
                content = re.sub(rf"^{key}=.*$", f"{key}={val}", content, flags=re.M)
            else:
                content = content.rstrip("\n") + f"\n{key}={val}\n"
        ENV_PATH.write_text(content, encoding="utf-8")
    except OSError as exc:
        log.warning("Could not update %s: %s", ENV_PATH, exc)


def save_token_state(access_token: str, refresh_token: str, expires_in: int | float | None) -> dict[str, Any]:
    now = time.time()
    state = load_token_state()
    state["access_token"] = access_token
    if refresh_token:
        state["refresh_token"] = refresh_token
    if expires_in:
        state["expires_at"] = now + float(expires_in)
    state["updated_at"] = now

    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_PATH)

    _update_env_file(access_token, state.get("refresh_token", ""))
    try:
        get_settings.cache_clear()
    except AttributeError:
        pass
    return state


def get_credentials() -> tuple[str, str, str, str, str]:
    """Return ``(access_token, refresh_token, client_id, client_secret, counter_id)``."""
    settings = get_settings()
    state = load_token_state()
    access = state.get("access_token") or settings.yandex_metrika_token or ""
    refresh = state.get("refresh_token") or settings.yandex_metrika_refresh_token or ""
    client_id = settings.yandex_metrika_client_id or ""
    client_secret = settings.yandex_metrika_client_secret or ""
    counter_id = settings.yandex_metrika_counter_id or ""
    return access, refresh, client_id, client_secret, counter_id


async def refresh_access_token_async(failed_token: str | None = None) -> str | None:
    """Exchange ``refresh_token`` for a new access/refresh token pair.

    Returns the new ``access_token`` or ``None`` if refresh is not configured or failed.
    """
    async with _get_lock():
        current_access, refresh, client_id, client_secret, _ = get_credentials()
        # Another coroutine may have already refreshed the token while we waited for the lock.
        if failed_token and current_access and current_access != failed_token:
            return current_access
        if not refresh or not client_id or not client_secret:
            return None

        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(
                OAUTH_TOKEN_URL,
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh,
                    "client_id": client_id,
                    "client_secret": client_secret,
                },
            )
        if resp.status_code != 200:
            log.error("Yandex OAuth refresh failed (%s): %s", resp.status_code, resp.text[:300])
            return None

        payload = resp.json()
        new_access = payload.get("access_token")
        if not new_access:
            return None
        new_refresh = payload.get("refresh_token") or refresh
        expires_in = payload.get("expires_in")
        save_token_state(new_access, new_refresh, expires_in)
        log.info("Yandex Metrika OAuth token refreshed successfully")
        return new_access


def refresh_access_token_sync() -> tuple[bool, str]:
    """Synchronous refresh for CLI/cron workers. Returns ``(ok, detail)``."""
    _, refresh, client_id, client_secret, _ = get_credentials()
    if not refresh:
        return False, "YANDEX_METRIKA_REFRESH_TOKEN is not set"
    if not client_id or not client_secret:
        return False, "YANDEX_METRIKA_CLIENT_ID / CLIENT_SECRET is not set"

    resp = httpx.post(
        OAUTH_TOKEN_URL,
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh,
            "client_id": client_id,
            "client_secret": client_secret,
        },
        timeout=15,
    )
    if resp.status_code != 200:
        return False, f"HTTP {resp.status_code}: {resp.text[:300]}"

    payload = resp.json()
    new_access = payload.get("access_token")
    if not new_access:
        return False, "No access_token in OAuth response"
    new_refresh = payload.get("refresh_token") or refresh
    save_token_state(new_access, new_refresh, payload.get("expires_in"))
    return True, "refreshed"


async def metrika_get(client: httpx.AsyncClient, params: dict[str, Any]) -> httpx.Response:
    """Execute a Metrika ``stat/v1/data`` GET request, refreshing token once on 401/403."""
    token, _, _, _, counter_id = get_credentials()
    query = {"ids": counter_id, **params}
    resp = await client.get(
        METRIKA_STAT_URL,
        params=query,
        headers={"Authorization": f"OAuth {token}"},
    )
    if resp.status_code in (401, 403):
        new_token = await refresh_access_token_async(failed_token=token)
        if new_token:
            resp = await client.get(
                METRIKA_STAT_URL,
                params=query,
                headers={"Authorization": f"OAuth {new_token}"},
            )
    return resp
