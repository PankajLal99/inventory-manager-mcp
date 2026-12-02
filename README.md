# Inventory Manager MCP

Streamable HTTP MCP server for IntraFlow and the Inventory Manager Django API.
This project is independent of the Inventory Manager repository. It does not create
or update invoices, products, customers, ledger entries, payments, stock, attendance,
or advances. The only business writes are confirmed quantity-only **draft credit
carts**. There is no checkout tool and no barcode input.

## Status and deployment boundary

This server implements the MCP side of a **new contract**. It does not implement
IntraFlow's WhatsApp webhook verification, identity registry, group registration,
user confirmation UI, or JWT issuer. Those must be built and integrated by
IntraFlow before real use. The existing inventory API does not enforce customer
or employee ownership, so **never issue context tokens based on unverified message
text or LLM-supplied identity**.

The user has not defined how `bill` and `mt` map to the two invoice modules.
`pos` and `credit` are separate permissions and tools; the trusted issuer must
grant the correct ones based on its own verified group/customer policy. The MCP
does not guess this mapping. There is no invoice PDF/image tool because no such
backend API exists.

The server is designed for **one configured tenant and one upstream** per
instance. Its state database must be persistent, backed up, access-controlled,
and shared by all workers of that instance. SQLite is intended for a single host
on a local filesystem, not independent replicas or network filesystems. Isolate
each tenant's secret, upstream credentials, and state. Do not copy or share state
between tenants. The service binds to loopback by default; run behind an
authenticated HTTPS reverse proxy that preserves the Authorization header,
rewrites Host to the local MCP host/port, and rejects untrusted origins. Never
expose the upstream JWTs or context signing key to the MCP client/LLM.

**Not production-ready until** IntraFlow issues the exact signed claims below,
the real backend contracts and emergency mask are tested, and the cart
reconciliation/authorization process is in place. The existing backend has no
conditional updates or atomic multi-request cart creation. This implementation
prevents automatic retries after uncertain writes but cannot guarantee atomicity,
exactly-once execution, or prevent races with other applications editing the cart.

## Install and run

Requires Python 3.11+. From this directory:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[test]'
.venv/bin/python -m pytest -q
```

Set environment variables through your deployment secret manager:

| Variable | Required | Meaning |
|---|---|---|
| `MCP_TENANT_ID` | yes | Exact tenant identifier accepted by this instance. |
| `MCP_CONTEXT_SECRET` | yes | High-entropy HS256 signing secret, at least 32 bytes; shared only with IntraFlow's trusted issuer. |
| `MCP_CONTEXT_ISSUER` | yes | Expected JWT `iss`. |
| `MCP_CONTEXT_AUDIENCE` | yes | Expected JWT `aud`. |
| `INVENTORY_BASE_URL` | yes | Inventory API base including `/api/v1`; HTTPS required except HTTP loopback. |
| `INVENTORY_LOOPBACK_FORWARDED_HTTPS` | no | For a trusted local Gunicorn listener only, `true` sends `X-Forwarded-Proto: https`; requires an HTTP literal loopback URL. Default `false`. |
| `INVENTORY_MCP_SERVICE_KEY` | one authentication mode | API-side MCP service key. Use instead of the JWT or username/password modes. |
| `INVENTORY_TOKEN` | one authentication mode | Inventory Manager JWT access token, securely provisioned/rotated by the operator. |
| `INVENTORY_SERVICE_USERNAME` | service-account mode | Username of a dedicated Inventory Manager service account. |
| `INVENTORY_SERVICE_PASSWORD` | service-account mode | Password for that account, supplied by a secret manager. Both service-account variables are required together. |
| `SALARY_TOKEN` | optional | Separate Salary Book JWT; overrides the other mode for Salary Book calls. Required for attendance in static-token mode. |
| `MCP_STATE_DB` | yes | Persistent SQLite file path; parent directory must exist and be private. |
| `MCP_HOST` | no | Bind address; default `127.0.0.1`. |
| `MCP_PORT` | no | Port; default `8090`. |
| `MCP_ENABLE_CREDIT_STATEMENTS` | no | `true` enables the unbounded upstream credit statement endpoint; default `false`. See GET limits below. |

```sh
.venv/bin/inventory-manager-mcp
```

MCP endpoint: `http://127.0.0.1:8090/mcp` locally. Send
`Authorization: Bearer <IntraFlow context JWT>` on **every** HTTP request,
including initialization and tool discovery. The server uses stateless Streamable
HTTP with JSON responses. Terminate TLS at the trusted proxy. With static tokens,
the operator must rotate them. Expired/invalid tokens produce explicit upstream
errors.

### API service-key authentication (no login)

Deploy the Inventory Manager API with its MCP service authentication configured
first; see the backend's MCP service authentication documentation for account
setup, generation, rotation, scope and security limitations. Set
`INVENTORY_BASE_URL=https://mtims-api.intratechnosolutions.com/api/v1` and
provide `INVENTORY_MCP_SERVICE_KEY` via a secret manager. Leave
`INVENTORY_TOKEN` and `INVENTORY_SERVICE_USERNAME`/`INVENTORY_SERVICE_PASSWORD`
unset. The MCP sends `Authorization: MCP <service-key>` over HTTPS; it does not
log in or request/refresh JWTs. A separately configured `SALARY_TOKEN` takes
precedence for Salary Book calls. Otherwise, grant `SalaryBook` access to the
dedicated backend user if attendance and advances are required.

The key authorizes the MCP server to the API, not an individual WhatsApp user.
Keep the API and key private; signed IntraFlow identity is still required on
every MCP request. API-level route restrictions do not enforce per-customer
ownership or user confirmation, so direct key holders can bypass those MCP
checks. No live service or account is provisioned automatically.

On the same host as a Gunicorn listener protected from external access, a direct
loopback URL such as `http://127.0.0.1:8001/api/v1` can avoid an external
proxy. If Django enforces HTTPS redirects and trusts `X-Forwarded-Proto`, set
`INVENTORY_LOOPBACK_FORWARDED_HTTPS=true`. The header asserts the proxy scheme;
the loopback connection itself is **not encrypted**. Never use this option for
remote traffic. Containers need appropriate host networking to reach that
listener.

The backend can optionally enable an administrative service key. This bypasses
its normal endpoint and cart restrictions and permits destructive operations
and sensitive reads. It does not expand the MCP tool list or replace IntraFlow
identity verification. See the backend setup guide and restrict the key to
trusted server-to-server use.

### Username/password authentication (alternative)

For unattended access to `https://mtims-api.intratechnosolutions.com/`, set
`INVENTORY_BASE_URL=https://mtims-api.intratechnosolutions.com/api/v1` and provide
`INVENTORY_SERVICE_USERNAME` and `INVENTORY_SERVICE_PASSWORD` through a secret
manager. Leave `INVENTORY_TOKEN` unset. The account must already exist on that
backend. The MCP makes a programmatic request to `auth/login/` and caches its
short-lived access token in memory; no user needs to log in interactively. It
refreshes the token through `auth/refresh/`, and logs in again when the refresh
token expires. Tokens are not written to the state database. A separate
`SALARY_TOKEN`, if set, still takes precedence for Salary Book calls; otherwise
the same service account must have the backend's `SalaryBook` access.

This is **not** passwordless authentication, an IP/DNS allowlist, or an OAuth
service principal: it uses the backend's existing username/password and JWT
mechanism. The deployed API must expose those existing routes. Authentication
failures are reported explicitly, and business writes are never automatically
retried. Create a dedicated non-admin account, restrict and rotate its credentials,
and limit network access to the MCP host. The backend currently grants many
operations to any authenticated account, so the upstream account is **not
read-only** merely because the MCP restricts its tools. Never expose the account
credentials or upstream token to WhatsApp users or the model.

This upstream service account does not replace the per-request signed IntraFlow
identity described below, which remains necessary to authorize each customer or
employee. It does not configure the DNS, server, account, or live deployment.

### Docker

Build with `docker build -t inventory-manager-mcp .`. Place the required settings in
a private environment file outside the repository. Create a private host directory
for the state database, writable by container UID 1000, and back it up regularly.
For example:

```sh
docker run -d --name inventory-manager-mcp --restart unless-stopped \
  --env-file /path/to/private.env \
  -e MCP_HOST=0.0.0.0 -e MCP_PORT=8090 -e MCP_STATE_DB=/state/state.sqlite3 \
  -p 127.0.0.1:8091:8090 \
  -v /path/to/private-state:/state \
  inventory-manager-mcp
```

The host port is loopback-only; configure a trusted HTTPS proxy as described above
before accepting remote requests. Run only one instance against the state database.

## GET load limits

These safeguards apply to upstream inventory and Salary Book **GET** requests made
by this MCP instance, including reads needed by cart tools:

- At most **2 GETs in flight**, with starts spaced at least **250 ms** apart
  (at most 4 starts per second). At most **20** GETs may be active or waiting;
  additional requests fail explicitly. Waiting for an in-flight slot times out
  after **5 seconds**. GETs are not automatically retried.
- Successful GET response bodies are streamed and limited to **2 MiB**; larger
  responses fail explicitly, rather than returning truncated or incomplete data.
  The client requests uncompressed responses and rejects compressed GET responses.
  HTTP network operations retain the existing 20-second HTTPX timeout.
- Product search and POS, credit, and employee list tools accept at most **100**
  items per page; stock requests use **20**. `list_pos_invoices` accepts `page`
  and `limit` (default **50**) and sends both to the backend. Existing credit
  and employee tool `page_size` inputs are sent upstream as `limit`. These
  per-request limits are separate from the concurrency and rate controls.
- `list_pos_invoices` requires a window of at most **31 inclusive days**. With no
  dates it uses today and the preceding 30 days in Asia/Kolkata. If one endpoint
  is supplied, the other is inferred 30 days away. The response includes the
  effective `date_from` and `date_to`; split longer searches into separate
  windows. Invoice detail visibility checks query only the invoice's local date.
- `get_credit_statement` is **disabled by default** because its existing upstream
  implementation loads the customer's entire ledger even with date filters.
  Use the paginated `get_credit_ledger` instead. Operators may explicitly set
  `MCP_ENABLE_CREDIT_STATEMENTS=true` after evaluating their data volume; the GET
  concurrency/rate and response-size limits still apply, but they do **not** make
  that upstream database query bounded.

Limits are per process, not shared between processes or replicas. Run a single
worker per upstream or enforce a shared gateway-side limit across all workers and
other API consumers. Deploy the Inventory Manager backend changes supporting
`limit` **before** deploying this MCP version. The MCP checks pagination metadata
and fails explicitly when the response does not respect the requested page size.
Pagination bounds serialized rows, not database count/filter/sort cost, related
data, or other API consumers; it is not a global backend rate limit. Other
Inventory Manager endpoints have their own limits and may remain unbounded.
Writes are not rate-limited by this GET limiter.

## Signed identity contract

The issuer verifies the provider webhook and sender, the conversation/group,
tenant, active customer and employee bindings, and policy **before signing**.
One HS256 JWT is valid for at most 300 seconds; `iat`, `exp`, exact `iss`, `aud`,
and `tenant_id` are required and verified. `sub` must be a stable, opaque
conversation-specific identifier, not just a tenant or shared service identity.
No other JWT claims are accepted. Use separate signed tokens for each request
context; revocation and group membership changes must be reflected at issuance.
JWTs are signed, not encrypted; use TLS and avoid sensitive identifiers in logs.

Illustrative **payload**, not a usable token:

```json
{
  "iss": "intraflow", "aud": "inventory-manager-mcp",
  "sub": "opaque-conversation-id", "tenant_id": "tenant-1",
  "iat": 1800000000, "exp": 1800000240,
  "phone": "+919876543210", "verified": true,
  "chat_type": "group", "group_id": "provider-group-id", "group_verified": true,
  "is_customer": true, "customer_id": "opaque-customer-id", "customer_name": "Example",
  "category": "bill", "party_customer_id": 11, "credit_customer_id": 22,
  "store_id": 44, "permissions": ["products", "credit", "cart"]
}
```

The numeric IDs must be the issuer's verified bindings to the particular upstream,
not inferred from similar phone numbers. Optional `employee_id` is the integer
Salary Book employee primary key, not the employee code. To retrieve attendance
or advances, issue `chat_type:"private"` with **no** `group_id`, a verified
`employee_id`, and `permissions:["attendance"]`. Employee access is independent
of customer status. No payroll information is returned to groups. To use
customer tools, set `is_customer:true`, `customer_id`, `customer_name` and the
appropriate permission and numeric binding. Group requests require an exact
`group_id` and `group_verified:true`; the issuer must only set this after
verifying both sender and group authorization for the bound customer. `category`
is issuer-supplied, not inferred.

Permissions: `products`, `pos`, `credit`, `cart`, `attendance`. `store_id` is
required for stock and cart operations. A valid context authorizes *all products
in the upstream* and stock in that store; implement additional product-level
policy before use if required. Signed claims are trusted assertions: the MCP
cannot independently verify their truth. `verify_customer(phone,group_id)` only
checks the arguments match signed group context and returns that signed binding;
it is not a phone-number database lookup.

### Confirmation and retry protocol

For each cart write, IntraFlow must show the exact product name, quantity, store,
customer and unpriced-draft status to the user, receive a separate confirmation,
and issue a short-lived JWT with a `confirmation` object:

```json
{
  "action_id": "unique-provider-confirmation-id",
  "tool": "create_credit_cart",
  "arguments_sha256": "<lowercase SHA-256 of canonical tool arguments>",
  "cart_revision": null
}
```

Canonical arguments are UTF-8 JSON with keys recursively sorted, no spaces, and
Unicode unescaped, matching:

```python
import hashlib, json
canonical = json.dumps(arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
arguments_sha256 = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
```

The confirmation must be bound to the exact tool name and arguments. The issuer
must create a globally unique `action_id` per confirmation within the tenant, and
must never let the model forge a confirmation. `create_credit_cart` arguments:

```json
{"items":[{"source":"catalog","product_id":5,"product_name":"Charger","quantity":2}]}
```

For add/update/remove, first call `get_credit_cart`; show its actual state to the
user and set `cart_revision` in the signed confirmation to the returned `revision`.
The server rechecks the revision immediately before mutation. The product name
must match the active upstream product; for credit-only products, the backend
search returns at most 50 hits, so ambiguous/overflow results fail closed.
Only positive integer quantities are accepted; the server supplies draft price
zero and never accepts price or barcode input. Price zero is a placeholder, not a
quote. No sale, invoice, ledger entry, or inventory reservation is created.

The persistent action journal returns the original result for the same successful
action and arguments; it rejects reused IDs with different arguments and blocks
pending/uncertain operations. A timeout, process crash, upstream failure or
partial creation may leave an unknown or partially populated cart. **Do not retry
with a new ID.** An operator must inspect the action journal and the upstream
cart, reconcile the outcome, and arrange a new user-approved operation only after
the outcome is known. A partial create with a known cart is locked against later
mutations. Never delete or reset the journal to bypass this safeguard. Cart locks
also prevent concurrent MCP writes to the same cart; they cannot lock edits made
outside this server. Use an upstream atomic/idempotent endpoint and concurrency
tokens for stronger guarantees.

## Tools

Read: `verify_customer`, `search_products`, `get_product`, `get_product_stock`,
`list_pos_invoices`, `get_pos_invoice`, `list_credit_invoices`,
`get_credit_invoice`, `get_credit_ledger`, `get_credit_statement`,
`get_my_attendance`, `get_my_advances`, `get_credit_cart`.

Confirmation-bound writes: `create_credit_cart`, `add_credit_cart_item`,
`update_credit_cart_quantity`, `remove_credit_cart_item`.

Each list/detail is filtered by signed identity and validates returned ownership.
Only limited customer-safe fields are returned; purchase costs, barcodes,
GPS/photos and sensitive unrelated metadata are not passed through. Invoice detail
also checks that the invoice appears in the authorized list so it does not bypass
the backend emergency date mask; this can omit invoices the normal list excludes.
The opt-in credit statement remains unbounded upstream even when a date filter is used.

MCP errors are explicit, not empty successful results. The server does not expose
arbitrary HTTP calls, SQL, file access, or generic write tools. Tool inputs and
output schemas are available through standard MCP `tools/list`.
