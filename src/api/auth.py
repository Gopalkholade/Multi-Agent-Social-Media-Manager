"""Platform API-key and per-tenant bearer-token authentication dependencies."""
from __future__ import annotations

import base64
import hashlib
import hmac
import time
from dataclasses import dataclass
from uuid import UUID

from fastapi import Header, HTTPException, status

from src.core.config import get_settings
from src.core.security import derive_hmac_signing_key


@dataclass(frozen=True)
class AuthContext:
    is_admin: bool
    tenant_id: UUID | None = None


def create_tenant_access_token(tenant_id: UUID, ttl_seconds: int = 86400 * 30) -> str:
    """Mint an HMAC-SHA256 signed tenant-scoped access token."""
    exp = int(time.time()) + ttl_seconds
    payload = f"{tenant_id}:{exp}".encode()
    payload_b64 = base64.urlsafe_b64encode(payload).decode().rstrip("=")
    sig = hmac.new(
        derive_hmac_signing_key("tenant-auth"),
        payload_b64.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()
    return f"sa_ten_{payload_b64}.{sig}"


def verify_tenant_access_token(token: str) -> UUID | None:
    """Verify a tenant-scoped bearer/API token and return its tenant UUID or None."""
    if not token.startswith("sa_ten_") or "." not in token:
        return None
    body, sig = token[len("sa_ten_") :].split(".", 1)
    expected = hmac.new(
        derive_hmac_signing_key("tenant-auth"),
        body.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    padded = body + "=" * (-len(body) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        tid_str, exp_str = raw.rsplit(":", 1)
        if int(exp_str) < int(time.time()):
            return None
        return UUID(tid_str)
    except Exception:
        return None


def _resolve_auth(
    x_api_key: str | None,
    authorization: str | None,
) -> AuthContext:
    settings = get_settings()
    expected = settings.api_key

    bearer: str | None = None
    if authorization and authorization.lower().startswith("bearer "):
        bearer = authorization[7:].strip()

    candidate = x_api_key or bearer

    # If a tenant-scoped token was provided, validate and scope to that tenant.
    if candidate and candidate.startswith("sa_ten_"):
        tid = verify_tenant_access_token(candidate)
        if tid is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired tenant access token",
            )
        return AuthContext(is_admin=False, tenant_id=tid)

    # Unauthenticated admin access is only allowed on a loopback development server.
    if not expected:
        if settings.is_local_development:
            return AuthContext(is_admin=True, tenant_id=None)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="API authentication is not configured",
        )

    if candidate is None or not hmac.compare_digest(candidate, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API key",
        )
    return AuthContext(is_admin=True, tenant_id=None)


async def get_auth_context(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> AuthContext:
    """Resolve authenticated caller scope (platform admin vs single tenant)."""
    return _resolve_auth(x_api_key, authorization)


async def require_api_key(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> None:
    """Enforce ``X-API-Key`` or valid tenant token when ``settings.api_key`` is configured."""
    # Direct calls in unit tests may pass FastAPI's Header object or raw str/None
    auth_val = authorization if isinstance(authorization, str) else None
    key_val = x_api_key if isinstance(x_api_key, str) else None
    _resolve_auth(key_val, auth_val)


def enforce_tenant_scope(auth: AuthContext, tenant_id: UUID) -> None:
    """Raise 403 Forbidden if a tenant-scoped caller accesses another tenant's resources."""
    if not auth.is_admin and auth.tenant_id != tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Token does not grant access to this tenant",
        )
