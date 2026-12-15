import hashlib
import secrets
from typing import Any
from fastapi import Depends, Header, HTTPException, status

from app.config import settings
from app.db import get_api_key_by_hash

KEY_PREFIX = "gw_"


def hash_virtual_key(raw_key: str) -> str:
    """Return the SHA-256 hex digest of a raw virtual API key."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def generate_virtual_key() -> tuple[str, str]:
    """Generate a new random virtual key and its SHA-256 hash."""
    raw_key = f"{KEY_PREFIX}{secrets.token_hex(16)}"
    return raw_key, hash_virtual_key(raw_key)


def verify_admin_secret(
    x_admin_secret: str | None = Header(default=None, alias="X-Admin-Secret"),
) -> None:
    """Validate the X-Admin-Secret header for admin endpoints."""
    if not settings.admin_secret:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="ADMIN_SECRET is not configured on the server.",
        )

    if not x_admin_secret or not secrets.compare_digest(
        x_admin_secret, settings.admin_secret
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing admin secret.",
        )


def authenticate_virtual_key(
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict[str, Any]:
    """Validate a Bearer virtual API key without enforcing budget limits."""
    if not authorization:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Authorization header.",
        )

    scheme, _, token = authorization.partition(" ")
    raw_key = token.strip()
    if scheme.lower() != "bearer" or not raw_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authorization header must use Bearer <api_key>.",
        )

    key_hash = hash_virtual_key(raw_key)
    api_key = get_api_key_by_hash(key_hash)
    if api_key is None or not api_key["is_active"]:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or inactive API key.",
        )

    return api_key


def verify_virtual_key(
    api_key: dict[str, Any] = Depends(authenticate_virtual_key),
) -> dict[str, Any]:
    """Authenticate a Bearer virtual API key and enforce its budget limit."""
    if api_key["spent_inr"] >= api_key["budget_limit_inr"]:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="Budget limit exceeded for this API key.",
        )

    return api_key
