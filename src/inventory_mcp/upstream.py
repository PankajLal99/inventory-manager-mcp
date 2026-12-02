import asyncio
import json
import time
from contextlib import asynccontextmanager

import httpx
import jwt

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
        self._auth_lock = asyncio.Lock()
        self._access_token = ""
        self._access_expiry = 0
        self._refresh_token = ""

    def _proxy_headers(self):
        return {"X-Forwarded-Proto": "https"} if self.settings.loopback_forwarded_https else {}

    async def request(self, method, path, *, params=None, body=None, salary=False):
        if salary and self.settings.salary_token:
            authorization = f"Bearer {self.settings.salary_token}"
        elif self.settings.service_key:
            authorization = f"MCP {self.settings.service_key}"
        elif self.settings.service_username:
            authorization = f"Bearer {await self._service_token()}"
        else:
            authorization = "" if salary or not self.settings.inventory_token else f"Bearer {self.settings.inventory_token}"
        if not authorization:
            raise UpstreamError("Salary Book upstream token is not configured")
        if method.upper() == "GET":
            async with self.get_limiter.slot():
                return await self._get(path, params, authorization)
        return await self._write(method, path, params, body, authorization)

    async def _service_token(self):
        async with self._auth_lock:
            if self._access_token and time.time() + 30 < self._access_expiry:
                return self._access_token
            if self._refresh_token:
                status, payload = await self._auth_request(
                    "auth/refresh/", {"refresh": self._refresh_token}
                )
                if 200 <= status < 300:
                    self._set_tokens(payload, refresh_required=False)
                    return self._access_token
                if status not in (400, 401):
                    raise UpstreamError(f"Inventory authentication returned HTTP {status}")
            status, payload = await self._auth_request("auth/login/", {
                "username": self.settings.service_username, "password": self.settings.service_password,
            })
            if not 200 <= status < 300:
                raise UpstreamError(f"Inventory authentication returned HTTP {status}")
            self._set_tokens(payload, refresh_required=True)
            return self._access_token

    def _set_tokens(self, payload, *, refresh_required):
        if not isinstance(payload, dict) or not isinstance(payload.get("access"), str) or not payload["access"]:
            raise UpstreamError("Inventory authentication returned an invalid access token")
        refresh = payload.get("refresh")
        if (refresh_required and (not isinstance(refresh, str) or not refresh)
                or refresh is not None and (not isinstance(refresh, str) or not refresh)):
            raise UpstreamError("Inventory authentication returned an invalid refresh token")
        try:
            claims = jwt.decode(payload["access"], options={"verify_signature": False})
            expiry = claims.get("exp")
            if type(expiry) is not int or expiry <= time.time() + 30:
                raise ValueError("Invalid expiration")
        except (jwt.PyJWTError, ValueError, TypeError) as exc:
            raise UpstreamError("Inventory authentication returned an invalid access token") from exc
        self._access_token = payload["access"]
        self._access_expiry = expiry
        if refresh is not None:
            self._refresh_token = refresh

    async def _auth_request(self, path, body):
        try:
            async with httpx.AsyncClient(
                base_url=self.settings.inventory_url + "/", timeout=20,
                transport=self.transport, follow_redirects=False, trust_env=False,
            ) as client:
                async with client.stream(
                    "POST", path, json=body,
                    headers={"Accept": "application/json", "Accept-Encoding": "identity", **self._proxy_headers()},
                ) as response:
                    if not 200 <= response.status_code < 300:
                        return response.status_code, None
                    if response.headers.get("content-encoding", "").strip().lower() not in {"", "identity"}:
                        raise UpstreamError("Inventory authentication response uses unsupported compression")
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(content) + len(chunk) > 65536:
                            raise UpstreamError("Inventory authentication response exceeds 64 KiB")
                        content.extend(chunk)
        except httpx.HTTPError as exc:
            raise UpstreamError(f"Inventory authentication request failed: {type(exc).__name__}") from exc
        try:
            return response.status_code, json.loads(content)
        except (ValueError, UnicodeDecodeError) as exc:
            raise UpstreamError("Inventory authentication returned invalid JSON") from exc

    async def _get(self, path, params, authorization):
        try:
            async with httpx.AsyncClient(
                base_url=self.settings.inventory_url + "/", timeout=20,
                transport=self.transport, follow_redirects=False, trust_env=False,
            ) as client:
                async with client.stream(
                    "GET", path.lstrip("/"), params=params,
                    headers={"Authorization": authorization, "Accept": "application/json",
                             "Accept-Encoding": "identity", **self._proxy_headers()},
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

    async def _write(self, method, path, params, body, authorization):
        try:
            async with httpx.AsyncClient(
                base_url=self.settings.inventory_url + "/", timeout=20,
                transport=self.transport, follow_redirects=False, trust_env=False,
            ) as client:
                response = await client.request(
                    method, path.lstrip("/"), params=params, json=body,
                    headers={"Authorization": authorization, "Accept": "application/json", **self._proxy_headers()},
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
