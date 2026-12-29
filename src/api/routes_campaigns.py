"""Campaign submission (with quality_boost), HITL actions, and comment webhooks."""
from __future__ import annotations

import hashlib
import hmac
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.agents.moderator import classify_incoming_comment
from src.agents.state import PlatformTarget
from src.agents.strategy_evaluator import next_optimal_publish_time
from src.api.auth import AuthContext, enforce_tenant_scope, get_auth_context
from src.core.config import get_settings
from src.core.doc_extractor import read_upload_limited, validate_image_magic_bytes
from src.core.security import consume_replay_token, decrypt_secret
from src.db.models import (
    Campaign,
    CommentReply,
    ProofArtifact,
    PublishedPost,
    Tenant,
    TenantOAuthToken,
)
from src.db.session import get_db
from src.providers.registry import ProviderRegistry
from src.providers.storage import AssetStorage
from src.publishers.facebook import FacebookPublisher
from src.publishers.links import build_comment_url, build_post_url
from src.workers.queue import enqueue_arq_job
from src.workers.tasks import (
    PUBLISHERS,
    execute_campaign_for_session,
    publish_campaign_for_session,
    resume_campaign_for_session,
    summarize_failure_reason,
)

router = APIRouter(tags=["campaigns"])
# Platform-called webhook (no API key); mounted separately from protected routes.
webhooks_router = APIRouter(tags=["webhooks"])

_SAFE_DRAFT_KEY_RE = re.compile(r"^[a-z0-9_]{1,32}(?::[a-z0-9_]{1,32})?$")


def _validate_draft_key(draft_key: str) -> str:
    """Reject traversal sequences, path separators, control chars, and non-canonical draft keys."""
    if (
        not draft_key
        or ".." in draft_key
        or "/" in draft_key
        or "\\" in draft_key
        or not _SAFE_DRAFT_KEY_RE.fullmatch(draft_key)
    ):
        raise HTTPException(status_code=400, detail="Invalid draft key.")
    return draft_key


_EDITABLE_DRAFT_FIELDS = frozenset(
    {
        "platform",
        "format_type",
        "hook_variants",
        "body_copy",
        "first_comment",
        "thread_items",
        "hashtags",
        "title",
        "article_url",
        "cited_claim_ids",
        "wait_for_ready",
    }
)


def _sanitize_hitl_edited_drafts(
    existing_drafts: dict[str, Any] | None,
    edited_drafts: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Allow HITL copy edits while preserving server-controlled media_assets."""
    current = dict(existing_drafts or {})
    sanitized: dict[str, dict[str, Any]] = {}
    for key, raw_draft in edited_drafts.items():
        _validate_draft_key(key)
        base = dict(current.get(key) or {})
        preserved_media = list(base.get("media_assets") or [])
        updated = {k: v for k, v in raw_draft.items() if k in _EDITABLE_DRAFT_FIELDS}
        if base:
            merged = {**base, **updated}
        else:
            merged = updated
        merged["media_assets"] = preserved_media
        sanitized[key] = merged
    return sanitized


class CampaignCreateRequest(BaseModel):
    tenant_id: UUID
    raw_seed: str
    quality_boost: bool = False
    selected_targets: list[PlatformTarget] = Field(default_factory=list)
    attached_artifact_ids: list[UUID] = Field(default_factory=list)
    run_immediately: bool = False
    scheduled_at: datetime | None = None
    auto_schedule_best_time: bool = False
    stagger_minutes: int = 0


class CampaignHitlRequest(BaseModel):
    action: Literal["approve", "reject"]
    edited_drafts: dict[str, dict[str, Any]] | None = None


class CampaignRetryRequest(BaseModel):
    mode: Literal["auto", "publish", "full"] = "auto"
    run_immediately: bool = False


class CampaignBulkDeleteRequest(BaseModel):
    campaign_ids: list[UUID] = Field(..., min_length=1)


class CampaignDeleteResponse(BaseModel):
    deleted_ids: list[UUID]
    deleted_count: int


class CommentWebhookRequest(BaseModel):
    comment_id: str
    text: str


class CampaignResponse(BaseModel):
    campaign_id: UUID
    tenant_id: UUID
    raw_seed: str
    quality_boost: bool
    selected_targets: list[dict[str, Any]]
    attached_artifact_ids: list[str] = Field(default_factory=list)
    evidence_ledger: list[dict[str, Any]]
    selected_angle: dict[str, Any] | None
    drafts: dict[str, Any]
    gate_reports: dict[str, Any]
    usd_spent: float
    billing_source: str
    retry_count: int
    status: str
    failure_reason: str | None = None
    scheduled_at: datetime | None
    confirmation_message: str | None = None


class CampaignListResponse(BaseModel):
    tenant_id: UUID
    campaigns: list[CampaignResponse]


class PublishedPostAnalytics(BaseModel):
    post_id: UUID
    campaign_id: UUID
    platform: str
    format_type: str
    external_post_id: str | None
    post_url: str | None = None
    published_copy: str
    metrics_24h: dict[str, Any] | None
    metrics_72h: dict[str, Any] | None
    is_outlier_winner: bool


class TenantAnalyticsResponse(BaseModel):
    tenant_id: UUID
    published_posts: list[PublishedPostAnalytics]
    outlier_winner_ids: list[UUID]


def _resolve_failure_reason(c: Campaign) -> str | None:
    if c.failure_reason:
        return c.failure_reason
    if c.status != "FAILED":
        return None
    summarized = summarize_failure_reason(c.gate_reports)
    if summarized:
        return summarized
    gates = c.gate_reports or {}
    gates_ok = all(
        isinstance(gates.get(g), dict) and gates[g].get("passed") is True
        for g in ("audit", "legal", "penalizer", "moderator")
    )
    if c.drafts and gates_ok:
        return (
            "Publishing failed after approval (likely missing active OAuth token or "
            "platform API error — check Channels & Keys and retry)."
        )
    return "Campaign failed (see verification gates or worker logs)."


def _serialize_campaign(
    c: Campaign,
    *,
    confirmation_message: str | None = None,
) -> CampaignResponse:
    return CampaignResponse(
        campaign_id=c.campaign_id,
        tenant_id=c.tenant_id,
        raw_seed=c.raw_seed,
        quality_boost=c.quality_boost,
        selected_targets=c.selected_targets,
        attached_artifact_ids=list(c.attached_artifact_ids or []),
        evidence_ledger=c.evidence_ledger,
        selected_angle=c.selected_angle,
        drafts=c.drafts,
        gate_reports=c.gate_reports,
        usd_spent=float(c.usd_spent),
        billing_source=c.billing_source,
        retry_count=c.retry_count,
        status=c.status,
        failure_reason=_resolve_failure_reason(c),
        scheduled_at=c.scheduled_at,
        confirmation_message=confirmation_message,
    )


@router.post("/campaigns", response_model=CampaignResponse, status_code=status.HTTP_201_CREATED)
async def create_campaign(
    payload: CampaignCreateRequest,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> CampaignResponse:
    enforce_tenant_scope(auth, payload.tenant_id)
    tenant = await session.get(Tenant, payload.tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")

    attached_ids: list[str] = []
    if payload.attached_artifact_ids:
        unique_ids = list(dict.fromkeys(payload.attached_artifact_ids))
        valid_rows = (
            await session.execute(
                select(ProofArtifact.artifact_id).where(
                    ProofArtifact.tenant_id == tenant.tenant_id,
                    ProofArtifact.artifact_id.in_(unique_ids),
                )
            )
        ).scalars().all()
        valid_set = set(valid_rows)
        missing = [str(uid) for uid in unique_ids if uid not in valid_set]
        if missing:
            raise HTTPException(
                status_code=404,
                detail=f"Attached study document(s) not found for tenant: {', '.join(missing)}",
            )
        attached_ids = [str(uid) for uid in unique_ids]

    scheduled_at = payload.scheduled_at
    if payload.auto_schedule_best_time and scheduled_at is None:
        recent_posts = list(
            (
                await session.execute(
                    select(PublishedPost).where(PublishedPost.tenant_id == tenant.tenant_id).limit(50)
                )
            )
            .scalars()
            .all()
        )
        platforms = [t.platform for t in payload.selected_targets]
        scheduled_at = next_optimal_publish_time(recent_posts, platforms)

    initial_reports: dict[str, Any] = {}
    if payload.stagger_minutes > 0:
        initial_reports["stagger_minutes"] = int(payload.stagger_minutes)

    campaign = Campaign(
        tenant_id=tenant.tenant_id,
        raw_seed=payload.raw_seed,
        quality_boost=payload.quality_boost,
        selected_targets=[t.model_dump() for t in payload.selected_targets],
        attached_artifact_ids=attached_ids,
        gate_reports=initial_reports,
        status="SCHEDULED" if scheduled_at else "RUNNING",
        scheduled_at=scheduled_at,
    )
    session.add(campaign)
    await session.commit()
    await session.refresh(campaign)

    if scheduled_at:
        pass  # picked up later by check_scheduled_campaigns
    elif payload.run_immediately:
        await execute_campaign_for_session(session, campaign, tenant)
    else:
        await enqueue_arq_job("run_campaign_task", str(campaign.campaign_id))

    return _serialize_campaign(campaign)


@router.get("/tenants/{tenant_id}/campaigns", response_model=CampaignListResponse)
async def list_campaigns(
    tenant_id: UUID,
    status_filter: str | None = None,
    limit: int = 50,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> CampaignListResponse:
    enforce_tenant_scope(auth, tenant_id)
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")
    stmt = select(Campaign).where(Campaign.tenant_id == tenant_id)
    if status_filter:
        stmt = stmt.where(Campaign.status == status_filter)
    stmt = stmt.order_by(Campaign.created_at.desc()).limit(min(max(limit, 1), 200))
    rows = (await session.execute(stmt)).scalars().all()
    return CampaignListResponse(
        tenant_id=tenant_id, campaigns=[_serialize_campaign(c) for c in rows]
    )


@router.get("/tenants/{tenant_id}/analytics", response_model=TenantAnalyticsResponse)
async def get_tenant_analytics(
    tenant_id: UUID,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> TenantAnalyticsResponse:
    enforce_tenant_scope(auth, tenant_id)
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")
    stmt = (
        select(PublishedPost)
        .where(PublishedPost.tenant_id == tenant_id)
        .order_by(PublishedPost.published_at.desc())
    )
    posts = (await session.execute(stmt)).scalars().all()
    return TenantAnalyticsResponse(
        tenant_id=tenant_id,
        published_posts=[
            PublishedPostAnalytics(
                post_id=p.post_id,
                campaign_id=p.campaign_id,
                platform=p.platform,
                format_type=p.format_type,
                external_post_id=p.external_post_id,
                post_url=build_post_url(p.platform, p.external_post_id),
                published_copy=p.published_copy,
                metrics_24h=p.metrics_24h,
                metrics_72h=p.metrics_72h,
                is_outlier_winner=p.is_outlier_winner,
            )
            for p in posts
        ],
        outlier_winner_ids=[p.post_id for p in posts if p.is_outlier_winner],
    )


@router.get("/campaigns/{campaign_id}", response_model=CampaignResponse)
async def get_campaign(
    campaign_id: UUID,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> CampaignResponse:
    campaign = await session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaign not found")
    enforce_tenant_scope(auth, campaign.tenant_id)
    return _serialize_campaign(campaign)


@router.post("/campaigns/{campaign_id}/hitl", response_model=CampaignResponse)
async def process_hitl_decision(
    campaign_id: UUID,
    payload: CampaignHitlRequest,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> CampaignResponse:
    from src.api.telegram_bot import format_hitl_confirmation, send_hitl_confirmation

    campaign = await session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaign not found")
    enforce_tenant_scope(auth, campaign.tenant_id)
    tenant = await session.get(Tenant, campaign.tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")

    if payload.action == "reject":
        campaign.status = "FAILED"
        campaign.failure_reason = "Rejected by human reviewer (HITL)."
        await session.commit()
        await session.refresh(campaign)
        await resume_campaign_for_session(session, campaign, tenant, "reject")
        await session.refresh(campaign)
    else:
        if payload.edited_drafts:
            campaign.drafts = _sanitize_hitl_edited_drafts(
                campaign.drafts, payload.edited_drafts
            )
        campaign.status = "APPROVED"
        campaign.failure_reason = None
        await session.commit()
        await resume_campaign_for_session(session, campaign, tenant, "approve")
        await session.refresh(campaign)

    confirmation = format_hitl_confirmation(campaign, payload.action)
    if tenant.telegram_chat_id:
        try:
            await send_hitl_confirmation(tenant.telegram_chat_id, campaign, payload.action)
        except Exception:
            pass
    return _serialize_campaign(campaign, confirmation_message=confirmation)


async def _delete_campaigns_by_ids(
    session: AsyncSession,
    campaign_ids: list[UUID],
) -> list[UUID]:
    unique_ids = list(dict.fromkeys(campaign_ids))
    if not unique_ids:
        return []
    existing_rows = await session.execute(
        select(Campaign.campaign_id).where(Campaign.campaign_id.in_(unique_ids))
    )
    existing_ids = list(existing_rows.scalars().all())
    if not existing_ids:
        return []
    await session.execute(
        delete(PublishedPost).where(PublishedPost.campaign_id.in_(existing_ids))
    )
    await session.execute(
        delete(Campaign).where(Campaign.campaign_id.in_(existing_ids))
    )
    await session.commit()
    return existing_ids


@router.post("/campaigns/{campaign_id}/retry", response_model=CampaignResponse)
async def retry_campaign(
    campaign_id: UUID,
    payload: CampaignRetryRequest | None = None,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> CampaignResponse:
    req = payload or CampaignRetryRequest()
    campaign = await session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaign not found")
    enforce_tenant_scope(auth, campaign.tenant_id)
    if campaign.status != "FAILED":
        raise HTTPException(
            status_code=409,
            detail="Only FAILED campaigns can be retried.",
        )
    tenant = await session.get(Tenant, campaign.tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")

    gates = campaign.gate_reports or {}
    gates_passed = all(
        isinstance(gates.get(g), dict) and gates[g].get("passed") is True
        for g in ("audit", "legal", "penalizer", "moderator")
    )
    was_rejected = (campaign.failure_reason or "").startswith("Rejected by human reviewer")
    can_retry_publish = bool(campaign.drafts) and gates_passed and not was_rejected

    if req.mode == "publish" and not campaign.drafts:
        raise HTTPException(
            status_code=409,
            detail="Campaign has no generated drafts; use full retry instead.",
        )

    use_publish = req.mode == "publish" or (req.mode == "auto" and can_retry_publish)

    if use_publish:
        campaign.status = "APPROVED"
        campaign.failure_reason = None
        await session.commit()
        await publish_campaign_for_session(session, campaign, tenant)
        await session.refresh(campaign)
        msg = (
            f"Publish retry finished ({campaign.status})."
            if campaign.status in ("PUBLISHED", "APPROVED")
            else f"Publish retry failed: {campaign.failure_reason or 'check Channels & Keys'}"
        )
        return _serialize_campaign(campaign, confirmation_message=msg)

    campaign.status = "RUNNING"
    campaign.retry_count = 0
    campaign.failure_reason = None
    campaign.evidence_ledger = []
    campaign.selected_angle = None
    campaign.drafts = {}
    campaign.gate_reports = {}
    await session.commit()
    await session.refresh(campaign)

    if req.run_immediately:
        try:
            await execute_campaign_for_session(session, campaign, tenant)
        except Exception:
            await session.refresh(campaign)
            return _serialize_campaign(
                campaign,
                confirmation_message=f"Retry failed: {campaign.failure_reason or 'execution error'}",
            )
        return _serialize_campaign(
            campaign,
            confirmation_message=f"Campaign retried inline ({campaign.status}).",
        )

    await enqueue_arq_job("run_campaign_task", str(campaign.campaign_id))
    return _serialize_campaign(
        campaign, confirmation_message="Campaign queued for full pipeline retry."
    )


@router.delete("/campaigns/{campaign_id}", response_model=CampaignDeleteResponse)
async def delete_campaign(
    campaign_id: UUID,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> CampaignDeleteResponse:
    campaign = await session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaign not found")
    enforce_tenant_scope(auth, campaign.tenant_id)
    deleted = await _delete_campaigns_by_ids(session, [campaign_id])
    return CampaignDeleteResponse(deleted_ids=deleted, deleted_count=len(deleted))


@router.post("/campaigns/bulk-delete", response_model=CampaignDeleteResponse)
async def bulk_delete_campaigns(
    payload: CampaignBulkDeleteRequest,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> CampaignDeleteResponse:
    if not auth.is_admin:
        foreign = (
            await session.execute(
                select(Campaign.campaign_id).where(
                    Campaign.campaign_id.in_(payload.campaign_ids),
                    Campaign.tenant_id != auth.tenant_id,
                )
            )
        ).scalars().all()
        if foreign:
            raise HTTPException(
                status_code=403,
                detail="Cannot delete campaigns belonging to another tenant",
            )
    deleted = await _delete_campaigns_by_ids(session, payload.campaign_ids)
    return CampaignDeleteResponse(deleted_ids=deleted, deleted_count=len(deleted))


@router.post("/campaigns/{campaign_id}/drafts/{draft_key}/image", response_model=CampaignResponse)
async def upload_custom_draft_image(
    campaign_id: UUID,
    draft_key: str,
    file: UploadFile = File(...),
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> CampaignResponse:
    """Upload or replace the image asset on a campaign draft before publishing."""
    _validate_draft_key(draft_key)
    campaign = await session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaign not found")
    enforce_tenant_scope(auth, campaign.tenant_id)
    drafts = dict(campaign.drafts or {})
    if draft_key not in drafts:
        raise HTTPException(status_code=404, detail=f"Draft '{draft_key}' not found")

    raw_bytes = await read_upload_limited(file)
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Uploaded image is empty.")
    ext = Path(file.filename or "custom.png").suffix.lower()
    if ext not in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
        raise HTTPException(status_code=400, detail="Unsupported image format (.png, .jpg, .webp, .gif).")
    if not validate_image_magic_bytes(ext, raw_bytes):
        raise HTTPException(status_code=400, detail="File header does not match declared image format.")

    settings = get_settings()
    dest_dir = (Path(settings.local_assets_dir) / str(campaign_id)).resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)
    safe_name = f"custom_{draft_key.replace(':', '_')}{ext}"
    dest_path = (dest_dir / safe_name).resolve()
    if not dest_path.is_relative_to(dest_dir) or dest_path.parent != dest_dir:
        raise HTTPException(status_code=400, detail="Invalid destination asset path.")
    dest_path.write_bytes(raw_bytes)

    mime_map = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif"}
    mime = mime_map[ext]
    obj_key = f"tenants/{campaign.tenant_id}/campaigns/{campaign_id}/{safe_name}"
    public_url = AssetStorage().upload_file(dest_path, obj_key, mime)

    updated_draft = dict(drafts[draft_key])
    updated_draft["media_assets"] = [
        {
            "type": ext.lstrip("."),
            "path": str(dest_path),
            "mime_type": mime,
            "public_url": public_url,
            "filename": safe_name,
        }
    ]
    drafts[draft_key] = updated_draft
    campaign.drafts = drafts
    await session.commit()
    await session.refresh(campaign)
    return _serialize_campaign(campaign, confirmation_message=f"Updated visual on {draft_key}.")


@router.get("/campaigns/{campaign_id}/media/{filename}")
async def serve_campaign_media(
    campaign_id: UUID,
    filename: str,
    draft_key: str | None = Query(default=None),
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> FileResponse:
    campaign = await session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaign not found")
    enforce_tenant_scope(auth, campaign.tenant_id)
    if draft_key is not None:
        _validate_draft_key(draft_key)
    safe_leaf = Path(filename).name
    if Path(safe_leaf).suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".pdf", ".mp4"}:
        raise HTTPException(status_code=400, detail="Unsupported media type.")
    base_dir = (Path(get_settings().local_assets_dir) / str(campaign_id)).resolve()
    candidates: list[Path] = []
    if draft_key is not None:
        scoped = (base_dir / draft_key.replace(":", "_") / safe_leaf).resolve()
        if scoped.is_file() and scoped.is_relative_to(base_dir):
            candidates.append(scoped)
    if not candidates:
        candidates = [p for p in base_dir.rglob(safe_leaf) if p.is_file() and p.resolve().is_relative_to(base_dir)]
    if not candidates:
        raise HTTPException(status_code=404, detail="Media asset not found")
    return FileResponse(path=candidates[0])


@webhooks_router.get("/webhooks/comments/{tenant_id}/{platform}")
async def verify_comment_webhook(
    tenant_id: UUID,
    platform: str,
    hub_mode: str = Query(default="", alias="hub.mode"),
    hub_verify_token: str = Query(default="", alias="hub.verify_token"),
    hub_challenge: str = Query(default="", alias="hub.challenge"),
) -> Response:
    """Meta Graph API webhook hub.challenge verification endpoint."""
    secret = get_settings().comment_webhook_secret
    if not secret:
        raise HTTPException(status_code=503, detail="Comment webhook secret not configured")
    if hub_mode == "subscribe" and hmac.compare_digest(hub_verify_token, secret):
        return Response(content=hub_challenge, media_type="text/plain")
    raise HTTPException(status_code=403, detail="Invalid webhook verify token")


@webhooks_router.post("/webhooks/comments/{tenant_id}/{platform}")
async def handle_comment_webhook(
    tenant_id: UUID,
    platform: str,
    payload: CommentWebhookRequest,
    request: Request,
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    secret = get_settings().comment_webhook_secret
    if not secret:
        raise HTTPException(
            status_code=503, detail="Comment webhook secret not configured"
        )
    raw_body = await request.body()
    signature = request.headers.get("X-Webhook-Signature", "")
    expected = hmac.new(
        secret.encode("utf-8"), raw_body, hashlib.sha256
    ).hexdigest()
    if not signature or not hmac.compare_digest(signature, expected):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    ts_header = request.headers.get("X-Webhook-Timestamp")
    if ts_header is not None:
        try:
            ts_val = int(ts_header)
        except ValueError as exc:
            raise HTTPException(status_code=401, detail="Invalid webhook timestamp") from exc
        if abs(time.time() - ts_val) > 300:
            raise HTTPException(status_code=401, detail="Stale webhook timestamp")

    replay_digest = hashlib.sha256(raw_body).hexdigest()
    if not await consume_replay_token(
        "comment-webhook",
        f"{tenant_id}:{platform.lower()}:{replay_digest}",
        ttl_seconds=3600,
    ):
        raise HTTPException(status_code=409, detail="Duplicate webhook delivery rejected")

    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")

    providers = ProviderRegistry.resolve(
        service_tier=tenant.service_tier,
        tier_config=tenant.tier_config,
        encrypted_byok_keys=tenant.encrypted_byok_keys,
        monthly_budget_usd=float(tenant.monthly_budget_usd),
        current_month_spend_usd=float(tenant.current_month_spend_usd),
    )
    classification = await classify_incoming_comment(payload.text, providers)

    hidden = False
    queued_reply_id: str | None = None
    comment_url: str | None = None
    if classification["action"] == "HITL_REPLY_QUEUE":
        reply = CommentReply(
            tenant_id=tenant_id,
            platform=platform.lower(),
            comment_id=payload.comment_id,
            comment_text=payload.text,
            suggested_reply=classification.get("suggested_reply"),
        )
        session.add(reply)
        await session.commit()
        await session.refresh(reply)
        queued_reply_id = str(reply.reply_id)
        comment_url = build_comment_url(platform.lower(), payload.comment_id)
        if tenant.telegram_chat_id:
            from src.api.telegram_bot import send_comment_reply_alert

            try:
                await send_comment_reply_alert(tenant.telegram_chat_id, reply, comment_url)
            except Exception:
                pass

    if classification["action"] == "AUTO_HIDE" and platform.lower() == "facebook":
        tok = await session.scalar(
            select(TenantOAuthToken).where(
                TenantOAuthToken.tenant_id == tenant_id,
                TenantOAuthToken.platform == "facebook",
            )
        )
        if tok:
            fb = FacebookPublisher()
            hidden = await fb.hide_comment(
                payload.comment_id, decrypt_secret(tok.encrypted_access_token)
            )

    return {
        "comment_id": payload.comment_id,
        "platform": platform.lower(),
        "classification": classification,
        "hidden_via_api": hidden,
        "queued_reply_id": queued_reply_id,
        "comment_url": comment_url,
    }


class ReplyQueueItem(BaseModel):
    reply_id: UUID
    tenant_id: UUID
    platform: str
    comment_id: str
    comment_url: str | None = None
    comment_text: str
    suggested_reply: str | None
    status: str
    external_reply_id: str | None


class ReplyApprovalRequest(BaseModel):
    reply_text: str | None = None


@router.get("/tenants/{tenant_id}/reply-queue", response_model=list[ReplyQueueItem])
async def list_reply_queue(
    tenant_id: UUID,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> list[ReplyQueueItem]:
    enforce_tenant_scope(auth, tenant_id)
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")
    rows = (
        await session.execute(
            select(CommentReply)
            .where(CommentReply.tenant_id == tenant_id)
            .order_by(CommentReply.created_at.desc())
        )
    ).scalars().all()
    return [
        ReplyQueueItem(
            reply_id=r.reply_id,
            tenant_id=r.tenant_id,
            platform=r.platform,
            comment_id=r.comment_id,
            comment_url=build_comment_url(r.platform, r.comment_id),
            comment_text=r.comment_text,
            suggested_reply=r.suggested_reply,
            status=r.status,
            external_reply_id=r.external_reply_id,
        )
        for r in rows
    ]


@router.post("/replies/{reply_id}/approve", response_model=ReplyQueueItem)
async def approve_queued_reply(
    reply_id: UUID,
    payload: ReplyApprovalRequest,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> ReplyQueueItem:
    reply = await session.get(CommentReply, reply_id)
    if reply is None:
        raise HTTPException(status_code=404, detail="Queued reply not found")
    enforce_tenant_scope(auth, reply.tenant_id)
    if reply.status != "QUEUED":
        raise HTTPException(status_code=409, detail=f"Reply already {reply.status}")
    text = payload.reply_text or reply.suggested_reply
    if not text:
        raise HTTPException(status_code=400, detail="No reply text available")

    tok = await session.scalar(
        select(TenantOAuthToken).where(
            TenantOAuthToken.tenant_id == reply.tenant_id,
            TenantOAuthToken.platform == reply.platform,
            TenantOAuthToken.status.in_(["ACTIVE", "EXPIRING_SOON"]),
        )
    )
    if tok is None:
        raise HTTPException(status_code=409, detail="No active OAuth token for platform")
    publisher = PUBLISHERS.get(reply.platform)
    if publisher is None:
        raise HTTPException(status_code=400, detail=f"Unsupported platform {reply.platform}")

    external_id = await publisher.reply_to_comment(
        reply.comment_id, text, decrypt_secret(tok.encrypted_access_token)
    )
    if not external_id:
        reply.status = "FAILED"
        await session.commit()
        raise HTTPException(status_code=502, detail="Platform rejected reply")
    reply.external_reply_id = external_id
    reply.status = "SENT"
    await session.commit()
    await session.refresh(reply)
    return ReplyQueueItem(
        reply_id=reply.reply_id,
        tenant_id=reply.tenant_id,
        platform=reply.platform,
        comment_id=reply.comment_id,
        comment_text=reply.comment_text,
        suggested_reply=reply.suggested_reply,
        status=reply.status,
        external_reply_id=reply.external_reply_id,
    )


class StrategyReimplementRequest(BaseModel):
    mode: Literal["auto", "remix_winner", "reimplement_underperformer"] = "auto"
    run_immediately: bool = False


@router.get("/tenants/{tenant_id}/strategy")
async def get_tenant_strategy(
    tenant_id: UUID,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    from src.agents.strategy_evaluator import evaluate_and_adjust_strategy

    enforce_tenant_scope(auth, tenant_id)
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")
    return await evaluate_and_adjust_strategy(session, tenant, persist=False)


@router.post("/tenants/{tenant_id}/strategy/evaluate")
async def evaluate_tenant_strategy(
    tenant_id: UUID,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    from src.agents.strategy_evaluator import evaluate_and_adjust_strategy

    enforce_tenant_scope(auth, tenant_id)
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")
    return await evaluate_and_adjust_strategy(session, tenant, persist=True)


@router.post(
    "/tenants/{tenant_id}/strategy/reimplement/{post_id}",
    response_model=CampaignResponse,
    status_code=status.HTTP_201_CREATED,
)
async def reimplement_post(
    tenant_id: UUID,
    post_id: UUID,
    payload: StrategyReimplementRequest | None = None,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> CampaignResponse:
    from src.agents.strategy_evaluator import create_reimplemented_campaign

    enforce_tenant_scope(auth, tenant_id)
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")
    post = await session.get(PublishedPost, post_id)
    if post is None or post.tenant_id != tenant_id:
        raise HTTPException(status_code=404, detail="Published post not found")

    req = payload or StrategyReimplementRequest()
    campaign = await create_reimplemented_campaign(session, tenant, post, mode=req.mode)

    if req.run_immediately:
        await execute_campaign_for_session(session, campaign, tenant)
    else:
        await enqueue_arq_job("run_campaign_task", str(campaign.campaign_id))
    return _serialize_campaign(
        campaign,
        confirmation_message=f"Strategy re-implemented into campaign {campaign.campaign_id}.",
    )
