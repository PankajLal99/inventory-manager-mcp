import os
from dataclasses import dataclass, field
from urllib.parse import urlparse


@dataclass(frozen=True)
class Settings:
    tenant_id: str
    context_secret: str = field(repr=False)
    issuer: str
    audience: str
    inventory_url: str
    inventory_token: str = field(repr=False)
    salary_token: str = field(repr=False)
    state_db: str
    host: str = "127.0.0.1"
    port: int = 8090
    enable_credit_statements: bool = False
    service_username: str = ""
    service_password: str = field(default="", repr=False)
    service_key: str = field(default="", repr=False)
    loopback_forwarded_https: bool = False

    @classmethod
    def from_env(cls):
        def required(name):
            value = os.environ.get(name, "").strip()
            if not value:
                raise RuntimeError(f"{name} must be configured")
            return value

        secret = required("MCP_CONTEXT_SECRET")
        if len(secret.encode()) < 32:
            raise RuntimeError("MCP_CONTEXT_SECRET must contain at least 32 bytes")
        url = required("INVENTORY_BASE_URL").rstrip("/")
        parsed = urlparse(url)
        if (parsed.scheme != "https" and
                not (parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"})):
            raise RuntimeError("INVENTORY_BASE_URL must use HTTPS except on loopback")
        if not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise RuntimeError("Invalid INVENTORY_BASE_URL")
        statements = os.environ.get("MCP_ENABLE_CREDIT_STATEMENTS", "false").strip().lower()
        if statements not in {"true", "false"}:
            raise RuntimeError("MCP_ENABLE_CREDIT_STATEMENTS must be true or false")
        token = os.environ.get("INVENTORY_TOKEN", "").strip()
        service_key = os.environ.get("INVENTORY_MCP_SERVICE_KEY", "").strip()
        username = os.environ.get("INVENTORY_SERVICE_USERNAME", "").strip()
        password = os.environ.get("INVENTORY_SERVICE_PASSWORD", "")
        if bool(username) != bool(password):
            raise RuntimeError("Both INVENTORY_SERVICE_USERNAME and INVENTORY_SERVICE_PASSWORD are required")
        if sum(bool(value) for value in (token, username, service_key)) != 1:
            raise RuntimeError("Configure exactly one upstream authentication mode")
        if service_key and (not service_key.isascii() or not 43 <= len(service_key) <= 128
                            or any(not (c.isalnum() or c in "_-") for c in service_key)):
            raise RuntimeError("INVENTORY_MCP_SERVICE_KEY must be a URL-safe service key")
        forwarded_https = os.environ.get("INVENTORY_LOOPBACK_FORWARDED_HTTPS", "false").strip().lower()
        if forwarded_https not in {"true", "false"}:
            raise RuntimeError("INVENTORY_LOOPBACK_FORWARDED_HTTPS must be true or false")
        if forwarded_https == "true" and not (
            parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "::1"}
        ):
            raise RuntimeError("INVENTORY_LOOPBACK_FORWARDED_HTTPS requires a literal HTTP loopback address")
        return cls(
            tenant_id=required("MCP_TENANT_ID"), context_secret=secret,
            issuer=required("MCP_CONTEXT_ISSUER"), audience=required("MCP_CONTEXT_AUDIENCE"),
            inventory_url=url, inventory_token=token,
            salary_token=os.environ.get("SALARY_TOKEN", "").strip(),
            state_db=required("MCP_STATE_DB"),
            host=os.environ.get("MCP_HOST", "127.0.0.1"),
            port=int(os.environ.get("MCP_PORT", "8090")),
            enable_credit_statements=statements == "true",
            service_username=username, service_password=password,
            service_key=service_key,
            loopback_forwarded_https=forwarded_https == "true",
        )
