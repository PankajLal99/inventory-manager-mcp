import asyncio
import json
from contextlib import asynccontextmanager

import httpx

from .config import Settings


class UpstreamError(Exception):
    pass


class GetLimiter:
    MAX_IN_FLIGHT = 2
    MAX_PENDING = 20
    MIN_INTERVAL = 0.25
    QUEUE_TIMEOUT = 5.0

    def __init__(self):
        self._slots = asyncio.Semaphore(self.MAX_IN_FLIGHT)
        self._start_lock = asyncio.Lock()
        self._next_start = 0.0
        self._pending = 0

    @asynccontextmanager
    async def slot(self):
        if self._pending >= self.MAX_PENDING:
            raise UpstreamError("Inventory GET queue is full; try again later")
        self._pending += 1
        acquired = False
        try:
            try:
                await asyncio.wait_for(self._slots.acquire(), timeout=self.QUEUE_TIMEOUT)
            except TimeoutError as exc:
                raise UpstreamError("Inventory GET queue timed out; try again later") from exc
            acquired = True
            async with self._start_lock:
                loop = asyncio.get_running_loop()
                await asyncio.sleep(max(0, self._next_start - loop.time()))
                self._next_start = loop.time() + self.MIN_INTERVAL
            yield
        finally:
            if acquired:
                self._slots.release()
            self._pending -= 1


class InventoryClient:
    MAX_GET_RESPONSE_BYTES = 2 * 1024 * 1024

    def __init__(self, settings: Settings, transport=None):
        self.settings = settings
        self.transport = transport
        self.get_limiter = GetLimiter()

    async def request(self, method, path, *, params=None, body=None, salary=False):
        token = self.settings.salary_token if salary else self.settings.inventory_token
        if not token:
            raise UpstreamError("Salary Book upstream token is not configured")
        if method.upper() == "GET":
            async with self.get_limiter.slot():
                return await self._get(path, params, token)
        return await self._write(method, path, params, body, token)

    async def _get(self, path, params, token):
        try:
            async with httpx.AsyncClient(
                base_url=self.settings.inventory_url + "/", timeout=20,
                transport=self.transport, follow_redirects=False, trust_env=False,
            ) as client:
                async with client.stream(
                    "GET", path.lstrip("/"), params=params,
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/json",
                             "Accept-Encoding": "identity"},
                ) as response:
                    if not 200 <= response.status_code < 300:
                        raise UpstreamError(f"Inventory service returned HTTP {response.status_code}")
                    if response.status_code == 204:
                        return None
                    if response.headers.get("content-encoding", "").strip().lower() not in {"", "identity"}:
                        raise UpstreamError("Inventory GET response uses unsupported compression")
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(content) + len(chunk) > self.MAX_GET_RESPONSE_BYTES:
                            raise UpstreamError("Inventory GET response exceeds 2 MiB; narrow the request")
                        content.extend(chunk)
        except httpx.HTTPError as exc:
            raise UpstreamError(f"Inventory service request failed: {type(exc).__name__}") from exc
        try:
            return json.loads(content)
        except (ValueError, UnicodeDecodeError) as exc:
            raise UpstreamError("Inventory service returned invalid JSON") from exc

    async def _write(self, method, path, params, body, token):
        try:
            async with httpx.AsyncClient(
                base_url=self.settings.inventory_url + "/", timeout=20,
                transport=self.transport, follow_redirects=False, trust_env=False,
            ) as client:
                response = await client.request(
                    method, path.lstrip("/"), params=params, json=body,
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                )
        except httpx.HTTPError as exc:
            raise UpstreamError(f"Inventory service request failed: {type(exc).__name__}") from exc
        if response.status_code < 200 or response.status_code >= 300:
            raise UpstreamError(f"Inventory service returned HTTP {response.status_code}")
        if response.status_code == 204:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise UpstreamError("Inventory service returned invalid JSON") from exc
