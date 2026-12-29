"""FastAPI application entrypoint."""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
from contextlib import asynccontextmanager
from typing import Any

from aiogram import Bot
from aiogram.types import Update
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from src.api.auth import require_api_key
from src.api.routes_campaigns import router as campaigns_router
from src.api.routes_campaigns import webhooks_router
from src.api.routes_oauth import callback_router as oauth_callback_router
from src.api.routes_oauth import router as oauth_router
from src.api.routes_tenants import router as tenants_router
from src.api.telegram_bot import create_telegram_dispatcher
from src.core.config import get_settings
from src.core.security import (
    RateLimitStoreUnavailableError,
    ReplayStoreUnavailableError,
    consume_rate_limit_bucket,
    consume_replay_token,
)
from src.db.session import dispose_engine


@asynccontextmanager
async def lifespan(app: FastAPI):
    get_settings().validate_production_safety()
    yield
    await dispose_engine()


app = FastAPI(
    title="Multi-Tenant Autonomous Social Media Manager",
    version="0.1.0",
    lifespan=lifespan,
)


@app.exception_handler(ReplayStoreUnavailableError)
async def replay_store_unavailable_handler(
    request: Request, exc: ReplayStoreUnavailableError
) -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": str(exc)})


def _is_trusted_proxy(ip_str: str, trusted_entries: list[str]) -> bool:
    if not ip_str or not trusted_entries:
        return False
    try:
        ip_obj = ipaddress.ip_address(ip_str.strip())
    except ValueError:
        return ip_str.strip() in trusted_entries
    for entry in trusted_entries:
        cand = entry.strip()
        if not cand:
            continue
        try:
            if "/" in cand:
                if ip_obj in ipaddress.ip_network(cand, strict=False):
                    return True
            elif ip_obj == ipaddress.ip_address(cand):
                return True
        except ValueError:
            continue
    return False


def _resolve_client_ip(request: Request, trusted_proxies: list[str]) -> str:
    direct_ip = request.client.host if request.client else "unknown"
    if not _is_trusted_proxy(direct_ip, trusted_proxies):
        return direct_ip
    xff = request.headers.get("X-Forwarded-For", "")
    hops = [h.strip() for h in xff.split(",") if h.strip()]
    for hop in reversed(hops):
        if not _is_trusted_proxy(hop, trusted_proxies):
            return hop
    return hops[0] if hops else direct_ip


@app.middleware("http")
async def rate_limit_middleware(request: Request, call_next):
    settings = get_settings()
    direct_ip = request.client.host if request.client else "unknown"
    trusted_peer = _is_trusted_proxy(direct_ip, settings.trusted_proxies)
    rpm = settings.rate_limit_rpm
    if request.url.path != "/health" and rpm > 0:
        client_ip = _resolve_client_ip(request, settings.trusted_proxies)
        ip_digest = hashlib.sha256(client_ip.encode("utf-8")).hexdigest()
        try:
            request_count = await consume_rate_limit_bucket(ip_digest)
        except RateLimitStoreUnavailableError:
            return JSONResponse(
                status_code=503,
                content={"detail": "Rate limiting is temporarily unavailable."},
            )
        if request_count > rpm:
            return JSONResponse(
                status_code=429,
                content={"detail": "Rate limit exceeded. Try again in a minute."},
                headers={"Retry-After": "60"},
            )
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if not request.url.path.startswith(("/docs", "/redoc", "/openapi.json")):
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'none'; frame-ancestors 'none'; base-uri 'none'",
        )
    if (
        settings.app_env.lower() in ("production", "prod")
        or request.url.scheme == "https"
        or (trusted_peer and request.headers.get("X-Forwarded-Proto", "").lower() == "https")
    ):
        response.headers.setdefault(
            "Strict-Transport-Security",
            "max-age=31536000; includeSubDomains",
        )
    return response

app.add_middleware(
    CORSMiddleware,
    allow_origins=get_settings().cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

protected = [Depends(require_api_key)]
app.include_router(tenants_router, dependencies=protected)
app.include_router(campaigns_router, dependencies=protected)
app.include_router(oauth_router, dependencies=protected)
app.include_router(oauth_callback_router)
app.include_router(webhooks_router)

_telegram_dp = create_telegram_dispatcher()


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/webhooks/telegram")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
) -> dict[str, Any]:
    settings = get_settings()
    if not settings.telegram_webhook_secret:
        raise HTTPException(
            status_code=503,
            detail="Telegram webhook secret not configured",
        )
    if x_telegram_bot_api_secret_token is None or not hmac.compare_digest(
        x_telegram_bot_api_secret_token, settings.telegram_webhook_secret
    ):
        raise HTTPException(status_code=403, detail="Invalid Telegram webhook secret")
    if not settings.telegram_bot_token:
        raise HTTPException(status_code=503, detail="Telegram bot token not configured")

    body = await request.json()
    update = Update.model_validate(body)
    if not await consume_replay_token("telegram-webhook", str(update.update_id), ttl_seconds=86400):
        return {"ok": True, "deduplicated": True}
    bot = Bot(token=settings.telegram_bot_token)
    try:
        await _telegram_dp.feed_update(bot, update)
    finally:
        await bot.session.close()
    return {"ok": True}
