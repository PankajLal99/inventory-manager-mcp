from datetime import datetime
from zoneinfo import ZoneInfo

from .security import AccessError, Identity, digest, require, require_confirmation
from .storage import StateStore
from .upstream import InventoryClient


def project(data, fields):
    if not isinstance(data, dict):
        raise ValueError("Unexpected upstream response")
    return {key: data[key] for key in fields if key in data}


def page(data, fields, owner_key=None, owner_id=None):
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise ValueError("Unexpected upstream page")
    rows = data["results"]
    if owner_key and any(not isinstance(r, dict) or r.get(owner_key) != owner_id for r in rows):
        raise AccessError("Upstream returned a record outside the authorized account")
    return {**project(data, ("count", "page", "page_size", "next", "previous", "total_pages", "page_date")),
            "results": [project(r, fields) for r in rows]}


def ensure_bounded_page(data, requested_page, limit):
    if (not isinstance(data, dict) or data.get("page") != requested_page
            or data.get("page_size") != limit or not isinstance(data.get("results"), list)
            or len(data["results"]) > limit or type(data.get("count")) is not int
            or data["count"] < 0):
        raise ValueError("Inventory API did not apply the requested limit; update the backend")


PRODUCT = ("id", "name", "sku", "category_name", "brand_name", "is_active",
           "stock_quantity", "shop_stock", "available_quantity", "selling_price")
POS = ("id", "invoice_number", "store", "customer", "status", "invoice_type", "total",
       "display_total", "paid_amount", "due_amount", "created_at")
CREDIT = ("id", "invoice_number", "store", "customer", "status", "subtotal",
          "discount_amount", "tax_amount", "total", "notes", "created_at")
LEDGER = ("id", "customer", "invoice", "invoice_number", "entry_type", "amount",
          "txn_type", "particulars", "created_at")
ATTENDANCE = ("id", "employee", "date", "status", "check_in_time", "check_out_time",
              "minutes_late", "is_late", "worked_minutes", "payable_minutes",
              "worked_hours", "payable_hours", "expected_check_in", "expected_check_out")
ADVANCE = ("id", "employee", "date", "amount", "reason", "payment_mode", "status", "source")
LINE = ("id", "product", "credit_product", "product_name", "quantity", "unit_price",
        "line_total", "returned_quantity")


class Service:
    def __init__(self, client: InventoryClient, store: StateStore):
        self.client = client
        self.store = store

    @staticmethod
    def customer(identity, kind):
        require(identity, kind)
        value = identity.party_customer_id if kind == "pos" else identity.credit_customer_id
        if not value:
            raise AccessError("No verified customer binding for this module")
        return value

    async def verify_customer(self, identity, phone, group_id):
        if identity.phone != phone or identity.chat_type != "group" or identity.group_id != group_id:
            raise AccessError("Requested identity does not match verified transport context")
        if not identity.is_customer:
            return {"is_customer": False, "customer_id": "", "name": "", "category": "", "allowed_groups": []}
        return {"is_customer": True, "customer_id": identity.customer_id, "name": identity.customer_name,
                "category": identity.category, "allowed_groups": [identity.group_id]}

    async def search_products(self, identity, search, limit):
        require(identity, "products")
        data = await self.client.request("GET", "credit/products/search/", params={"search": search, "limit": limit})
        if not isinstance(data, list):
            raise ValueError("Unexpected product search response")
        return [project(r, ("id", "name", "sku", "source", "catalog_product_id", "credit_product_id")) for r in data]

    async def product(self, identity, product_id):
        require(identity, "products")
        product = await self.client.request("GET", f"products/{product_id}/")
        if not isinstance(product, dict) or product.get("is_active") is not True:
            raise AccessError("Product not available")
        return project(product, PRODUCT + ("description",))

    async def stock(self, identity, product_id, page_number):
        require(identity, "products")
        if not identity.store_id:
            raise AccessError("No authorized store is configured")
        data = await self.client.request("GET", "stock/", params={
            "product_id": product_id, "store_id": identity.store_id, "page": page_number, "limit": 20,
        })
        ensure_bounded_page(data, page_number, 20)
        if any(r.get("store") != identity.store_id or r.get("product") != product_id
               for r in data.get("results", [])):
            raise AccessError("Upstream returned stock outside the authorized store")
        return page(data, ("id", "product", "store", "quantity", "reserved_quantity", "updated_at"))

    async def invoices(self, identity, kind, params):
        customer_id = self.customer(identity, kind)
        params = {k: v for k, v in params.items() if v is not None}
        params["customer"] = customer_id
        path = "pos/invoices/" if kind == "pos" else "credit/invoices/"
        data = await self.client.request("GET", path, params=params)
        ensure_bounded_page(data, params["page"], params["limit"])
        return page(data, POS if kind == "pos" else CREDIT, "customer", customer_id)

    async def invoice(self, identity, kind, invoice_id):
        customer_id = self.customer(identity, kind)
        path = "pos/invoices" if kind == "pos" else "credit/invoices"
        data = await self.client.request("GET", f"{path}/{invoice_id}/")
        if not isinstance(data, dict) or data.get("customer") != customer_id:
            raise AccessError("Invoice not found or not authorized")
        # The list endpoints apply the application's emergency date mask; detail endpoints do not.
        number = data.get("invoice_number")
        if not isinstance(number, str) or not number:
            raise ValueError("Invalid invoice response")
        try:
            created_at = datetime.fromisoformat(data["created_at"].replace("Z", "+00:00"))
            if created_at.tzinfo is None:
                raise ValueError("Missing timezone")
            invoice_date = created_at.astimezone(ZoneInfo("Asia/Kolkata")).date().isoformat()
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            raise ValueError("Invoice has no valid timezone-aware creation date") from exc
        params = {"search": number, "customer": customer_id,
                  "date_from": invoice_date, "date_to": invoice_date}
        params["limit"] = 100
        visible = False
        for page_number in range(1, 21):
            params["page"] = page_number
            listing = await self.client.request("GET", f"{path}/", params=params)
            ensure_bounded_page(listing, page_number, 100)
            rows = listing.get("results") if isinstance(listing, dict) else None
            if not isinstance(rows, list) or any(
                not isinstance(row, dict) or row.get("customer") != customer_id for row in rows
            ):
                raise AccessError("Invoice visibility cannot be verified")
            if any(row.get("id") == invoice_id for row in rows):
                visible = True
                break
            if page_number * listing["page_size"] >= listing["count"]:
                break
        if not visible:
            raise AccessError("Invoice is not visible in the authorized invoice list")
        result = project(data, POS if kind == "pos" else CREDIT)
        result["items"] = [project(r, LINE) for r in data.get("items", [])]
        return result

    async def ledger(self, identity, params):
        customer_id = self.customer(identity, "credit")
        data = await self.client.request("GET", "credit/ledger/", params={
            **{k: v for k, v in params.items() if v is not None}, "customer": customer_id,
        })
        ensure_bounded_page(data, params["page"], params["limit"])
        return page(data, LEDGER, "customer", customer_id)

    async def statement(self, identity, params):
        customer_id = self.customer(identity, "credit")
        if not self.client.settings.enable_credit_statements:
            raise ValueError("Credit statements are disabled because the upstream endpoint is unbounded; use ledger pages")
        data = await self.client.request("GET", "credit/ledger/statement/", params={
            **{k: v for k, v in params.items() if v is not None}, "customer": customer_id,
        })
        if not isinstance(data, dict) or data.get("customer", {}).get("id") != customer_id:
            raise AccessError("Statement not authorized")
        rows = data.get("rows")
        if not isinstance(rows, list) or any(row.get("customer") != customer_id for row in rows):
            raise AccessError("Statement contains unauthorized records")
        result = project(data, ("date_from", "date_to", "opening_balance", "opening_side",
                                "closing_balance", "closing_side", "total_debit", "total_credit"))
        result["rows"] = [project(r, LEDGER + ("event_at", "debit", "credit", "running_balance", "balance_side"))
                          for r in rows]
        return result

    async def employee_history(self, identity, kind, year, month, page_number, page_size):
        require(identity, "attendance", customer=False)
        if identity.chat_type != "private" or not identity.employee_id:
            raise AccessError("Employee data requires a verified private chat and employee binding")
        path = "attendance" if kind == "attendance" else "advances"
        data = await self.client.request("GET", f"salary-book/employees/{identity.employee_id}/{path}/",
                                         params={"year": year, "month": month, "page": page_number,
                                                 "limit": page_size}, salary=True)
        ensure_bounded_page(data, page_number, page_size)
        result = page(data, ATTENDANCE if kind == "attendance" else ADVANCE, "employee", identity.employee_id)
        if kind == "advances":
            if data.get("employee_id") != identity.employee_id:
                raise AccessError("Advance history is not authorized")
            result.update(project(data, ("period_start", "period_end", "period_end_marker", "total_active", "total_paid")))
        return result

    def cart_access(self, identity):
        require(identity, "cart")
        if not identity.credit_customer_id or not identity.store_id:
            raise AccessError("Cart requires a verified existing credit customer and store")

    async def validate_product(self, item):
        if item["source"] == "catalog":
            product = await self.client.request("GET", f"products/{item['product_id']}/")
            products = [product]
        else:
            products = await self.client.request(
                "GET", "credit/products/", params={"search": item["product_name"], "limit": 50}
            )
        if not isinstance(products, list) or not any(
            isinstance(p, dict) and p.get("id") == item["product_id"]
            and p.get("name") == item["product_name"] and p.get("is_active") is True
            for p in products
        ):
            raise AccessError("Product is inactive, unavailable, or does not match the confirmed name")

    async def cart(self, identity, cart_id):
        self.cart_access(identity)
        self.store.check_cart(identity, cart_id)
        raw = await self.client.request("GET", f"credit/carts/{cart_id}/")
        if (not isinstance(raw, dict) or raw.get("id") != cart_id or
                raw.get("customer") != identity.credit_customer_id or raw.get("store") != identity.store_id):
            raise AccessError("Cart not found or not authorized")
        if not isinstance(raw.get("items"), list):
            raise ValueError("Invalid upstream cart")
        return raw

    @staticmethod
    def cart_view(raw):
        relevant = project(raw, ("id", "cart_number", "store", "customer", "status", "locked", "updated_at"))
        relevant["items"] = [project(item, ("id", "product", "credit_product", "product_display_name",
                                             "quantity", "unit_price")) for item in raw["items"]]
        return {**relevant, "revision": digest(relevant),
                "notice": "Draft only; prices may be unset. This is not an invoice."}

    async def get_cart(self, identity, cart_id):
        return self.cart_view(await self.cart(identity, cart_id))

    async def write_cart(self, identity, tool, args):
        self.cart_access(identity)
        confirmation = identity.confirmation
        if not confirmation:
            raise AccessError("A matching signed user confirmation is required")
        action_id = require_confirmation(identity, tool, args)
        cart_id = args.get("cart_id")
        if cart_id is not None:
            self.store.check_cart(identity, cart_id)
        if tool == "create_credit_cart":
            for item in args["items"]:
                await self.validate_product(item)
        elif tool == "add_credit_cart_item":
            await self.validate_product(args)
        fingerprint = digest({"arguments": args, "credit_customer_id": identity.credit_customer_id,
                              "store_id": identity.store_id})
        existing = self.store.begin(identity, action_id, tool, fingerprint, cart_id)
        if existing is not None:
            return existing
        write_started = False
        try:
            if tool == "create_credit_cart":
                write_started = True
                raw = await self.client.request("POST", "credit/carts/", body={
                    "store": identity.store_id, "credit_customer_id": identity.credit_customer_id,
                })
                cart_id = raw["id"]
                if (type(cart_id) is not int or raw.get("customer") != identity.credit_customer_id
                        or raw.get("store") != identity.store_id):
                    raise ValueError("Unexpected cart creation response")
                self.store.attach_cart(identity, cart_id, action_id)
                for item in args["items"]:
                    product_key = "catalog_product_id" if item["source"] == "catalog" else "credit_product_id"
                    await self.client.request("POST", f"credit/carts/{cart_id}/items/", body={
                        product_key: item["product_id"], "quantity": item["quantity"], "unit_price": "0.00",
                    })
            else:
                raw = await self.cart(identity, cart_id)
                revision = self.cart_view(raw)["revision"]
                require_confirmation(identity, tool, args, revision)
                if raw.get("status") != "active" or raw.get("locked"):
                    raise AccessError("Cart must be active and unlocked")
                if tool == "add_credit_cart_item":
                    product_key = "catalog_product_id" if args["source"] == "catalog" else "credit_product_id"
                    write_started = True
                    await self.client.request("POST", f"credit/carts/{cart_id}/items/", body={
                        product_key: args["product_id"], "quantity": args["quantity"], "unit_price": "0.00",
                    })
                else:
                    if not any(item.get("id") == args["item_id"] for item in raw["items"]):
                        raise AccessError("Cart item not found")
                    path = f"credit/carts/{cart_id}/items/{args['item_id']}/"
                    if tool == "update_credit_cart_quantity":
                        write_started = True
                        await self.client.request("PATCH", path, body={"quantity": args["quantity"]})
                    elif tool == "remove_credit_cart_item":
                        write_started = True
                        await self.client.request("DELETE", path)
                    else:
                        raise AccessError("Unsupported cart operation")
            result = await self.get_cart(identity, cart_id)
            self.store.finish(identity, action_id, result, cart_id)
            return result
        except Exception as exc:
            if not write_started:
                self.store.reject(identity, action_id, cart_id)
                raise
            self.store.uncertain(identity, action_id, f"{type(exc).__name__}; cart_id={cart_id}")
            raise RuntimeError(
                f"Cart operation may be partial or uncertain (action_id={action_id}, cart_id={cart_id}); "
                "do not retry with a new action ID; operator reconciliation is required"
            ) from exc

