import asyncio
import json
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest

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
