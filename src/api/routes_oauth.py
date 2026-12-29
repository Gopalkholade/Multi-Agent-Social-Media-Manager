"""Interactive browser OAuth 2.0 authorize + callback flows (LinkedIn, Facebook, X)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.auth import AuthContext, enforce_tenant_scope, get_auth_context
from src.core.config import get_settings
from src.core.security import consume_replay_token, derive_hmac_signing_key, encrypt_secret
from src.db.models import Tenant, TenantOAuthToken
from src.db.session import get_db

router = APIRouter(tags=["oauth"])
callback_router = APIRouter(tags=["oauth"])


def _sign_oauth_state(
    tenant_id: UUID, platform: str, pkce_verifier: str = "", ttl_seconds: int = 900
) -> str:
    exp = int(time.time()) + ttl_seconds
    jti = secrets.token_urlsafe(12)
    raw = f"{tenant_id}|{platform}|{exp}|{jti}|{pkce_verifier}".encode()
    body = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(
        derive_hmac_signing_key("oauth-state"),
        body.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()
    return f"{body}.{sig}"


def _verify_oauth_state_with_jti(state: str) -> tuple[UUID, str, str, str] | None:
    if "." not in state:
        return None
    body, sig = state.split(".", 1)
    expected = hmac.new(
        derive_hmac_signing_key("oauth-state"),
        body.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    padded = body + "=" * (-len(body) % 4)
    try:
        tid_str, plat, exp_str, jti, pkce_verifier = (
            base64.urlsafe_b64decode(padded).decode("utf-8").split("|", 4)
        )
        if int(exp_str) < int(time.time()) or not jti:
            return None
        return UUID(tid_str), plat, pkce_verifier, jti
    except Exception:
        return None


def _verify_oauth_state(state: str) -> tuple[UUID, str, str] | None:
    parsed = _verify_oauth_state_with_jti(state)
    if parsed is None:
        return None
    tid, plat, pkce_verifier, _jti = parsed
    return tid, plat, pkce_verifier


def _build_authorize_url(tenant_id: UUID, platform: str) -> tuple[str, str]:
    settings = get_settings()
    plat = platform.lower()
    redirect_uri = f"{settings.public_base_url.rstrip('/')}/oauth/{plat}/callback"

    if plat == "x":
        if not settings.x_client_id:
            raise HTTPException(
                status_code=400,
                detail="X_CLIENT_ID is not configured in .env for browser OAuth.",
            )
        verifier = secrets.token_urlsafe(32)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
            .decode("ascii")
            .rstrip("=")
        )
        state = _sign_oauth_state(tenant_id, plat, pkce_verifier=verifier)
        params = urlencode(
            {
                "response_type": "code",
                "client_id": settings.x_client_id,
                "redirect_uri": redirect_uri,
                "scope": "tweet.read tweet.write users.read offline.access",
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        return f"https://twitter.com/i/oauth2/authorize?{params}", state

    state = _sign_oauth_state(tenant_id, plat)

    if plat == "linkedin":
        if not settings.linkedin_client_id:
            raise HTTPException(
                status_code=400,
                detail="LINKEDIN_CLIENT_ID is not configured in .env for browser OAuth.",
            )
        params = urlencode(
            {
                "response_type": "code",
                "client_id": settings.linkedin_client_id,
                "redirect_uri": redirect_uri,
                "state": state,
                "scope": "openid profile w_member_social",
            }
        )
        return f"https://www.linkedin.com/oauth/v2/authorization?{params}", state

    if plat == "facebook":
        if not settings.facebook_app_id:
            raise HTTPException(
                status_code=400,
                detail="FACEBOOK_APP_ID is not configured in .env for browser OAuth.",
            )
        params = urlencode(
            {
                "client_id": settings.facebook_app_id,
                "redirect_uri": redirect_uri,
                "state": state,
                "scope": "pages_show_list,pages_read_engagement,pages_manage_posts,pages_manage_engagement",
            }
        )
        return f"https://www.facebook.com/v21.0/dialog/oauth?{params}", state

    raise HTTPException(status_code=400, detail=f"Unsupported OAuth platform: {platform}")


@router.get("/tenants/{tenant_id}/oauth/{platform}/authorize")
async def get_oauth_authorize_url(
    tenant_id: UUID,
    platform: str,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    enforce_tenant_scope(auth, tenant_id)
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")
    url, state = _build_authorize_url(tenant_id, platform)
    return {"platform": platform.lower(), "authorize_url": url, "state": state}


def _new_oauth_http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=20.0)


@callback_router.get("/oauth/{platform}/callback")
async def handle_oauth_callback(
    platform: str,
    code: str = Query(...),
    state: str = Query(...),
    session: AsyncSession = Depends(get_db),
) -> RedirectResponse:
    verified = _verify_oauth_state_with_jti(state)
    if verified is None or verified[1] != platform.lower():
        raise HTTPException(status_code=400, detail="Invalid or expired OAuth state")
    tenant_id, plat, pkce_verifier, jti = verified
    if plat == "x" and not pkce_verifier:
        raise HTTPException(status_code=400, detail="Missing PKCE verifier in OAuth state")
    if not await consume_replay_token("oauth-state", jti, ttl_seconds=900):
        raise HTTPException(status_code=400, detail="OAuth state already used or replayed")

    settings = get_settings()
    redirect_uri = f"{settings.public_base_url.rstrip('/')}/oauth/{plat}/callback"

    access_token = ""
    refresh_token: str | None = None
    expires_at: datetime | None = None
    account_id = "connected_account"

    async with _new_oauth_http_client() as client:
        if plat == "linkedin":
            tok_resp = await client.post(
                "https://www.linkedin.com/oauth/v2/accessToken",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": redirect_uri,
                    "client_id": settings.linkedin_client_id,
                    "client_secret": settings.linkedin_client_secret,
                },
            )
            tok_resp.raise_for_status()
            td = tok_resp.json()
            access_token = td["access_token"]
            refresh_token = td.get("refresh_token")
            expires_at = datetime.now(UTC) + timedelta(seconds=int(td.get("expires_in") or 5184000))
            me = await client.get(
                "https://api.linkedin.com/v2/userinfo",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if me.status_code < 400:
                sub = me.json().get("sub")
                if sub:
                    account_id = f"urn:li:person:{sub}"

        elif plat == "facebook":
            tok_resp = await client.get(
                "https://graph.facebook.com/v21.0/oauth/access_token",
                params={
                    "client_id": settings.facebook_app_id,
                    "redirect_uri": redirect_uri,
                    "client_secret": settings.facebook_app_secret,
                    "code": code,
                },
            )
            tok_resp.raise_for_status()
            td = tok_resp.json()
            access_token = td["access_token"]
            expires_at = datetime.now(UTC) + timedelta(seconds=int(td.get("expires_in") or 5184000))
            pages = await client.get(
                "https://graph.facebook.com/v21.0/me/accounts",
                params={"access_token": access_token},
            )
            if pages.status_code < 400 and pages.json().get("data"):
                first_page = pages.json()["data"][0]
                account_id = str(first_page.get("id") or account_id)
                access_token = str(first_page.get("access_token") or access_token)

        elif plat == "x":
            auth = (settings.x_client_id, settings.x_client_secret) if settings.x_client_secret else None
            tok_resp = await client.post(
                "https://api.twitter.com/2/oauth2/token",
                auth=auth,
                data={
                    "code": code,
                    "grant_type": "authorization_code",
                    "client_id": settings.x_client_id,
                    "redirect_uri": redirect_uri,
                    "code_verifier": pkce_verifier,
                },
            )
            tok_resp.raise_for_status()
            td = tok_resp.json()
            access_token = td["access_token"]
            refresh_token = td.get("refresh_token")
            expires_at = datetime.now(UTC) + timedelta(seconds=int(td.get("expires_in") or 7200))
            me = await client.get(
                "https://api.twitter.com/2/users/me",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if me.status_code < 400:
                account_id = str(me.json().get("data", {}).get("id") or account_id)

    existing = await session.scalar(
        select(TenantOAuthToken).where(
            TenantOAuthToken.tenant_id == tenant_id,
            TenantOAuthToken.platform == plat,
            TenantOAuthToken.platform_account_id == account_id,
        )
    )
    if existing:
        existing.encrypted_access_token = encrypt_secret(access_token)
        existing.encrypted_refresh_token = encrypt_secret(refresh_token) if refresh_token else None
        existing.expires_at = expires_at
        existing.status = "ACTIVE"
    else:
        session.add(
            TenantOAuthToken(
                tenant_id=tenant_id,
                platform=plat,
                platform_account_id=account_id,
                encrypted_access_token=encrypt_secret(access_token),
                encrypted_refresh_token=encrypt_secret(refresh_token) if refresh_token else None,
                expires_at=expires_at,
                status="ACTIVE",
            )
        )
    await session.commit()

    return RedirectResponse(url=f"{settings.frontend_base_url.rstrip('/')}/?connected={plat}")
