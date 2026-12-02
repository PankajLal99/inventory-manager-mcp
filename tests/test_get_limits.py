import asyncio
import json
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import jwt
import pytest

from dataclasses import replace

from inventory_mcp.config import Settings
from inventory_mcp.server import pos_date_window
from inventory_mcp.upstream import GetLimiter, InventoryClient, UpstreamError


async def test_get_limiter_enforces_spacing_and_concurrency():
    limiter = GetLimiter()
    starts = []
    active = 0
    maximum_active = 0

    async def get():
        nonlocal active, maximum_active
        async with limiter.slot():
            starts.append(time.monotonic())
            active += 1
            maximum_active = max(maximum_active, active)
            await asyncio.sleep(0.6)
            active -= 1

    await asyncio.gather(*(get() for _ in range(4)))
    assert maximum_active == 2
    assert all(later - earlier >= 0.24 for earlier, later in zip(starts, starts[1:]))


async def test_get_queue_is_bounded_and_releases_cancelled_requests():
    limiter = GetLimiter()
    blocked = asyncio.Event()

    async def get():
        async with limiter.slot():
            await blocked.wait()

    tasks = [asyncio.create_task(get()) for _ in range(20)]
    await asyncio.sleep(0.05)
    with pytest.raises(UpstreamError, match="queue is full"):
        async with limiter.slot():
            pass
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    assert limiter._pending == 0
    async with limiter.slot():
        pass


async def test_get_queue_timeout_is_explicit():
    limiter = GetLimiter()
    limiter.QUEUE_TIMEOUT = 0.01
    async with limiter.slot():
        async with limiter.slot():
            with pytest.raises(UpstreamError, match="queue timed out"):
                async with limiter.slot():
                    pass
    assert limiter._pending == 0


async def test_streaming_get_rejects_responses_over_two_mib(tmp_path):
    settings = Settings(
        tenant_id="test", context_secret="x" * 32, issuer="test", audience="test",
        inventory_url="http://localhost:8765/api/v1", inventory_token="test",
        salary_token="", state_db=str(tmp_path / "state.sqlite3"),
    )
    max_bytes = InventoryClient.MAX_GET_RESPONSE_BYTES
    payloads = [json.dumps("x" * (max_bytes - 2)).encode(), json.dumps("x" * (max_bytes - 1)).encode()]

    def handler(request):
        return httpx.Response(200, content=payloads.pop(0))

    client = InventoryClient(settings, httpx.MockTransport(handler))
    result = await client.request("GET", "products/")
    assert len(result) == max_bytes - 2
    with pytest.raises(UpstreamError, match="exceeds 2 MiB"):
        await client.request("GET", "products/")


async def test_get_rejects_compressed_responses(tmp_path):
    settings = Settings(
        tenant_id="test", context_secret="x" * 32, issuer="test", audience="test",
        inventory_url="http://localhost:8765/api/v1", inventory_token="test",
        salary_token="", state_db=str(tmp_path / "state.sqlite3"),
    )
    client = InventoryClient(settings, httpx.MockTransport(
        lambda request: httpx.Response(200, headers={"Content-Encoding": "gzip"}, content=b"")
    ))
    with pytest.raises(UpstreamError, match="unsupported compression"):
        await client.request("GET", "products/")


def test_pos_window_limits_and_defaults():
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    assert pos_date_window(None, None) == (today - timedelta(days=30), today)
    assert pos_date_window(date(2026, 1, 1), date(2026, 1, 31)) == (date(2026, 1, 1), date(2026, 1, 31))
    assert pos_date_window(date(2026, 1, 1), None) == (date(2026, 1, 1), date(2026, 1, 31))
    assert pos_date_window(None, date(2026, 1, 31)) == (date(2026, 1, 1), date(2026, 1, 31))
    with pytest.raises(ValueError, match="at most 31 days"):
        pos_date_window(date(2026, 1, 1), date(2026, 2, 1))
    with pytest.raises(ValueError, match="ordered"):
        pos_date_window(date(2026, 2, 1), date(2026, 1, 1))


@pytest.fixture
def service_settings(tmp_path):
    return Settings(
        tenant_id="test", context_secret="x" * 32, issuer="test", audience="test",
        inventory_url="http://localhost:8765/api/v1", inventory_token="", salary_token="",
        state_db=str(tmp_path / "state.sqlite3"), service_username="service",
        service_password="service-password",
    )


def access_token(expiry):
    return jwt.encode({"exp": expiry}, "test-secret-key-" + "x" * 32, algorithm="HS256")


async def test_service_account_login_refresh_and_salary_access(service_settings):
    calls = []
    access1 = access_token(int(time.time()) + 3600)
    access2 = access_token(int(time.time()) + 7200)

    def handle(request):
        calls.append(request)
        if request.url.path.endswith("/auth/login/"):
            assert json.loads(request.content) == {"username": "service", "password": "service-password"}
            return httpx.Response(200, json={"access": access1, "refresh": "refresh-1"})
        if request.url.path.endswith("/auth/refresh/"):
            assert json.loads(request.content) == {"refresh": "refresh-1"}
            return httpx.Response(200, json={"access": access2, "refresh": "refresh-2"})
        return httpx.Response(200, json={"token": request.headers["authorization"]})

    client = InventoryClient(service_settings, httpx.MockTransport(handle))
    first, second = await asyncio.gather(
        client.request("GET", "products/"),
        client.request("GET", "salary-book/employees/1/attendance/", salary=True),
    )
    assert first["token"] == second["token"] == "Bearer " + access1
    assert len([r for r in calls if r.url.path.endswith("/auth/login/")]) == 1
    client._access_expiry = time.time()
    assert (await client.request("GET", "products/"))["token"] == "Bearer " + access2
    assert client._refresh_token == "refresh-2"


async def test_service_account_expired_refresh_reauthenticates(service_settings):
    calls = []
    token = access_token(int(time.time()) + 3600)

    def handle(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/auth/refresh/"):
            return httpx.Response(401)
        if request.url.path.endswith("/auth/login/"):
            return httpx.Response(200, json={"access": token, "refresh": "new-refresh"})
        return httpx.Response(200, json={})

    client = InventoryClient(service_settings, httpx.MockTransport(handle))
    client._refresh_token = "expired"
    await client.request("GET", "products/")
    assert calls == ["/api/v1/auth/refresh/", "/api/v1/auth/login/", "/api/v1/products/"]


async def test_refresh_server_failure_does_not_fall_back_to_login(service_settings):
    calls = []

    def handle(request):
        calls.append(request.url.path)
        return httpx.Response(503)

    client = InventoryClient(service_settings, httpx.MockTransport(handle))
    client._refresh_token = "refresh"
    with pytest.raises(UpstreamError, match="HTTP 503"):
        await client.request("GET", "products/")
    assert calls == ["/api/v1/auth/refresh/"]


@pytest.mark.parametrize("response", [
    httpx.Response(503),
    httpx.Response(200, json={"access": "invalid", "refresh": "token"}),
    httpx.Response(200, json={"access": access_token(int(time.time()) + 3600)}),
])
async def test_service_account_failures_are_explicit_and_never_execute_write(service_settings, response):
    calls = []

    def handle(request):
        calls.append(request.url.path)
        return response

    client = InventoryClient(service_settings, httpx.MockTransport(handle))
    with pytest.raises(UpstreamError):
        await client.request("POST", "credit/carts/", body={})
    assert calls == ["/api/v1/auth/login/"]


async def test_service_account_does_not_retry_writes(service_settings):
    calls = []

    def handle(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/auth/login/"):
            return httpx.Response(200, json={"access": access_token(int(time.time()) + 3600), "refresh": "r"})
        return httpx.Response(401)

    client = InventoryClient(service_settings, httpx.MockTransport(handle))
    with pytest.raises(UpstreamError, match="HTTP 401"):
        await client.request("POST", "credit/carts/", body={})
    assert calls == ["/api/v1/auth/login/", "/api/v1/credit/carts/"]


async def test_explicit_salary_token_overrides_service_account(service_settings):
    def handle(request):
        assert request.headers["authorization"] == "Bearer salary"
        return httpx.Response(200, json={})

    client = InventoryClient(replace(service_settings, salary_token="salary"), httpx.MockTransport(handle))
    assert await client.request("GET", "salary-book/employees/1/attendance/", salary=True) == {}


def test_service_auth_configuration_is_exclusive(monkeypatch, tmp_path):
    values = {
        "MCP_TENANT_ID": "test", "MCP_CONTEXT_SECRET": "x" * 32,
        "MCP_CONTEXT_ISSUER": "test", "MCP_CONTEXT_AUDIENCE": "test",
        "INVENTORY_BASE_URL": "https://example.test/api/v1", "MCP_STATE_DB": str(tmp_path / "state"),
        "INVENTORY_SERVICE_USERNAME": "service", "INVENTORY_SERVICE_PASSWORD": "private-password",
        "INVENTORY_TOKEN": "", "INVENTORY_MCP_SERVICE_KEY": "", "SALARY_TOKEN": "",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    settings = Settings.from_env()
    assert settings.service_username == "service"
    assert "private-password" not in repr(settings)
    monkeypatch.setenv("INVENTORY_TOKEN", "token")
    with pytest.raises(RuntimeError, match="exactly one"):
        Settings.from_env()
    monkeypatch.setenv("INVENTORY_TOKEN", "")
    monkeypatch.delenv("INVENTORY_SERVICE_PASSWORD")
    with pytest.raises(RuntimeError, match="Both"):
        Settings.from_env()
    monkeypatch.delenv("INVENTORY_SERVICE_USERNAME")
    monkeypatch.setenv("INVENTORY_TOKEN", "static-token")
    assert Settings.from_env().inventory_token == "static-token"
    monkeypatch.setenv("INVENTORY_TOKEN", "")
    monkeypatch.setenv("INVENTORY_MCP_SERVICE_KEY", "s" * 43)
    assert Settings.from_env().service_key == "s" * 43
    monkeypatch.setenv("INVENTORY_MCP_SERVICE_KEY", "short")
    with pytest.raises(RuntimeError, match="URL-safe"):
        Settings.from_env()


async def test_mcp_service_key_is_used_without_login(service_settings):
    calls = []

    def handle(request):
        calls.append(request)
        assert request.headers["authorization"] == "MCP " + "x" * 43
        return httpx.Response(200, json={})

    settings = replace(service_settings, service_username="", service_password="", service_key="x" * 43)
    client = InventoryClient(settings, httpx.MockTransport(handle))
    await client.request("GET", "salary-book/employees/1/attendance/", salary=True)
    await client.request("POST", "credit/carts/", body={})
    assert [r.url.path for r in calls] == [
        "/api/v1/salary-book/employees/1/attendance/", "/api/v1/credit/carts/",
    ]


async def test_loopback_forwarded_https_header_is_opt_in(service_settings):
    seen = []

    def handle(request):
        seen.append(request.headers.get("x-forwarded-proto"))
        return httpx.Response(200, json={})

    base = replace(service_settings, service_username="", service_password="", service_key="x" * 43)
    await InventoryClient(base, httpx.MockTransport(handle)).request("GET", "products/")
    await InventoryClient(replace(base, loopback_forwarded_https=True), httpx.MockTransport(handle)).request(
        "GET", "products/"
    )
    assert seen == [None, "https"]


def test_forwarded_https_requires_literal_loopback(monkeypatch, tmp_path):
    for key, value in {
        "MCP_TENANT_ID": "test", "MCP_CONTEXT_SECRET": "x" * 32,
        "MCP_CONTEXT_ISSUER": "test", "MCP_CONTEXT_AUDIENCE": "test",
        "INVENTORY_BASE_URL": "https://example.test/api/v1",
        "MCP_STATE_DB": str(tmp_path / "state"), "INVENTORY_TOKEN": "token",
        "INVENTORY_MCP_SERVICE_KEY": "", "INVENTORY_SERVICE_USERNAME": "",
        "INVENTORY_SERVICE_PASSWORD": "", "INVENTORY_LOOPBACK_FORWARDED_HTTPS": "true",
    }.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(RuntimeError, match="literal HTTP loopback"):
        Settings.from_env()
    monkeypatch.setenv("INVENTORY_BASE_URL", "http://127.0.0.1:8001/api/v1")
    assert Settings.from_env().loopback_forwarded_https is True
