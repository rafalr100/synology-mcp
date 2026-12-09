"""Async client for the Synology DSM 7 Web API (multi-NAS + QuickConnect)."""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

import httpx

from . import cache, config, devices
from .quickconnect import resolve_quickconnect

# httpx logs full request URLs at INFO level, which would leak the password and
# session id into the server's stderr. Keep those loggers quiet.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

_sessions: dict[str, str] = {}
_clients: dict[str, httpx.AsyncClient] = {}
_resolved_urls: dict[str, str] = {}
SESSION_CACHE_TTL = float(os.getenv("SYNOLOGY_SESSION_CACHE_TTL", "1800"))


def _session_cache_name(nas_id: str) -> str:
    return cache.key_name("session", nas_id)


def _invalidate_session_cache(nas_id: str) -> None:
    cache.delete(_session_cache_name(nas_id))


def _read_cached_session(dev: devices.NasDevice) -> tuple[str, str] | None:
    payload = cache.read_json(_session_cache_name(dev.id), SESSION_CACHE_TTL)
    if payload is None:
        return None
    sid = payload.get("sid")
    relay_url = payload.get("relay_url")
    if isinstance(sid, str) and sid and isinstance(relay_url, str) and relay_url:
        return sid, relay_url
    return None


def _cache_session(dev: devices.NasDevice, sid: str, relay_url: str) -> None:
    cache.write_json(
        _session_cache_name(dev.id),
        {"relay_url": relay_url, "sid": sid},
        SESSION_CACHE_TTL,
    )


# Synology SYNO.API.Auth error codes -> human-readable hints.
_AUTH_ERRORS = {
    400: "no such account or incorrect password",
    401: "account disabled",
    402: "permission denied",
    403: "2FA (OTP) code required - run the bootstrap script to get a device token",
    404: "failed to authenticate 2FA code",
    406: "2FA enforced - a one-time OTP code is required to bootstrap",
    407: "blocked IP source",
    408: "expired password (cannot change)",
    409: "expired password",
    410: "password must be changed",
}


async def _resolve_base_url(dev: devices.NasDevice, force: bool = False) -> str:
    if not dev.quickconnect_id:
        if not dev.url:
            raise RuntimeError(f"NAS '{dev.id}' has neither url nor quickconnect_id configured")
        return dev.url
    if not force and dev.id in _resolved_urls:
        return _resolved_urls[dev.id]
    url = await resolve_quickconnect(
        dev.quickconnect_id,
        timeout=config.TIMEOUT,
        direct_url=dev.url,
        verify_ssl=dev.verify_ssl,
        allow_direct=not force,
    )
    _resolved_urls[dev.id] = url
    return url


async def _get_client(dev: devices.NasDevice, force_reconnect: bool = False) -> httpx.AsyncClient:
    if force_reconnect:
        old = _clients.pop(dev.id, None)
        if old is not None:
            await old.aclose()
        _resolved_urls.pop(dev.id, None)
        _sessions.pop(dev.id, None)
        _invalidate_session_cache(dev.id)

    client = _clients.get(dev.id)
    if client is None:
        base_url = await _resolve_base_url(dev, force=force_reconnect)
        client = httpx.AsyncClient(
            base_url=base_url,
            verify=dev.verify_ssl,
            timeout=config.TIMEOUT,
        )
        _clients[dev.id] = client
    return client


async def _login(dev: devices.NasDevice) -> str:
    password, client = await asyncio.gather(
        asyncio.to_thread(devices.resolve_password, dev),
        _get_client(dev),
    )
    params = {
        "api": "SYNO.API.Auth",
        "version": "6",
        "method": "login",
        "account": dev.user,
        "passwd": password,
        "session": config.SESSION_NAME,
        "format": "sid",
    }
    if dev.device_id:
        params["device_id"] = dev.device_id
        params["device_name"] = config.DEVICE_NAME
    elif dev.otp_code:
        params["otp_code"] = dev.otp_code

    r = await client.get("/webapi/entry.cgi", params=params)
    d = r.json()
    if not d.get("success"):
        code = d.get("error", {}).get("code", "?")
        hint = _AUTH_ERRORS.get(code, "unknown error")
        raise RuntimeError(f"Synology authentication failed on '{dev.id}' (code {code}: {hint})")
    return d["data"]["sid"]


async def bootstrap_device_token(otp_code: str) -> str:
    """Exchange a one-time OTP code for a persistent trusted-device token."""
    dev = devices.get_active_device()
    password = devices.resolve_password(dev)
    client = await _get_client(dev)
    r = await client.get(
        "/webapi/entry.cgi",
        params={
            "api": "SYNO.API.Auth",
            "version": "6",
            "method": "login",
            "account": dev.user,
            "passwd": password,
            "session": config.SESSION_NAME,
            "format": "sid",
            "otp_code": otp_code,
            "enable_device_token": "yes",
            "device_name": config.DEVICE_NAME,
        },
    )
    d = r.json()
    if not d.get("success"):
        code = d.get("error", {}).get("code", "?")
        hint = _AUTH_ERRORS.get(code, "unknown error")
        raise RuntimeError(f"Bootstrap failed on '{dev.id}' (code {code}: {hint})")
    did = d["data"].get("did")
    if not did:
        raise RuntimeError(f"No device token returned by DSM on '{dev.id}': {d['data']}")
    return did


async def _ensure_session(dev: devices.NasDevice) -> str:
    sid = _sessions.get(dev.id)
    if sid is not None:
        return sid

    cached = _read_cached_session(dev)
    if cached is not None:
        sid, relay_url = cached
        _resolved_urls[dev.id] = relay_url
        _sessions[dev.id] = sid
        return sid

    sid = await _login(dev)
    _sessions[dev.id] = sid
    client = await _get_client(dev)
    _cache_session(dev, sid, str(client.base_url).rstrip("/"))
    return sid


async def call(api: str, method: str, version: int = 1, **kwargs) -> dict:
    """Call a Synology API method on the active NAS.

    Re-authenticates once on session expiry (code 119) and re-resolves the
    QuickConnect relay once on transport errors.
    """
    dev = devices.get_active_device()
    params_base: dict[str, Any] = {
        "api": api,
        "method": method,
        "version": str(version),
    }
    params_base.update({k: v for k, v in kwargs.items() if v is not None})

    for attempt in range(2):
        try:
            sid = await _ensure_session(dev)
            params = {**params_base, "_sid": sid}
            client = await _get_client(dev)
            r = await client.get("/webapi/entry.cgi", params=params)
            d = r.json()

            # 119 = session timed out / invalid sid -> re-auth and retry once.
            if not d.get("success") and d.get("error", {}).get("code") == 119:
                _sessions.pop(dev.id, None)
                _invalidate_session_cache(dev.id)
                params["_sid"] = await _ensure_session(dev)
                r = await client.get("/webapi/entry.cgi", params=params)
                d = r.json()

            return d
        except httpx.TransportError:
            _sessions.pop(dev.id, None)
            _invalidate_session_cache(dev.id)
            if attempt == 0 and dev.quickconnect_id:
                await _get_client(dev, force_reconnect=True)
                continue
            raise

    raise RuntimeError(f"Synology API call failed on '{dev.id}'")


async def wait_for_task(api: str, taskid: str, max_wait: int = 60) -> dict:
    """Poll a long-running Synology task until it reports finished or times out."""
    for _ in range(max_wait * 2):
        result = await call(api, "status", taskid=taskid)
        if result.get("success") and result.get("data", {}).get("finished"):
            return result
        await asyncio.sleep(0.5)
    return {"success": False, "error": {"msg": "Task timed out"}}


async def close() -> None:
    """Close all shared HTTP clients (used by tests / scripts)."""
    for client in list(_clients.values()):
        await client.aclose()
    _clients.clear()
    _sessions.clear()
    _resolved_urls.clear()
