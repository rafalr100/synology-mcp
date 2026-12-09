"""QuickConnect resolver with direct-DSM probing and relay fallback."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable

import httpx

GLOBAL_SERV_URL = "https://global.quickconnect.to/Serv.php"
_INFO_PARAMS = {
    "api": "SYNO.API.Info",
    "version": "1",
    "method": "query",
    "query": "SYNO.API.Auth",
}


def _https_url(host: str, port: int | str | None) -> str:
    host = (host or "").strip().rstrip("/")
    if not host:
        return ""
    if "://" in host:
        return host
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"https://{host}:{port or 5001}"


def _direct_candidates(info: dict, configured_url: str = "") -> list[str]:
    """Build ordered, deduplicated direct URLs from a get_server_info response."""
    server = info.get("server") or {}
    service = info.get("service") or {}
    external = server.get("external") or {}
    smartdns = info.get("smartdns") or {}
    https_port = service.get("https_port") or service.get("port") or 5001
    lan_port = service.get("port") or https_port

    candidates = [configured_url.rstrip("/")] if configured_url else []
    for host, port in (
        (service.get("https_ip"), https_port),
        (server.get("ddns"), https_port),
        (server.get("fqdn"), https_port),
        (external.get("ip"), service.get("ext_port") or https_port),
        (smartdns.get("host"), https_port),
        (smartdns.get("external"), https_port),
    ):
        candidates.append(_https_url(host, port))
    for interface in server.get("interface") or []:
        candidates.append(_https_url(interface.get("ip"), lan_port))

    return list(dict.fromkeys(url for url in candidates if url))


async def _probe_direct(
    url: str,
    timeout: httpx.Timeout,
    verify_ssl: bool,
) -> str | None:
    """Return a direct URL only when it answers like a DSM Web API endpoint."""
    try:
        async with httpx.AsyncClient(
            base_url=url,
            timeout=timeout,
            verify=verify_ssl,
        ) as client:
            response = await client.get("/webapi/entry.cgi", params=_INFO_PARAMS)
            response.raise_for_status()
            payload = response.json()
            if payload.get("success") and "SYNO.API.Auth" in (payload.get("data") or {}):
                return url
    except (httpx.HTTPError, ValueError, TypeError):
        pass
    return None


async def _first_direct_url(
    candidates: Iterable[str],
    timeout: httpx.Timeout,
    verify_ssl: bool,
) -> str | None:
    """Probe all candidates concurrently so unreachable LAN addresses cost one timeout."""
    candidates = list(candidates)
    if not candidates:
        return None
    results = await asyncio.gather(
        *(_probe_direct(url, timeout, verify_ssl) for url in candidates)
    )
    return next((url for url in results if url), None)


async def resolve_quickconnect(
    server_id: str,
    timeout: float = 15.0,
    direct_url: str = "",
    verify_ssl: bool = False,
    allow_direct: bool = True,
) -> str:
    """Resolve QuickConnect, preferring a working direct DSM URL over its relay."""
    timeouts = httpx.Timeout(timeout, connect=3.0, read=6.0)
    async with httpx.AsyncClient(timeout=timeouts) as client:
        info_resp = await client.post(
            GLOBAL_SERV_URL,
            json={
                "version": 1,
                "command": "get_server_info",
                "stop_when_error": False,
                "stop_when_success": False,
                "id": "dsm_portal_https",
                "serverID": server_id,
            },
        )
        info_resp.raise_for_status()
        info = info_resp.json()
        if info.get("errno", -1) != 0 and info.get("sites"):
            for site in info["sites"]:
                site_resp = await client.post(
                    f"https://{site}/Serv.php",
                    json={
                        "version": 1,
                        "command": "get_server_info",
                        "stop_when_error": False,
                        "stop_when_success": False,
                        "id": "dsm_portal_https",
                        "serverID": server_id,
                    },
                )
                site_resp.raise_for_status()
                site_info = site_resp.json()
                if site_info.get("errno", -1) == 0:
                    info = site_info
                    break
        if info.get("errno", -1) != 0:
            raise RuntimeError(
                f"QuickConnect get_server_info failed for '{server_id}' (errno={info.get('errno')})"
            )

        if allow_direct:
            direct = await _first_direct_url(
                _direct_candidates(info, direct_url), timeouts, verify_ssl
            )
            if direct:
                return direct

        control_host = (info.get("env") or {}).get("control_host") or "global.quickconnect.to"
        tunnel_resp = await client.post(
            f"https://{control_host}/Serv.php",
            json={
                "version": 1,
                "command": "request_tunnel",
                "stop_when_error": False,
                "stop_when_success": False,
                "id": "dsm_portal_https",
                "serverID": server_id,
            },
        )
        tunnel_resp.raise_for_status()
        tunnel = tunnel_resp.json()
        if tunnel.get("errno", -1) != 0:
            raise RuntimeError(
                f"QuickConnect request_tunnel failed for '{server_id}' (errno={tunnel.get('errno')})"
            )

        svc = tunnel.get("service") or {}
        relay_dn = svc.get("relay_dn")
        relay_port = svc.get("relay_port")
        if not relay_dn or not relay_port:
            raise RuntimeError(
                f"QuickConnect did not return a relay endpoint for '{server_id}'"
            )
        return f"https://{relay_dn}:{relay_port}"
