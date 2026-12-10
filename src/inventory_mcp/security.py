import hashlib
import json
import re
import time
from typing import Literal

import jwt
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, ValidationError

from .config import Settings


class AccessError(Exception):
    pass


class Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action_id: StrictStr = Field(min_length=1, max_length=128)
    tool: StrictStr
    arguments_sha256: StrictStr = Field(pattern=r"^[a-f0-9]{64}$")
    cart_revision: StrictStr | None = None


class Identity(BaseModel):
    model_config = ConfigDict(extra="forbid")
    iss: StrictStr
    aud: StrictStr
    sub: StrictStr = Field(min_length=1, max_length=128)
    tenant_id: StrictStr
    iat: StrictInt
    exp: StrictInt
    phone: StrictStr = Field(pattern=r"^\+[1-9][0-9]{7,14}$")
    verified: StrictBool
    chat_type: Literal["private", "group"]
    group_id: StrictStr | None = None
    group_verified: StrictBool = False
    is_customer: StrictBool = False
    customer_id: StrictStr = ""
    customer_name: StrictStr = ""
    category: StrictStr = ""
    party_customer_id: StrictInt | None = Field(default=None, gt=0)
    credit_customer_id: StrictInt | None = Field(default=None, gt=0)
    employee_id: StrictInt | None = Field(default=None, gt=0)
    store_id: StrictInt | None = Field(default=None, gt=0)
    permissions: list[Literal["products", "pos", "credit", "cart", "attendance", "admin_waba"]] = []
    confirmation: Confirmation | None = None


def decode_identity(header: str, settings: Settings) -> Identity:
    if not header.startswith("Bearer ") or not header[7:]:
        raise AccessError("A signed IntraFlow Bearer token is required")
    try:
        payload = jwt.decode(
            header[7:], settings.context_secret, algorithms=["HS256"],
            issuer=settings.issuer, audience=settings.audience,
            options={"require": ["iss", "aud", "sub", "iat", "exp"]},
        )
        identity = Identity.model_validate(payload)
    except (jwt.PyJWTError, ValidationError, ValueError):
        raise AccessError("Invalid or expired IntraFlow context") from None
    if identity.tenant_id != settings.tenant_id or not identity.verified:
        raise AccessError("Identity is not authorized")
    if identity.exp <= identity.iat or identity.exp - identity.iat > 300 or identity.iat > time.time() + 30:
        raise AccessError("Invalid context lifetime")
    if identity.chat_type == "group":
        if not identity.group_id or not identity.group_verified:
            raise AccessError("Group membership is not verified")
    elif identity.group_id is not None:
        raise AccessError("Private context must not contain a group")
    if identity.is_customer and (not identity.customer_id or not identity.customer_name):
        raise AccessError("Customer binding is incomplete")
    return identity


def require(identity: Identity, permission: str, *, customer: bool = True):
    if permission not in identity.permissions:
        raise AccessError("Permission denied")
    if customer and not identity.is_customer:
        raise AccessError("Customer is not verified")


def digest(value) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


def require_confirmation(identity: Identity, tool: str, arguments: dict, revision: str | None = None):
    confirmation = identity.confirmation
    if not confirmation or confirmation.tool != tool or confirmation.arguments_sha256 != digest(arguments):
        raise AccessError("A matching signed user confirmation is required")
    if revision is not None and confirmation.cart_revision != revision:
        raise AccessError("Cart changed after confirmation; confirm again")
    return confirmation.action_id
