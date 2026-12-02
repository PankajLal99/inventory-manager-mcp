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

    return AuthenticatedApp(mcp.streamable_http_app(), settings)


def main():
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = Settings.from_env()
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port)


if __name__ == "__main__":
    main()
