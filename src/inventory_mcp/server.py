from datetime import date, datetime, timedelta
import logging
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

import uvicorn
from mcp.server.fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import JSONResponse

from .config import Settings
from .security import AccessError, decode_identity
from .service import Service
from .storage import StateStore
from .upstream import InventoryClient

Positive = Annotated[int, Field(strict=True, gt=0)]
PageSize = Annotated[int, Field(strict=True, ge=1, le=100)]
Search = Annotated[str, Field(min_length=1, max_length=200)]
Source = Literal["catalog", "credit"]
ReadOnly = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True)
Write = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True)


class CartItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Source
    product_id: Positive
    product_name: Search
    quantity: Positive


class AuthenticatedApp:
    def __init__(self, app, settings):
        self.app, self.settings = app, settings

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = [(key.lower(), value) for key, value in scope["headers"]]
        auth = [value for key, value in headers if key == b"authorization"]
        try:
            if len(auth) != 1:
                raise AccessError("Exactly one authorization header is required")
            identity = decode_identity(auth[0].decode("ascii"), self.settings)
        except (AccessError, UnicodeDecodeError):
            await JSONResponse({"error": "Invalid or missing IntraFlow context"}, status_code=401)(scope, receive, send)
            return
        scope.setdefault("state", {})["identity"] = identity
        await self.app(scope, receive, send)


class StrictFastMCP(FastMCP):
    async def list_tools(self):
        tools = await super().list_tools()
        for tool in tools:
            tool.inputSchema["additionalProperties"] = False
        return tools

    async def call_tool(self, name, arguments):
        tools = await self.list_tools()
        tool = next((item for item in tools if item.name == name), None)
        if tool is not None and set(arguments) - set(tool.inputSchema.get("properties", {})):
            raise ValueError("Unexpected tool arguments")
        return await super().call_tool(name, arguments)


def pos_date_window(date_from: date | None, date_to: date | None) -> tuple[date, date]:
    try:
        if date_from is None and date_to is None:
            date_to = datetime.now(ZoneInfo("Asia/Kolkata")).date()
        if date_from is None:
            date_from = date_to - timedelta(days=30)
        if date_to is None:
            date_to = date_from + timedelta(days=30)
    except OverflowError as exc:
        raise ValueError("POS invoice date window is outside the supported date range") from exc
    if date_to < date_from or (date_to - date_from).days > 30:
        raise ValueError("POS invoice date range must be ordered and span at most 31 days")
    return date_from, date_to


def create_app(settings: Settings, transport=None):
    service = Service(InventoryClient(settings, transport), StateStore(settings.state_db))
    mcp = StrictFastMCP(
        "Inventory Manager", host=settings.host, port=settings.port,
        stateless_http=True, json_response=True,
        instructions="Use only verified, authorized records. Credit carts are unpriced drafts, not invoices.",
    )

    def who(ctx: Context):
        request = ctx.request_context.request
        if request is None or not hasattr(request.state, "identity"):
            raise AccessError("Missing authenticated request context")
        return request.state.identity

    @mcp.tool(annotations=ReadOnly, structured_output=True)
    async def verify_customer(phone: str, group_id: str, ctx: Context) -> dict[str, Any]:
        """Check the verified transport sender and group against IntraFlow's signed customer binding."""
        return await service.verify_customer(who(ctx), phone, group_id)

    @mcp.tool(annotations=ReadOnly, structured_output=True)
    async def search_products(search: Search, ctx: Context, limit: PageSize = 40) -> list[dict[str, Any]]:
        """Search visible catalog and credit products by name, without barcodes."""
        if not search.strip():
            raise ValueError("Search cannot be blank")
        return await service.search_products(who(ctx), search.strip(), limit)

    @mcp.tool(annotations=ReadOnly, structured_output=True)
    async def get_product(product_id: Positive, ctx: Context) -> dict[str, Any]:
        """Read a visible catalog product without purchase costs or barcode details."""
        return await service.product(who(ctx), product_id)

    @mcp.tool(annotations=ReadOnly, structured_output=True)
    async def get_product_stock(product_id: Positive, ctx: Context, page: Positive = 1) -> dict[str, Any]:
        """Read product stock only in the authorized store."""
        return await service.stock(who(ctx), product_id, page)

    @mcp.tool(annotations=ReadOnly, structured_output=True)
    async def list_pos_invoices(
        ctx: Context, search: str | None = None, date_from: date | None = None,
        date_to: date | None = None, status: Literal["draft", "paid", "partial", "credit", "void"] | None = None,
        page: Positive = 1, limit: PageSize = 50,
    ) -> dict[str, Any]:
        """Search POS invoices for the verified customer; a maximum 31-day window applies."""
        date_from, date_to = pos_date_window(date_from, date_to)
        data = await service.invoices(who(ctx), "pos", {
            "search": search, "date_from": date_from.isoformat(),
            "date_to": date_to.isoformat(), "status": status, "page": page, "limit": limit,
        })
        data.update(date_from=date_from.isoformat(), date_to=date_to.isoformat())
        return data

    @mcp.tool(annotations=ReadOnly, structured_output=True)
    async def get_pos_invoice(invoice_id: Positive, ctx: Context) -> dict[str, Any]:
        """Read a POS invoice belonging to the verified customer."""
        return await service.invoice(who(ctx), "pos", invoice_id)

    @mcp.tool(annotations=ReadOnly, structured_output=True)
    async def list_credit_invoices(
        ctx: Context, search: str | None = None, date_from: date | None = None,
        date_to: date | None = None, status: Literal["open", "void"] | None = None,
        page: Positive = 1, page_size: PageSize = 25,
    ) -> dict[str, Any]:
        """Search credit invoices for the verified customer only."""
        return await service.invoices(who(ctx), "credit", {
            "search": search, "date_from": date_from.isoformat() if date_from else None,
            "date_to": date_to.isoformat() if date_to else None, "status": status,
            "page": page, "limit": page_size,
        })

    @mcp.tool(annotations=ReadOnly, structured_output=True)
    async def get_credit_invoice(invoice_id: Positive, ctx: Context) -> dict[str, Any]:
        """Read a credit invoice belonging to the verified customer."""
        return await service.invoice(who(ctx), "credit", invoice_id)

    @mcp.tool(annotations=ReadOnly, structured_output=True)
    async def get_credit_ledger(
        ctx: Context, date_from: date | None = None, date_to: date | None = None,
        txn_type: Literal["sale", "return", "payment"] | None = None,
        page: Positive = 1, page_size: PageSize = 50,
    ) -> dict[str, Any]:
        """Read the verified customer's credit ledger entries."""
        return await service.ledger(who(ctx), {
            "date_from": date_from.isoformat() if date_from else None,
            "date_to": date_to.isoformat() if date_to else None,
            "txn_type": txn_type, "page": page, "limit": page_size,
        })

    @mcp.tool(annotations=ReadOnly, structured_output=True)
    async def get_credit_statement(
        ctx: Context, date_from: date | None = None, date_to: date | None = None,
        txn_type: Literal["sale", "return", "payment"] | None = None,
    ) -> dict[str, Any]:
        """Read the verified customer's credit statement, if enabled by the operator."""
        return await service.statement(who(ctx), {
            "date_from": date_from.isoformat() if date_from else None,
            "date_to": date_to.isoformat() if date_to else None, "txn_type": txn_type,
        })

    @mcp.tool(annotations=ReadOnly, structured_output=True)
    async def get_my_attendance(
        year: Annotated[int, Field(strict=True, ge=1900, le=9999)],
        month: Annotated[int, Field(strict=True, ge=1, le=12)],
        ctx: Context, page: Positive = 1, page_size: PageSize = 25,
    ) -> dict[str, Any]:
        """Read the verified employee's own attendance in a private chat."""
        return await service.employee_history(who(ctx), "attendance", year, month, page, page_size)

    @mcp.tool(annotations=ReadOnly, structured_output=True)
    async def get_my_advances(
        year: Annotated[int, Field(strict=True, ge=1900, le=9999)],
        month: Annotated[int, Field(strict=True, ge=1, le=12)],
        ctx: Context, page: Positive = 1, page_size: PageSize = 25,
    ) -> dict[str, Any]:
        """Read the verified employee's own advances in a private chat."""
        return await service.employee_history(who(ctx), "advances", year, month, page, page_size)

    @mcp.tool(annotations=ReadOnly, structured_output=True)
    async def get_credit_cart(cart_id: Positive, ctx: Context) -> dict[str, Any]:
        """Read a draft credit cart owned by this verified conversation."""
        return await service.get_cart(who(ctx), cart_id)

    @mcp.tool(annotations=Write, structured_output=True)
    async def create_credit_cart(
        items: Annotated[list[CartItem], Field(min_length=1, max_length=100)], ctx: Context,
    ) -> dict[str, Any]:
        """Create an unpriced quantity-only credit cart after signed user confirmation."""
        return await service.write_cart(who(ctx), "create_credit_cart",
                                        {"items": [item.model_dump() for item in items]})

    @mcp.tool(annotations=Write, structured_output=True)
    async def add_credit_cart_item(cart_id: Positive, source: Source, product_id: Positive,
                                   product_name: Search, quantity: Positive, ctx: Context) -> dict[str, Any]:
        """Add a product quantity to an owned draft cart after signed confirmation."""
        return await service.write_cart(who(ctx), "add_credit_cart_item",
                                        {"cart_id": cart_id, "source": source,
                                         "product_id": product_id, "product_name": product_name, "quantity": quantity})

    @mcp.tool(annotations=Write, structured_output=True)
    async def update_credit_cart_quantity(cart_id: Positive, item_id: Positive,
                                          quantity: Positive, ctx: Context) -> dict[str, Any]:
        """Set a cart line's quantity after signed confirmation."""
        return await service.write_cart(who(ctx), "update_credit_cart_quantity",
                                        {"cart_id": cart_id, "item_id": item_id, "quantity": quantity})

    @mcp.tool(annotations=Write, structured_output=True)
    async def remove_credit_cart_item(cart_id: Positive, item_id: Positive, ctx: Context) -> dict[str, Any]:
        """Remove a cart line after signed confirmation."""
        return await service.write_cart(who(ctx), "remove_credit_cart_item",
                                        {"cart_id": cart_id, "item_id": item_id})

    # ── Operator WABA & Automation Tools (requires 'admin_waba' permission) ──

    @mcp.tool(annotations=ReadOnly, structured_output=True)
    async def list_waba_groups(ctx: Context, tag: str | None = None) -> dict[str, Any]:
        """List WhatsApp Business Groups configured in Inventory Manager (including group_link and whatsapp_share_url), optionally filtered by tag."""
        return await service.list_waba_groups(who(ctx), tag)

    @mcp.tool(annotations=ReadOnly, structured_output=True)
    async def get_waba_group(waba_group_id: Positive, ctx: Context) -> dict[str, Any]:
        """Get details, invite/join link, whatsapp_share_url, and automation flags for a single WABAGroup."""
        return await service.get_waba_group(who(ctx), waba_group_id)

    @mcp.tool(annotations=Write, structured_output=True)
    async def create_or_update_waba_group(
        name: Search,
        ctx: Context,
        group_link: str = "",
        group_jid: str = "",
        tag: str = "general",
        description: str = "",
        is_active: bool = True,
        auto_send_attendance: bool = False,
        auto_post_stock_morning: bool = False,
        daily_stock_time: str = "10:00",
        category_ids: list[Positive] | None = None,
        brand_ids: list[Positive] | None = None,
    ) -> dict[str, Any]:
        """Create or update a WABAGroup with invite/join link, JID, tag, attendance flag, 10 AM stock flag, and optional categories/brands."""
        body: dict[str, Any] = {
            "name": name.strip(),
            "group_link": group_link.strip(),
            "group_jid": group_jid.strip(),
            "tag": tag.strip() or "general",
            "description": description.strip(),
            "is_active": is_active,
            "auto_send_attendance": auto_send_attendance,
            "auto_post_stock_morning": auto_post_stock_morning,
            "daily_stock_time": daily_stock_time,
        }
        if category_ids is not None:
            body["category_ids"] = category_ids
        if brand_ids is not None:
            body["brand_ids"] = brand_ids
        return await service.create_or_update_waba_group(who(ctx), body)

    @mcp.tool(annotations=Write, structured_output=True)
    async def update_waba_group_link(
        waba_group_id: Positive,
        ctx: Context,
        group_link: str | None = None,
        group_jid: str | None = None,
        description: str | None = None,
        is_active: bool | None = None,
        auto_send_attendance: bool | None = None,
        auto_post_stock_morning: bool | None = None,
    ) -> dict[str, Any]:
        """Update an existing WABAGroup's invite/join link (chat.whatsapp.com or wa.me/message), group_jid, or automation flags."""
        body: dict[str, Any] = {}
        if group_link is not None:
            body["group_link"] = group_link.strip()
        if group_jid is not None:
            body["group_jid"] = group_jid.strip()
        if description is not None:
            body["description"] = description.strip()
        if is_active is not None:
            body["is_active"] = is_active
        if auto_send_attendance is not None:
            body["auto_send_attendance"] = auto_send_attendance
        if auto_post_stock_morning is not None:
            body["auto_post_stock_morning"] = auto_post_stock_morning
        return await service.update_waba_group_link(who(ctx), waba_group_id, body)

    @mcp.tool(annotations=Write, structured_output=True)
    async def delete_waba_group(waba_group_id: Positive, ctx: Context) -> dict[str, Any]:
        """Delete a WABAGroup by ID."""
        return await service.delete_waba_group(who(ctx), waba_group_id)

    @mcp.tool(annotations=ReadOnly, structured_output=True)
    async def list_customer_waba_group_links(
        ctx: Context,
        customer_id: Positive | None = None,
        waba_group_id: Positive | None = None,
        tag: str | None = None,
    ) -> dict[str, Any]:
        """List Customer <-> WABAGroup bindings (attendance_checkin, credit_invoice, payment_reminder)."""
        return await service.list_customer_waba_group_links(who(ctx), customer_id, waba_group_id, tag)

    @mcp.tool(annotations=Write, structured_output=True)
    async def unlink_customer_waba_group(link_id: Positive, ctx: Context) -> dict[str, Any]:
        """Remove a Customer <-> WABAGroup binding by link_id."""
        return await service.unlink_customer_waba_group(who(ctx), link_id)

    @mcp.tool(annotations=ReadOnly, structured_output=True)
    async def list_waba_dispatch_logs(
        ctx: Context,
        event_type: str | None = None,
    ) -> dict[str, Any]:
        """List recent WABA group & WhatsApp dispatch logs (attendance_checkin, attendance_checkout, credit_invoice_image, stock_update, payment_reminder)."""
        return await service.list_waba_dispatch_logs(who(ctx), event_type)

    @mcp.tool(annotations=Write, structured_output=True)
    async def link_customer_waba_group(
        customer_id: Positive,
        waba_group_id: Positive,
        ctx: Context,
        tag: str = "general",
        notify_on_checkin: bool = False,
        notify_on_invoice: bool = False,
        notify_on_reminder: bool = False,
    ) -> dict[str, Any]:
        """Link a Customer (= MT Employee) to a WABAGroup with a routing tag (attendance_checkin, credit_invoice, payment_reminder)."""
        return await service.link_customer_waba_group(
            who(ctx),
            {
                "customer_id": customer_id,
                "waba_group_id": waba_group_id,
                "tag": tag,
                "notify_on_checkin": notify_on_checkin,
                "notify_on_invoice": notify_on_invoice,
                "notify_on_reminder": notify_on_reminder,
            },
        )

    @mcp.tool(annotations=Write, structured_output=True)
    async def link_catalog_waba_group(
        waba_group_id: Positive,
        ctx: Context,
        category_ids: list[Positive] | None = None,
        brand_ids: list[Positive] | None = None,
        auto_post_stock_morning: bool = True,
        mode: Literal["add", "replace"] = "add",
    ) -> dict[str, Any]:
        """Link Categories and/or Brands to a WABAGroup for 10:00 AM daily stock broadcasts."""
        return await service.link_catalog_waba_group(
            who(ctx),
            {
                "waba_group_id": waba_group_id,
                "category_ids": category_ids or [],
                "brand_ids": brand_ids or [],
                "auto_post_stock_morning": auto_post_stock_morning,
                "mode": mode,
            },
        )

    @mcp.tool(annotations=Write, structured_output=True)
    async def sync_mt_employees(ctx: Context, apply_sync: bool = True) -> dict[str, Any]:
        """Inspect or synchronize the 1:1 relation between MTSHOP Customers and Salary Book Employees."""
        return await service.sync_mt_employees(who(ctx), apply_sync=apply_sync)

    @mcp.tool(annotations=ReadOnly, structured_output=True)
    async def list_categories_and_brands(ctx: Context) -> dict[str, Any]:
        """List all product Categories and Brands with their linked WABAGroup IDs."""
        return await service.list_categories_and_brands(who(ctx))

    @mcp.tool(annotations=ReadOnly, structured_output=True)
    async def search_customers(
        search: Search,
        ctx: Context,
        customer_group: Positive | None = None,
    ) -> dict[str, Any]:
        """Search Customers (including linked Salary Book employee IDs and WABAGroup bindings)."""
        return await service.search_customers(who(ctx), search.strip(), customer_group)

    @mcp.tool(annotations=ReadOnly, structured_output=True)
    async def get_stock_update_preview(
        ctx: Context,
        waba_group_id: Positive | None = None,
        category_id: Positive | None = None,
        brand_id: Positive | None = None,
    ) -> dict[str, Any]:
        """Preview the formatted 10:00 AM WhatsApp stock update for a WABAGroup, Category, or Brand."""
        return await service.get_stock_update_preview(who(ctx), waba_group_id, category_id, brand_id)

    @mcp.tool(annotations=Write, structured_output=True)
    async def dispatch_morning_stock_updates(
        ctx: Context,
        waba_group_id: Positive | None = None,
        category_id: Positive | None = None,
        brand_id: Positive | None = None,
        only_due_morning: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Dispatch morning stock updates for linked Categories/Brands to their WABAGroups via IntraFlow."""
        return await service.dispatch_morning_stock_updates(
            who(ctx),
            {
                "waba_group_id": waba_group_id,
                "category_id": category_id,
                "brand_id": brand_id,
                "only_due_morning": only_due_morning,
                "dry_run": dry_run,
            },
        )

    @mcp.tool(annotations=ReadOnly, structured_output=True)
    async def list_due_payment_reminders(
        ctx: Context,
        due_up_to: str | None = None,
        include_settled: bool = False,
    ) -> dict[str, Any]:
        """List unsettled customer payment reminders (optionally filtered up to YYYY-MM-DD)."""
        return await service.list_due_payment_reminders(who(ctx), due_up_to, include_settled)

    @mcp.tool(annotations=Write, structured_output=True)
    async def create_payment_reminder(
        customer_id: Positive,
        due_date: str,
        due_amount: str,
        ctx: Context,
        send_whatsapp: bool = True,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Create a customer payment reminder and optionally send it immediately to their WABA group / WhatsApp."""
        return await service.create_payment_reminder(
            who(ctx),
            {
                "customer_id": customer_id,
                "due_date": due_date,
                "due_amount": due_amount,
                "send_whatsapp": send_whatsapp,
                "dry_run": dry_run,
            },
        )

    @mcp.tool(annotations=Write, structured_output=True)
    async def send_payment_reminder(
        reminder_id: Positive,
        ctx: Context,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Send an existing payment reminder to the customer's WABA group or WhatsApp number."""
        return await service.send_payment_reminder(who(ctx), reminder_id, dry_run=dry_run)

    @mcp.tool(annotations=Write, structured_output=True)
    async def notify_attendance_checkin(
        employee_id: Positive,
        ctx: Context,
        event_type: Literal["checkin", "checkout"] = "checkin",
        date_iso: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Send an attendance check-in or check-out notification to the employee/customer's tagged WABA group."""
        body: dict[str, Any] = {"employee_id": employee_id, "event_type": event_type, "dry_run": dry_run}
        if date_iso:
            body["date"] = date_iso
        return await service.notify_attendance_checkin(who(ctx), body)

    @mcp.tool(annotations=Write, structured_output=True)
    async def send_credit_invoice_image_to_group(
        invoice_id: Positive,
        ctx: Context,
        waba_group_id: Positive | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Re-send a credit invoice's stored Photo (the exact image the UI Photo button makes) to the customer's WABAGroup.

        The image is generated in the browser, never by the server: if the invoice has no stored Photo yet this
        returns a clear error asking staff to tap "Send to Group" on the invoice (or create it from Credit POS) once.
        """
        return await service.send_credit_invoice_image_to_group(
            who(ctx), invoice_id, waba_group_id=waba_group_id, dry_run=dry_run
        )

    return AuthenticatedApp(mcp.streamable_http_app(), settings)


def main():
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = Settings.from_env()
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port)


if __name__ == "__main__":
    main()
