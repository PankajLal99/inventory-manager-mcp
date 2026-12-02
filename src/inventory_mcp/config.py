import os
from dataclasses import dataclass
from urllib.parse import urlparse


@dataclass(frozen=True)
class Settings:
    tenant_id: str
    context_secret: str
    issuer: str
    audience: str
    inventory_url: str
    inventory_token: str
    salary_token: str
    state_db: str
    host: str = "127.0.0.1"
    port: int = 8090
    enable_credit_statements: bool = False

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
        return cls(
            tenant_id=required("MCP_TENANT_ID"), context_secret=secret,
            issuer=required("MCP_CONTEXT_ISSUER"), audience=required("MCP_CONTEXT_AUDIENCE"),
            inventory_url=url, inventory_token=required("INVENTORY_TOKEN"),
            salary_token=os.environ.get("SALARY_TOKEN", "").strip(),
            state_db=required("MCP_STATE_DB"),
            host=os.environ.get("MCP_HOST", "127.0.0.1"),
            port=int(os.environ.get("MCP_PORT", "8090")),
            enable_credit_statements=statements == "true",
        )
