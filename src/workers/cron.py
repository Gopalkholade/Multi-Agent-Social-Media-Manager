"""Scheduled cron jobs: 48h token expiry heartbeat + alert, and monthly FinOps reset."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from arq import cron
from sqlalchemy import select, update

from src.core.config import get_settings
from src.core.security import decrypt_secret, encrypt_secret
from src.db.models import Tenant, TenantOAuthToken
from src.db.session import get_session_factory
from src.publishers.oauth_refresh import refresh_oauth_token


async def scan_expiring_tokens(ctx: dict[str, Any] | None = None) -> dict[str, int]:
    """Auto-refresh expiring OAuth tokens when possible; otherwise flag EXPIRING_SOON and alert."""
    from src.api.telegram_bot import send_token_expiry_alert

    settings = get_settings()
    threshold = datetime.now(UTC) + timedelta(
        hours=settings.token_expiry_warning_hours
    )
    factory = get_session_factory()
    flagged = 0
    refreshed = 0
    alerted = 0

    async with factory() as session:
        rows = (
            await session.execute(
                select(TenantOAuthToken, Tenant)
                .join(Tenant, TenantOAuthToken.tenant_id == Tenant.tenant_id)
                .where(
                    TenantOAuthToken.status.in_(["ACTIVE", "EXPIRING_SOON"]),
                    TenantOAuthToken.expires_at.is_not(None),
                    TenantOAuthToken.expires_at <= threshold,
                )
            )
        ).all()
        for tok, tenant in rows:
            try:
                access = decrypt_secret(tok.encrypted_access_token)
                refresh = (
                    decrypt_secret(tok.encrypted_refresh_token)
                    if tok.encrypted_refresh_token
                    else None
                )
                renewed = await refresh_oauth_token(
                    platform=tok.platform,
                    access_token=access,
                    refresh_token=refresh,
                )
            except Exception:
                renewed = None

            if renewed is not None:
                tok.encrypted_access_token = encrypt_secret(renewed.access_token)
                if renewed.refresh_token:
                    tok.encrypted_refresh_token = encrypt_secret(renewed.refresh_token)
                tok.expires_at = renewed.expires_at
                tok.status = "ACTIVE"
                refreshed += 1
                continue

            if tok.status == "ACTIVE":
                tok.status = "EXPIRING_SOON"
                flagged += 1
                if tenant.telegram_chat_id:
                    try:
                        sent = await send_token_expiry_alert(
                            tenant.telegram_chat_id,
                            tok.platform,
                            tok.platform_account_id,
                            tok.expires_at.isoformat() if tok.expires_at else "soon",
                        )
                        if sent:
                            alerted += 1
                    except Exception:
                        pass
        if flagged or refreshed:
            await session.commit()

    out: dict[str, int] = {
        "flagged_expiring_soon": flagged,
        "telegram_alerts_sent": alerted,
    }
    if refreshed:
        out["refreshed"] = refreshed
    return out


async def reset_monthly_tenant_spend(ctx: dict[str, Any] | None = None) -> dict[str, int]:
    """Reset current_month_spend_usd to 0.0000 on the 1st of each month."""
    factory = get_session_factory()
    async with factory() as session:
        res = await session.execute(
            update(Tenant)
            .where(Tenant.current_month_spend_usd > Decimal("0.0000"))
            .values(current_month_spend_usd=Decimal("0.0000"))
        )
        await session.commit()
        return {"tenants_reset": int(res.rowcount or 0)}


check_expiring_tokens = cron(scan_expiring_tokens, hour=8, minute=0)
check_monthly_budget_reset = cron(reset_monthly_tenant_spend, day=1, hour=0, minute=5)
