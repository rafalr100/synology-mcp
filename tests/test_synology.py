"""Unit tests for the client and tools against a mocked, multi-NAS DSM API."""

import json
import stat
import threading
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import pytest_asyncio

from synology_mcp import api, cache, devices, quickconnect
from synology_mcp.app import check, ttl_cache

TEST_NAS_ID = "test-nas"


def _params(request: httpx.Request) -> dict:
    query = parse_qs(urlparse(str(request.url)).query)
    return {key: value[0] for key, value in query.items()}


def _ok(data: dict) -> httpx.Response:
    return httpx.Response(200, json={"success": True, "data": data})


def _err(code: int) -> httpx.Response:
    return httpx.Response(200, json={"success": False, "error": {"code": code}})


@pytest_asyncio.fixture(autouse=True)
async def reset_session(tmp_path, monkeypatch):
    monkeypatch.setenv("SYNOLOGY_CACHE_DIR", str(tmp_path))
    await api.close()
    devices._devices = {
        TEST_NAS_ID: devices.NasDevice(
            id=TEST_NAS_ID,
            label="Test NAS",
            user="test-user",
            url="http://nas:5000",
            password="test-password",
        )
    }
    devices._active_id = TEST_NAS_ID
    devices._loaded = True
    devices._secret_cache = {}
    yield
    await api.close()


def install_handler(handler):
    api._clients[TEST_NAS_ID] = httpx.AsyncClient(
        base_url="http://nas:5000", transport=httpx.MockTransport(handler)
    )


# check()


def test_check_returns_data():
    assert check({"success": True, "data": {"x": 1}}) == {"x": 1}


def test_check_friendly_permission_error():
    with pytest.raises(RuntimeError, match="permission"):
        check({"success": False, "error": {"code": 105}})


def test_check_unknown_code_still_raises():
    with pytest.raises(RuntimeError, match="code 4242"):
        check({"success": False, "error": {"code": 4242}})


# login / call / re-auth


async def test_login_and_call():
    def handler(request):
        params = _params(request)
        if params["api"] == "SYNO.API.Auth" and params["method"] == "login":
            return _ok({"sid": "SID123"})
        if params["api"] == "SYNO.DSM.Info":
            assert params["_sid"] == "SID123"
            return _ok({"model": "DS999", "version_string": "DSM 7.x"})
        return _err(102)

    install_handler(handler)
    result = await api.call("SYNO.DSM.Info", "getinfo", version=2)
    assert result["success"] and result["data"]["model"] == "DS999"


async def test_reauth_on_expired_session():
    state = {"logins": 0, "first": True}

    def handler(request):
        params = _params(request)
        if params["api"] == "SYNO.API.Auth" and params["method"] == "login":
            state["logins"] += 1
            return _ok({"sid": f"SID{state['logins']}"})
        if state["first"]:
            state["first"] = False
            return _err(119)
        assert params["_sid"] == "SID2"
        return _ok({"ok": True})

    install_handler(handler)
    result = await api.call("SYNO.Core.System", "info", version=1)
    assert result["success"] is True
    assert state["logins"] == 2
    cached = cache.read_json(api._session_cache_name(TEST_NAS_ID), api.SESSION_CACHE_TTL)
    assert cached["sid"] == "SID2"


async def test_session_cache_survives_ram_reset():
    state = {"logins": 0}

    def handler(request):
        params = _params(request)
        if params["api"] == "SYNO.API.Auth" and params["method"] == "login":
            state["logins"] += 1
            return _ok({"sid": "CACHED-SID"})
        assert params["_sid"] == "CACHED-SID"
        return _ok({"ok": True})

    install_handler(handler)
    await api.call("SYNO.DSM.Info", "getinfo", version=2)
    await api.close()

    install_handler(handler)
    result = await api.call("SYNO.DSM.Info", "getinfo", version=2)
    assert result["success"] is True
    assert state["logins"] == 1


async def test_transport_error_invalidates_cached_session():
    dev = devices.get_active_device()
    api._cache_session(dev, "STALE-SID", dev.url)

    def handler(request):
        raise httpx.ConnectError("unreachable", request=request)

    install_handler(handler)
    with pytest.raises(httpx.ConnectError):
        await api.call("SYNO.DSM.Info", "getinfo", version=2)
    assert not (cache._cache_dir() / api._session_cache_name(TEST_NAS_ID)).exists()


async def test_login_resolves_password_and_client_in_parallel(monkeypatch):
    client_started = threading.Event()

    def resolve_password(_dev):
        assert client_started.wait(timeout=1), "client resolution did not start in parallel"
        return "test-password"

    def handler(request):
        return _ok({"sid": "PARALLEL-SID"})

    client = httpx.AsyncClient(
        base_url="http://nas:5000", transport=httpx.MockTransport(handler)
    )

    async def get_client(_dev):
        client_started.set()
        return client

    monkeypatch.setattr(devices, "resolve_password", resolve_password)
    monkeypatch.setattr(api, "_get_client", get_client)
    try:
        assert await api._login(devices.get_active_device()) == "PARALLEL-SID"
    finally:
        await client.aclose()


# inventory cache


def test_inventory_cache_excludes_password_and_is_private():
    dev = devices.get_active_device()
    devices._cache_vault_devices("test-agent", [dev])
    name = devices._inventory_cache_name("test-agent")
    path = cache._cache_dir() / name
    assert "test-password" not in path.read_text()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    restored = devices._cached_vault_devices("test-agent")
    assert restored[0].id == TEST_NAS_ID
    assert restored[0].password == ""


# QuickConnect direct URLs and relay fallback


def _install_quickconnect_mock(monkeypatch, direct_works: bool) -> tuple[list[str], list]:
    commands = []
    clients = []
    original_client = httpx.AsyncClient

    def handler(request):
        if request.url.host == "direct.test":
            if direct_works:
                return _ok({"SYNO.API.Auth": {}})
            return httpx.Response(404)
        command = json.loads(request.content)["command"]
        commands.append(command)
        if command == "get_server_info":
            return httpx.Response(
                200,
                json={
                    "errno": 0,
                    "env": {"control_host": "global.quickconnect.to"},
                    "server": {"ddns": "direct.test"},
                    "service": {"https_port": 5001},
                },
            )
        if command == "request_tunnel":
            return httpx.Response(
                200,
                json={
                    "errno": 0,
                    "service": {"relay_dn": "relay.test", "relay_port": 443},
                },
            )
        raise AssertionError(f"unexpected QuickConnect command: {command}")

    def client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        client = original_client(*args, **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(quickconnect.httpx, "AsyncClient", client_factory)
    return commands, clients


async def test_quickconnect_prefers_direct_url(monkeypatch):
    commands, clients = _install_quickconnect_mock(monkeypatch, direct_works=True)
    url = await quickconnect.resolve_quickconnect("test-id")
    assert url == "https://direct.test:5001"
    assert commands == ["get_server_info"]
    assert clients[0].timeout.connect == 3.0
    assert clients[0].timeout.read == 6.0


async def test_quickconnect_falls_back_to_relay(monkeypatch):
    commands, _clients = _install_quickconnect_mock(monkeypatch, direct_works=False)
    url = await quickconnect.resolve_quickconnect("test-id")
    assert url == "https://relay.test:443"
    assert commands == ["get_server_info", "request_tunnel"]


# ttl_cache


async def test_ttl_cache_caches_within_window():
    calls = {"n": 0}

    @ttl_cache(60)
    async def cached_function():
        calls["n"] += 1
        return calls["n"]

    assert await cached_function() == 1
    assert await cached_function() == 1
    assert calls["n"] == 1


# a tool end-to-end (formatting)


async def test_get_system_info_formats_fields():
    from synology_mcp.tools import monitoring

    def handler(request):
        params = _params(request)
        if params["api"] == "SYNO.API.Auth":
            return _ok({"sid": "S"})
        if params["api"] == "SYNO.DSM.Info":
            return _ok(
                {
                    "model": "DS423+",
                    "version_string": "DSM 7.3.2",
                    "uptime": 90061,
                    "ram": 10240,
                    "temperature": 47,
                }
            )
        if params["api"] == "SYNO.Core.Network":
            return _ok({"server_name": "nas-test"})
        return _err(102)

    install_handler(handler)
    output = json.loads(await monitoring.get_system_info())
    assert output["model"] == "DS423+"
    assert output["hostname"] == "nas-test"
    assert output["uptime"] == "1d 1h 1m"
    assert output["temperature_c"] == 47
