import asyncio
import json
import time
from dataclasses import replace

import httpx
import jwt
import pytest

from inventory_mcp.config import Settings
from inventory_mcp.security import digest
from inventory_mcp.security import decode_identity
from inventory_mcp.server import create_app
from inventory_mcp.service import Service
from inventory_mcp.storage import StateStore
from inventory_mcp.upstream import InventoryClient


@pytest.fixture
def settings(tmp_path):
    return Settings(
        tenant_id="shop-a", context_secret="test-key-" + "x" * 32,
        issuer="intraflow", audience="inventory-mcp",
        inventory_url="http://localhost:8765/api/v1",
        inventory_token="inventory-token", salary_token="salary-token",
        state_db=str(tmp_path / "state.sqlite3"),
    )


def token(settings, **overrides):
    now = int(time.time())
    payload = {
        "iss": settings.issuer, "aud": settings.audience, "sub": "conversation-1",
        "tenant_id": settings.tenant_id, "iat": now, "exp": now + 240,
        "phone": "+919876543210", "verified": True, "chat_type": "private",
        "is_customer": True, "customer_id": "customer-1", "customer_name": "Customer",
        "party_customer_id": 11, "credit_customer_id": 22, "employee_id": 33,
        "store_id": 44, "permissions": ["products", "pos", "credit", "cart", "attendance"],
    }
    payload.update(overrides)
    return jwt.encode(payload, settings.context_secret, algorithm="HS256")


@pytest.fixture
def upstream():
    state = {"calls": [], "carts": {}, "next_cart": 70, "fail_items": False,
             "legacy_pos": False, "pos_second_page": False, "foreign_pos": False}

    def handle(request):
        state["calls"].append((request.method, request.url.path, dict(request.url.params), request.content))
        assert request.headers["authorization"] in ("Bearer inventory-token", "Bearer salary-token")
        path = request.url.path
        if path.endswith("/credit/products/search/"):
            return httpx.Response(200, json=[{
                "id": 5, "name": "Charger", "sku": "A", "source": "catalog",
                "catalog_product_id": 5, "credit_product_id": None, "cost": "secret",
            }])
        if path.endswith("/products/5/"):
            return httpx.Response(200, json={"id": 5, "name": "Charger", "is_active": True})
        if path.endswith("/pos/invoices/"):
            customer = int(request.url.params["customer"])
            page_number = int(request.url.params.get("page", 1))
            invoice_id = 1 if not state["pos_second_page"] or page_number == 2 else 999
            return httpx.Response(200, json={"results": [{"id": invoice_id,
                                                           "customer": 999 if state["foreign_pos"] else customer,
                                                           "total": "10.00",
                                                           "notes": "private"}], "count": 1,
                                             "page": page_number,
                                             "page_size": None if state["legacy_pos"] else int(request.url.params["limit"]),
                                             **({"count": 101} if state["pos_second_page"] else {})})
        if path.endswith("/pos/invoices/2/"):
            return httpx.Response(200, json={"id": 2, "customer": 999, "items": []})
        if path.endswith("/pos/invoices/1/"):
            return httpx.Response(200, json={"id": 1, "customer": 11, "invoice_number": "INV-1",
                                             "created_at": "2026-01-01T20:00:00Z", "items": []})
        if path.endswith("/credit/invoices/"):
            return httpx.Response(200, json={"results": [], "count": 0,
                                             "page": int(request.url.params.get("page", 1)),
                                             "page_size": int(request.url.params["limit"])})
        if path.endswith("/credit/invoices/3/"):
            return httpx.Response(200, json={"id": 3, "customer": 22, "invoice_number": "C-3", "items": []})
        if path.endswith("/credit/ledger/"):
            return httpx.Response(200, json={"results": [{"id": 1, "customer": 22, "amount": "5.00",
                                                           "description": "private"}], "count": 1,
                                             "page": int(request.url.params.get("page", 1)),
                                             "page_size": int(request.url.params["limit"])})
        if path.endswith("/salary-book/employees/33/attendance/"):
            return httpx.Response(200, json={"count": 1, "page": 1,
                                             "page_size": int(request.url.params["limit"]), "results": [{
                "id": 1, "employee": 33, "date": "2026-12-01",
                "check_in_time": "2026-12-01T10:00:00+05:30", "latitude": "secret",
            }]})
        if path.endswith("/salary-book/employees/33/advances/"):
            return httpx.Response(200, json={"count": 1, "page": 1,
                                             "page_size": int(request.url.params["limit"]), "employee_id": 33,
                                             "total_active": "10", "total_paid": "0", "results": [{
                                                 "id": 1, "employee": 33, "amount": "10.00", "remarks": "secret",
                                             }]})
        if path.endswith("/credit/carts/") and request.method == "POST":
            cart_id = state["next_cart"]
            state["next_cart"] += 1
            cart = {"id": cart_id, "cart_number": f"CC-{cart_id}", "store": 44, "customer": 22,
                    "status": "active", "locked": False, "updated_at": "one", "items": []}
            state["carts"][cart_id] = cart
            return httpx.Response(201, json=cart)
        if "/credit/carts/" in path:
            parts = path.strip("/").split("/")
            cart_id = int(parts[parts.index("carts") + 1])
            cart = state["carts"][cart_id]
            if path.endswith("/items/") and request.method == "POST":
                if state["fail_items"]:
                    return httpx.Response(500, json={"detail": "error"})
                item = {"id": len(cart["items"]) + 1, "product": 5, "credit_product": None,
                        "product_display_name": "Charger", "quantity": 2, "unit_price": "0.00"}
                cart["items"].append(item)
                cart["updated_at"] = "two"
                return httpx.Response(201, json=item)
            if "/items/" in path and request.method in ("PATCH", "DELETE"):
                item_id = int(parts[-1])
                item = next(item for item in cart["items"] if item["id"] == item_id)
                if request.method == "PATCH":
                    item["quantity"] = json.loads(request.content)["quantity"]
                    cart["updated_at"] = "three"
                    return httpx.Response(200, json=item)
                cart["items"].remove(item)
                cart["updated_at"] = "four"
                return httpx.Response(204)
            if request.method == "GET":
                return httpx.Response(200, json=cart)
        return httpx.Response(404, json={"detail": "not found"})

    return state, httpx.MockTransport(handle)


async def call(client, settings, name, arguments, **claims):
    response = await client.post("/mcp", headers={
        "Authorization": "Bearer " + token(settings, **claims),
        "Accept": "application/json, text/event-stream",
    }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": name, "arguments": arguments}})
    assert response.status_code == 200, response.text
    return response.json()["result"]


@pytest.fixture
async def client(settings, upstream):
    _, transport = upstream
    app = create_app(settings, transport)
    ready, stop = asyncio.Event(), asyncio.Event()

    async def lifespan():
        async with app.app.router.lifespan_context(app.app):
            ready.set()
            await stop.wait()

    task = asyncio.create_task(lifespan())
    await ready.wait()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:8090") as client:
            yield client
    finally:
        stop.set()
        await task


async def test_http_auth_and_mcp_tool_discovery(client, settings):
    response = await client.post("/mcp", json={})
    assert response.status_code == 401
    response = await client.post("/mcp", headers={
        "Authorization": "Bearer " + token(settings),
        "Accept": "application/json, text/event-stream",
    }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
    assert response.status_code == 200
    names = {t["name"] for t in response.json()["result"]["tools"]}
    assert {"verify_customer", "search_products", "get_my_attendance", "create_credit_cart"} <= names
    assert not any("checkout" in name or "invoice_create" in name for name in names)
    assert all(t["inputSchema"]["additionalProperties"] is False for t in response.json()["result"]["tools"])


async def test_signed_context_and_scoped_reads(client, settings, upstream):
    result = await call(client, settings, "list_pos_invoices", {})
    assert result["structuredContent"]["results"][0]["customer"] == 11
    assert "notes" not in result["structuredContent"]["results"][0]
    assert upstream[0]["calls"][-1][2]["customer"] == "11"
    result = await call(client, settings, "get_pos_invoice", {"invoice_id": 2})
    assert result["isError"] is True
    result = await call(client, settings, "get_credit_invoice", {"invoice_id": 3})
    assert result["isError"] is True
    result = await call(client, settings, "search_products", {"search": "Charger"})
    assert "cost" not in result["structuredContent"]["result"][0]
    result = await call(client, settings, "get_credit_ledger", {})
    assert result["structuredContent"]["results"][0]["amount"] == "5.00"
    assert "description" not in result["structuredContent"]["results"][0]


async def test_pos_window_and_invoice_visibility_query_are_bounded(client, settings, upstream):
    result = await call(client, settings, "list_pos_invoices", {
        "date_from": "2026-01-01", "date_to": "2026-01-31",
    })
    assert result["structuredContent"]["date_from"] == "2026-01-01"
    assert result["structuredContent"]["date_to"] == "2026-01-31"
    assert upstream[0]["calls"][-1][2]["date_to"] == "2026-01-31"
    before = len(upstream[0]["calls"])
    result = await call(client, settings, "list_pos_invoices", {
        "date_from": "2026-01-01", "date_to": "2026-02-01",
    })
    assert result["isError"] is True
    assert len(upstream[0]["calls"]) == before
    result = await call(client, settings, "get_pos_invoice", {"invoice_id": 1})
    assert result["isError"] is False
    assert upstream[0]["calls"][-1][2]["date_from"] == "2026-01-02"
    assert upstream[0]["calls"][-1][2]["date_to"] == "2026-01-02"
    assert upstream[0]["calls"][-1][2]["limit"] == "100"


async def test_pos_pagination_is_upstream_and_legacy_backends_fail(client, settings, upstream):
    result = await call(client, settings, "list_pos_invoices", {"page": 2, "limit": 1})
    assert result["structuredContent"]["page"] == 2
    assert result["structuredContent"]["page_size"] == 1
    assert upstream[0]["calls"][-1][2]["page"] == "2"
    assert upstream[0]["calls"][-1][2]["limit"] == "1"
    before = len(upstream[0]["calls"])
    result = await call(client, settings, "list_pos_invoices", {"limit": 101})
    assert result["isError"] is True
    assert len(upstream[0]["calls"]) == before
    upstream[0]["legacy_pos"] = True
    result = await call(client, settings, "list_pos_invoices", {})
    assert result["isError"] is True
    result = await call(client, settings, "get_pos_invoice", {"invoice_id": 1})
    assert result["isError"] is True


async def test_pos_detail_checks_later_bounded_pages(client, settings, upstream):
    upstream[0]["pos_second_page"] = True
    result = await call(client, settings, "get_pos_invoice", {"invoice_id": 1})
    assert result["isError"] is False
    requests = [c[2] for c in upstream[0]["calls"] if c[1].endswith("/pos/invoices/")]
    assert [r["page"] for r in requests] == ["1", "2"]
    assert all(r["limit"] == "100" and r["customer"] == "11" for r in requests)
    assert all(r["date_from"] == r["date_to"] == "2026-01-02" for r in requests)
    upstream[0]["foreign_pos"] = True
    result = await call(client, settings, "get_pos_invoice", {"invoice_id": 1})
    assert result["isError"] is True


async def test_existing_page_size_tools_send_limit(client, settings, upstream):
    for name, args in (
        ("list_credit_invoices", {"page_size": 7}),
        ("get_credit_ledger", {"page_size": 8}),
        ("get_my_attendance", {"year": 2026, "month": 12, "page_size": 9}),
        ("get_my_advances", {"year": 2026, "month": 12, "page_size": 10}),
    ):
        result = await call(client, settings, name, args)
        assert result["isError"] is False
        assert upstream[0]["calls"][-1][2]["limit"] == str(args["page_size"])
        assert "page_size" not in upstream[0]["calls"][-1][2]


async def test_unbounded_credit_statement_is_disabled_by_default(client, settings, upstream):
    before = len(upstream[0]["calls"])
    result = await call(client, settings, "get_credit_statement", {})
    assert result["isError"] is True
    assert len(upstream[0]["calls"]) == before


async def test_credit_statement_can_be_explicitly_enabled(settings):
    enabled = replace(settings, enable_credit_statements=True)
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(200, json={
            "customer": {"id": 22}, "opening_balance": 0, "rows": [],
        })

    service = Service(InventoryClient(enabled, httpx.MockTransport(handle)), StateStore(enabled.state_db))
    identity = decode_identity("Bearer " + token(enabled), enabled)
    result = await service.statement(identity, {"date_from": "2026-01-01"})
    assert result["rows"] == []
    assert calls[0].url.params["customer"] == "22"


async def test_employee_private_chat_and_projection(client, settings):
    result = await call(client, settings, "get_my_attendance", {"year": 2026, "month": 12})
    assert result["structuredContent"]["results"][0]["employee"] == 33
    assert "latitude" not in result["structuredContent"]["results"][0]
    result = await call(client, settings, "get_my_advances", {"year": 2026, "month": 12})
    assert result["structuredContent"]["total_active"] == "10"
    result = await call(client, settings, "get_my_attendance", {"year": 2026, "month": 12},
                        chat_type="group", group_id="g1", group_verified=True)
    assert result["isError"] is True


async def test_verification_requires_transport_identity(client, settings):
    claims = {"chat_type": "group", "group_id": "group-1", "group_verified": True, "category": "bill"}
    result = await call(client, settings, "verify_customer",
                        {"phone": "+919876543210", "group_id": "group-1"}, **claims)
    assert result["structuredContent"]["is_customer"] is True
    result = await call(client, settings, "verify_customer",
                        {"phone": "+919876543210", "group_id": "other"}, **claims)
    assert result["isError"] is True


async def test_invalid_tenant_and_expired_identity_rejected(client, settings):
    headers = {"Accept": "application/json, text/event-stream"}
    for bad in (token(settings, tenant_id="other"), token(settings, exp=int(time.time()) - 1)):
        response = await client.post("/mcp", headers={**headers, "Authorization": "Bearer " + bad}, json={})
        assert response.status_code == 401
    result = await call(client, settings, "get_credit_ledger", {}, permissions=["products"])
    assert result["isError"] is True


async def test_confirmed_cart_changes_check_revision(client, settings, upstream):
    args = {"items": [{"source": "catalog", "product_id": 5, "product_name": "Charger", "quantity": 2}]}
    confirmation = {"action_id": "create", "tool": "create_credit_cart", "arguments_sha256": digest(args)}
    cart = (await call(client, settings, "create_credit_cart", args, confirmation=confirmation))["structuredContent"]
    change = {"cart_id": cart["id"], "source": "catalog", "product_id": 5,
              "product_name": "Charger", "quantity": 1}
    invalid = {"action_id": "stale", "tool": "add_credit_cart_item",
               "arguments_sha256": digest(change), "cart_revision": "a" * 64}
    result = await call(client, settings, "add_credit_cart_item", change, confirmation=invalid)
    assert result["isError"] is True
    valid = {**invalid, "action_id": "approved", "cart_revision": cart["revision"]}
    result = await call(client, settings, "add_credit_cart_item", change, confirmation=valid)
    assert result["isError"] is False
    assert len(result["structuredContent"]["items"]) == 2
    update = {"cart_id": cart["id"], "item_id": 1, "quantity": 4}
    confirmation = {"action_id": "update", "tool": "update_credit_cart_quantity",
                    "arguments_sha256": digest(update), "cart_revision": result["structuredContent"]["revision"]}
    result = await call(client, settings, "update_credit_cart_quantity", update, confirmation=confirmation)
    assert result["structuredContent"]["items"][0]["quantity"] == 4
    remove = {"cart_id": cart["id"], "item_id": 1}
    confirmation = {"action_id": "remove", "tool": "remove_credit_cart_item",
                    "arguments_sha256": digest(remove), "cart_revision": result["structuredContent"]["revision"]}
    result = await call(client, settings, "remove_credit_cart_item", remove, confirmation=confirmation)
    assert len(result["structuredContent"]["items"]) == 1


async def test_cart_confirmation_idempotency_and_ownership(client, settings, upstream):
    args = {"items": [{"source": "catalog", "product_id": 5, "product_name": "Charger", "quantity": 2}]}
    denied = await call(client, settings, "create_credit_cart", args)
    assert denied["isError"] is True
    confirmation = {"action_id": "message-1", "tool": "create_credit_cart", "arguments_sha256": digest(args)}
    result = await call(client, settings, "create_credit_cart", args, confirmation=confirmation)
    assert result["structuredContent"]["id"] == 70
    assert result["structuredContent"]["items"][0]["quantity"] == 2
    repeat = await call(client, settings, "create_credit_cart", args, confirmation=confirmation)
    assert repeat["structuredContent"] == result["structuredContent"]
    denied = await call(client, settings, "create_credit_cart", args,
                        confirmation=confirmation, credit_customer_id=23)
    assert denied["isError"] is True
    denied = await call(client, settings, "create_credit_cart", args,
                        confirmation=confirmation, phone="+919876543211")
    assert denied["isError"] is True
    assert len([c for c in upstream[0]["calls"] if c[1].endswith("/credit/carts/")]) == 1
    denied = await call(client, settings, "get_credit_cart", {"cart_id": 70}, sub="other")
    assert denied["isError"] is True
    denied = await call(client, settings, "create_credit_cart",
                        {"items": [{"source": "catalog", "product_id": 5, "product_name": "Charger", "quantity": 0}]},
                        confirmation=confirmation)
    assert denied["isError"] is True
    denied = await call(client, settings, "get_credit_cart", {"cart_id": 70, "price": "1.00"})
    assert denied["isError"] is True


async def test_partial_cart_failure_cannot_be_retried(client, settings, upstream):
    upstream[0]["fail_items"] = True
    args = {"items": [{"source": "catalog", "product_id": 5, "product_name": "Charger", "quantity": 2}]}
    confirmation = {"action_id": "message-2", "tool": "create_credit_cart", "arguments_sha256": digest(args)}
    first = await call(client, settings, "create_credit_cart", args, confirmation=confirmation)
    assert first["isError"] is True
    second = await call(client, settings, "create_credit_cart", args, confirmation=confirmation)
    assert second["isError"] is True
    assert len([c for c in upstream[0]["calls"] if c[1].endswith("/credit/carts/")]) == 1
    change_args = {"cart_id": 70, "source": "catalog", "product_id": 5, "product_name": "Charger", "quantity": 1}
    change_confirmation = {"action_id": "message-3", "tool": "add_credit_cart_item",
                           "arguments_sha256": digest(change_args), "cart_revision": "a" * 64}
    blocked = await call(client, settings, "add_credit_cart_item", change_args, confirmation=change_confirmation)
    assert blocked["isError"] is True


async def test_search_products_merges_catalog_and_credit_without_cost(upstream, tmp_path):
    state, _ = upstream

    def custom_handle(request):
        if request.url.path.endswith("/credit/products/search/"):
            return httpx.Response(200, json=[{
                "id": 5, "name": "14 Pro Charger", "sku": "CHG-14", "source": "catalog",
                "catalog_product_id": 5, "credit_product_id": None, "selling_price": "450.00", "cost": "secret",
            }])
        if request.url.path.endswith("/search/"):
            return httpx.Response(200, json={
                "products": [{
                    "id": 99, "name": "iPhone 14 Pro Folder OLED", "sku": "IP14P-OLED",
                    "category_name": "Folders", "brand_name": "Apple",
                    "stock_quantity": "8", "available_quantity": "8", "selling_price": "3999.00",
                    "purchase_price": "2100.00", "cost": "2100.00",
                }]
            })
        return httpx.Response(404)

    s = Settings(
        tenant_id="shop-a", context_secret="test-key-" + "x" * 32,
        issuer="intraflow", audience="inventory-mcp",
        inventory_url="http://localhost:8765/api/v1",
        inventory_token="inventory-token", salary_token="salary-token",
        state_db=str(tmp_path / "test_search_merge.sqlite3"),
    )
    app = create_app(s, httpx.MockTransport(custom_handle))
    ready, stop = asyncio.Event(), asyncio.Event()

    async def lifespan():
        async with app.app.router.lifespan_context(app.app):
            ready.set()
            await stop.wait()

    task = asyncio.create_task(lifespan())
    await ready.wait()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:8090") as c:
            res = await call(c, s, "search_products", {"search": "14 Pro", "limit": 10})
            assert res["isError"] is False
            rows = res["structuredContent"]["result"]
            assert [r["name"] for r in rows] == ["iPhone 14 Pro Folder OLED", "14 Pro Charger"]
            assert rows[0]["selling_price"] == "3999.00"
            assert rows[0]["available_quantity"] == "8"
            assert "cost" not in rows[0] and "purchase_price" not in rows[0]
            assert "cost" not in rows[1]
    finally:
        stop.set()
        await task


async def test_waba_operator_tools_require_admin_waba_permission(settings):
    def waba_handle(request):
        if request.url.path.endswith("/waba/groups/") and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "count": 1,
                    "results": [{"id": 7, "name": "MT Staff", "group_link": "https://wa.me/message/K2MDG2XPTTK4O1"}],
                },
            )
        if request.url.path.endswith("/waba/groups/7/") and request.method == "GET":
            return httpx.Response(
                200,
                json={"id": 7, "name": "MT Staff", "group_link": "https://wa.me/message/K2MDG2XPTTK4O1"},
            )
        if request.url.path.endswith("/waba/groups/7/") and request.method == "PATCH":
            body = json.loads(request.content.decode())
            return httpx.Response(200, json={"id": 7, "name": "MT Staff", **body})
        if request.url.path.endswith("/waba/logs/") and request.method == "GET":
            return httpx.Response(200, json={"count": 1, "results": [{"id": 91, "event_type": "attendance_checkin"}]})
        if request.url.path.endswith("/waba/credit-invoices/55/send-to-group/"):
            return httpx.Response(200, json={"invoice_id": 55, "dispatched_count": 1})
        return httpx.Response(404)

    app = create_app(settings, httpx.MockTransport(waba_handle))
    ready, stop = asyncio.Event(), asyncio.Event()

    async def lifespan():
        async with app.app.router.lifespan_context(app.app):
            ready.set()
            await stop.wait()

    task = asyncio.create_task(lifespan())
    await ready.wait()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:8090") as c:
            denied = await call(c, settings, "list_waba_groups", {})
            assert denied["isError"] is True
            allowed = await call(
                c, settings, "list_waba_groups", {}, permissions=["products", "admin_waba"]
            )
            assert allowed["isError"] is False
            grp_row = allowed["structuredContent"]["results"][0]
            assert grp_row["name"] == "MT Staff"
            assert "wa.me/?text=" in grp_row["whatsapp_share_url"]

            got = await call(c, settings, "get_waba_group", {"waba_group_id": 7}, permissions=["admin_waba"])
            assert got["isError"] is False
            assert got["structuredContent"]["group_link"] == "https://wa.me/message/K2MDG2XPTTK4O1"

            upd = await call(
                c,
                settings,
                "update_waba_group_link",
                {"waba_group_id": 7, "group_link": "https://chat.whatsapp.com/OfficialMT123"},
                permissions=["admin_waba"],
            )
            assert upd["isError"] is False
            assert upd["structuredContent"]["group_link"] == "https://chat.whatsapp.com/OfficialMT123"
            assert "OfficialMT123" in upd["structuredContent"]["whatsapp_share_url"]

            logs = await call(c, settings, "list_waba_dispatch_logs", {"event_type": "attendance_checkin"}, permissions=["admin_waba"])
            assert logs["isError"] is False
            assert logs["structuredContent"]["count"] == 1

            send_res = await call(
                c, settings, "send_credit_invoice_image_to_group",
                {"invoice_id": 55, "dry_run": True}, permissions=["admin_waba"]
            )
            assert send_res["isError"] is False
            assert send_res["structuredContent"]["dispatched_count"] == 1
    finally:
        stop.set()
        await task
