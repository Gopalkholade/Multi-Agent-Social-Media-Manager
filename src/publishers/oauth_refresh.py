"""Automated OAuth 2.0 access-token refresh helpers for supported social platforms."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx

from src.core.config import get_settings


@dataclass
class RefreshedToken:
    access_token: str
    refresh_token: str | None
    expires_at: datetime | None


async def refresh_oauth_token(
    *,
    platform: str,
    access_token: str,
    refresh_token: str | None,
    http_client: httpx.AsyncClient | None = None,
) -> RefreshedToken | None:
    """Attempt to refresh an expiring OAuth token. Returns None if not configured or unsupported."""
    settings = get_settings()
    plat = platform.lower()

    close_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=20.0)
    try:
        if plat == "linkedin" and refresh_token and settings.linkedin_client_id and settings.linkedin_client_secret:
            resp = await client.post(
                "https://www.linkedin.com/oauth/v2/accessToken",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": settings.linkedin_client_id,
                    "client_secret": settings.linkedin_client_secret,
                },
            )
            if resp.status_code >= 400:
                return None
            data = resp.json()
            new_access = data.get("access_token")
            if not new_access:
                return None
            expires_in = int(data.get("expires_in") or 5184000)
            return RefreshedToken(
                access_token=new_access,
                refresh_token=data.get("refresh_token") or refresh_token,
                expires_at=datetime.now(UTC) + timedelta(seconds=expires_in),
            )

        if plat == "x" and refresh_token and settings.x_client_id:
            auth = (
                (settings.x_client_id, settings.x_client_secret)
                if settings.x_client_secret
                else None
            )
            resp = await client.post(
                "https://api.twitter.com/2/oauth2/token",
                auth=auth,
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": settings.x_client_id,
                },
            )
            if resp.status_code >= 400:
                return None
            data = resp.json()
            new_access = data.get("access_token")
            if not new_access:
                return None
            expires_in = int(data.get("expires_in") or 7200)
            return RefreshedToken(
                access_token=new_access,
                refresh_token=data.get("refresh_token") or refresh_token,
                expires_at=datetime.now(UTC) + timedelta(seconds=expires_in),
            )

        if plat == "facebook" and access_token and settings.facebook_app_id and settings.facebook_app_secret:
            resp = await client.get(
                "https://graph.facebook.com/v21.0/oauth/access_token",
                params={
                    "grant_type": "fb_exchange_token",
                    "client_id": settings.facebook_app_id,
                    "client_secret": settings.facebook_app_secret,
                    "fb_exchange_token": access_token,
                },
            )
            if resp.status_code >= 400:
                return None
            data = resp.json()
            new_access = data.get("access_token")
            if not new_access:
                return None
            expires_in = int(data.get("expires_in") or 5184000)
            return RefreshedToken(
                access_token=new_access,
                refresh_token=refresh_token,
                expires_at=datetime.now(UTC) + timedelta(seconds=expires_in),
            )

        return None
    except Exception:
        return None
    finally:
        if close_client:
            await client.aclose()
