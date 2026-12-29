"""Tenant onboarding, tier upgrades, encrypted BYOK & OAuth storage, and proof artifacts."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.auth import (
    AuthContext,
    create_tenant_access_token,
    enforce_tenant_scope,
    get_auth_context,
)
from src.core.config import ServiceTier, WorkspaceMode
from src.core.doc_extractor import extract_text_from_upload, read_upload_limited
from src.core.security import encrypt_byok_keys, encrypt_secret
from src.db.models import ProofArtifact, Tenant, TenantOAuthToken
from src.db.session import get_db
from src.providers.llm_provider import deterministic_hash_embedding

router = APIRouter(prefix="/tenants", tags=["tenants"])


class TenantCreateRequest(BaseModel):
    name: str
    service_tier: ServiceTier = ServiceTier.LEAN
    workspace_mode: WorkspaceMode = WorkspaceMode.HITL_APPROVAL
    tier_config: dict[str, Any] = Field(default_factory=dict)
    domain_profile: dict[str, Any]
    style_dna: dict[str, Any]
    compliance_profile: dict[str, Any]
    monthly_budget_usd: float = 5.0
    telegram_chat_id: str | None = None
    telegram_allowed_user_ids: list[str] = Field(default_factory=list)


class TenantTierUpdateRequest(BaseModel):
    service_tier: ServiceTier | None = None
    workspace_mode: WorkspaceMode | None = None
    tier_config: dict[str, Any] | None = None
    monthly_budget_usd: float | None = None
    telegram_chat_id: str | None = None
    telegram_allowed_user_ids: list[str] | None = None


class ByokKeysRequest(BaseModel):
    keys: dict[str, str]


class OAuthTokenRequest(BaseModel):
    platform: str
    platform_account_id: str
    access_token: str
    refresh_token: str | None = None
    expires_at: datetime | None = None


class ProofArtifactCreateRequest(BaseModel):
    title: str
    artifact_type: str = "document"
    source_uri: str | None = None
    content_text: str
    embedding: list[float] | None = None


class TenantResponse(BaseModel):
    tenant_id: UUID
    name: str
    service_tier: str
    workspace_mode: str
    tier_config: dict[str, Any]
    configured_byok_providers: list[str]
    domain_profile: dict[str, Any]
    style_dna: dict[str, Any]
    compliance_profile: dict[str, Any]
    monthly_budget_usd: float
    current_month_spend_usd: float
    telegram_chat_id: str | None
    telegram_allowed_user_ids: list[str]


def _normalize_telegram_user_ids(ids: list[str] | None) -> list[str]:
    seen: list[str] = []
    for raw in ids or []:
        cleaned = str(raw).strip()
        if cleaned and cleaned not in seen:
            seen.append(cleaned)
    return seen


def _serialize_tenant(tenant: Tenant) -> TenantResponse:
    return TenantResponse(
        tenant_id=tenant.tenant_id,
        name=tenant.name,
        service_tier=tenant.service_tier,
        workspace_mode=tenant.workspace_mode,
        tier_config=tenant.tier_config,
        configured_byok_providers=sorted((tenant.encrypted_byok_keys or {}).keys()),
        domain_profile=tenant.domain_profile,
        style_dna=tenant.style_dna,
        compliance_profile=tenant.compliance_profile,
        monthly_budget_usd=float(tenant.monthly_budget_usd),
        current_month_spend_usd=float(tenant.current_month_spend_usd),
        telegram_chat_id=tenant.telegram_chat_id,
        telegram_allowed_user_ids=list(tenant.telegram_allowed_user_ids or []),
    )


@router.get("", response_model=list[TenantResponse])
async def list_tenants(
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> list[TenantResponse]:
    stmt = select(Tenant).order_by(Tenant.created_at.asc())
    if not auth.is_admin:
        stmt = stmt.where(Tenant.tenant_id == auth.tenant_id)
    rows = (await session.execute(stmt)).scalars().all()
    return [_serialize_tenant(t) for t in rows]


@router.post("", response_model=TenantResponse, status_code=status.HTTP_201_CREATED)
async def create_tenant(
    payload: TenantCreateRequest,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> TenantResponse:
    if not auth.is_admin:
        raise HTTPException(status_code=403, detail="Only platform admins can create workspaces")
    tenant = Tenant(
        name=payload.name,
        service_tier=payload.service_tier.value,
        workspace_mode=payload.workspace_mode.value,
        tier_config=payload.tier_config,
        domain_profile=payload.domain_profile,
        style_dna=payload.style_dna,
        compliance_profile=payload.compliance_profile,
        monthly_budget_usd=payload.monthly_budget_usd,
        telegram_chat_id=payload.telegram_chat_id,
        telegram_allowed_user_ids=_normalize_telegram_user_ids(payload.telegram_allowed_user_ids),
    )
    session.add(tenant)
    await session.commit()
    await session.refresh(tenant)
    return _serialize_tenant(tenant)


@router.get("/{tenant_id}", response_model=TenantResponse)
async def get_tenant(
    tenant_id: UUID,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> TenantResponse:
    enforce_tenant_scope(auth, tenant_id)
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")
    return _serialize_tenant(tenant)


@router.post("/{tenant_id}/access-token")
async def issue_tenant_access_token(
    tenant_id: UUID,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    enforce_tenant_scope(auth, tenant_id)
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")
    return {
        "tenant_id": str(tenant_id),
        "access_token": create_tenant_access_token(tenant_id),
        "token_type": "bearer",
    }


@router.patch("/{tenant_id}/tier", response_model=TenantResponse)
async def update_tenant_tier(
    tenant_id: UUID,
    payload: TenantTierUpdateRequest,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> TenantResponse:
    enforce_tenant_scope(auth, tenant_id)
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")
    if payload.service_tier is not None:
        tenant.service_tier = payload.service_tier.value
    if payload.workspace_mode is not None:
        tenant.workspace_mode = payload.workspace_mode.value
    if payload.tier_config is not None:
        tenant.tier_config = payload.tier_config
    if payload.monthly_budget_usd is not None:
        tenant.monthly_budget_usd = payload.monthly_budget_usd
    if payload.telegram_chat_id is not None:
        tenant.telegram_chat_id = payload.telegram_chat_id
    if payload.telegram_allowed_user_ids is not None:
        tenant.telegram_allowed_user_ids = _normalize_telegram_user_ids(payload.telegram_allowed_user_ids)
    await session.commit()
    await session.refresh(tenant)
    return _serialize_tenant(tenant)


@router.put("/{tenant_id}/byok", response_model=TenantResponse)
async def upsert_byok_keys(
    tenant_id: UUID,
    payload: ByokKeysRequest,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> TenantResponse:
    enforce_tenant_scope(auth, tenant_id)
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")
    existing = dict(tenant.encrypted_byok_keys or {})
    existing.update(encrypt_byok_keys(payload.keys))
    tenant.encrypted_byok_keys = existing
    await session.commit()
    await session.refresh(tenant)
    return _serialize_tenant(tenant)


@router.get("/{tenant_id}/oauth")
async def list_oauth_tokens(
    tenant_id: UUID,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    enforce_tenant_scope(auth, tenant_id)
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")
    rows = (
        await session.execute(
            select(TenantOAuthToken)
            .where(TenantOAuthToken.tenant_id == tenant_id)
            .order_by(TenantOAuthToken.platform.asc())
        )
    ).scalars().all()
    return [
        {
            "id": str(tok.id),
            "platform": tok.platform,
            "platform_account_id": tok.platform_account_id,
            "status": tok.status,
            "expires_at": tok.expires_at.isoformat() if tok.expires_at else None,
        }
        for tok in rows
    ]


@router.post("/{tenant_id}/oauth", status_code=status.HTTP_201_CREATED)
async def upsert_oauth_token(
    tenant_id: UUID,
    payload: OAuthTokenRequest,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    enforce_tenant_scope(auth, tenant_id)
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")

    existing = await session.scalar(
        select(TenantOAuthToken).where(
            TenantOAuthToken.tenant_id == tenant_id,
            TenantOAuthToken.platform == payload.platform.lower(),
            TenantOAuthToken.platform_account_id == payload.platform_account_id,
        )
    )
    enc_access = encrypt_secret(payload.access_token)
    enc_refresh = encrypt_secret(payload.refresh_token) if payload.refresh_token else None

    if existing:
        existing.encrypted_access_token = enc_access
        existing.encrypted_refresh_token = enc_refresh
        existing.expires_at = payload.expires_at
        existing.status = "ACTIVE"
        token_obj = existing
    else:
        token_obj = TenantOAuthToken(
            tenant_id=tenant_id,
            platform=payload.platform.lower(),
            platform_account_id=payload.platform_account_id,
            encrypted_access_token=enc_access,
            encrypted_refresh_token=enc_refresh,
            expires_at=payload.expires_at,
            status="ACTIVE",
        )
        session.add(token_obj)

    await session.commit()
    await session.refresh(token_obj)
    return {
        "id": str(token_obj.id),
        "platform": token_obj.platform,
        "platform_account_id": token_obj.platform_account_id,
        "status": token_obj.status,
    }


@router.get("/{tenant_id}/proof-artifacts")
async def list_proof_artifacts(
    tenant_id: UUID,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    enforce_tenant_scope(auth, tenant_id)
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")
    rows = (
        await session.execute(
            select(ProofArtifact)
            .where(ProofArtifact.tenant_id == tenant_id)
            .order_by(ProofArtifact.created_at.desc())
        )
    ).scalars().all()
    return [
        {
            "artifact_id": str(art.artifact_id),
            "title": art.title,
            "artifact_type": art.artifact_type,
            "source_uri": art.source_uri,
            "content_text": art.content_text,
            "created_at": art.created_at.isoformat(),
        }
        for art in rows
    ]


@router.post("/{tenant_id}/proof-artifacts", status_code=status.HTTP_201_CREATED)
async def add_proof_artifact(
    tenant_id: UUID,
    payload: ProofArtifactCreateRequest,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    enforce_tenant_scope(auth, tenant_id)
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")

    embedding = payload.embedding or deterministic_hash_embedding(payload.content_text)
    artifact = ProofArtifact(
        tenant_id=tenant_id,
        title=payload.title,
        artifact_type=payload.artifact_type,
        source_uri=payload.source_uri,
        content_text=payload.content_text,
        embedding=embedding,
    )
    session.add(artifact)
    await session.commit()
    await session.refresh(artifact)
    return {"artifact_id": str(artifact.artifact_id), "title": artifact.title}


@router.post("/{tenant_id}/proof-artifacts/upload", status_code=status.HTTP_201_CREATED)
async def upload_proof_artifact(
    tenant_id: UUID,
    file: UploadFile = File(...),
    title: str | None = Form(None),
    artifact_type: str = Form("document"),
    source_uri: str | None = Form(None),
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    enforce_tenant_scope(auth, tenant_id)
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")

    raw_bytes = await read_upload_limited(file)

    filename = file.filename or "study-document.txt"
    try:
        extracted_text = extract_text_from_upload(filename, raw_bytes)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    doc_title = (title or Path(filename).stem or filename).strip()
    embedding = deterministic_hash_embedding(extracted_text[:4000])
    artifact = ProofArtifact(
        tenant_id=tenant_id,
        title=doc_title,
        artifact_type=artifact_type.strip() or "document",
        source_uri=(source_uri or "").strip() or None,
        content_text=extracted_text,
        embedding=embedding,
    )
    session.add(artifact)
    await session.commit()
    await session.refresh(artifact)
    return {
        "artifact_id": str(artifact.artifact_id),
        "title": artifact.title,
        "artifact_type": artifact.artifact_type,
        "source_uri": artifact.source_uri,
        "content_text": artifact.content_text,
        "char_count": len(extracted_text),
        "created_at": artifact.created_at.isoformat(),
    }


@router.delete("/{tenant_id}/proof-artifacts/{artifact_id}")
async def delete_proof_artifact(
    tenant_id: UUID,
    artifact_id: UUID,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    enforce_tenant_scope(auth, tenant_id)
    artifact = await session.get(ProofArtifact, artifact_id)
    if artifact is None or artifact.tenant_id != tenant_id:
        raise HTTPException(status_code=404, detail="Proof artifact not found")
    await session.execute(
        delete(ProofArtifact).where(
            ProofArtifact.artifact_id == artifact_id,
            ProofArtifact.tenant_id == tenant_id,
        )
    )
    await session.commit()
    return {"deleted": True, "artifact_id": str(artifact_id)}


class VoiceCalibrateRequest(BaseModel):
    samples: list[str] = Field(..., min_length=1)


@router.post("/{tenant_id}/voice/calibrate")
async def calibrate_tenant_voice(
    tenant_id: UUID,
    payload: VoiceCalibrateRequest,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    from src.agents.voice_calibrator import calibrate_voice_from_samples
    from src.providers.registry import ProviderRegistry

    enforce_tenant_scope(auth, tenant_id)
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")

    try:
        providers = ProviderRegistry.resolve(
            service_tier=tenant.service_tier,
            tier_config=tenant.tier_config,
            encrypted_byok_keys=tenant.encrypted_byok_keys,
            monthly_budget_usd=float(tenant.monthly_budget_usd),
            current_month_spend_usd=float(tenant.current_month_spend_usd),
        )
    except Exception:
        providers = None

    try:
        calibrated = await calibrate_voice_from_samples(payload.samples, providers=providers)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    style = dict(tenant.style_dna or {})
    style["few_shot_samples"] = calibrated["few_shot_samples"]
    style["voice_profile"] = calibrated["voice_profile"]
    tenant.style_dna = style
    await session.commit()
    await session.refresh(tenant)
    return {
        "tenant_id": str(tenant_id),
        "style_dna": tenant.style_dna,
        "voice_profile": calibrated["voice_profile"],
    }


@router.get("/{tenant_id}/trends")
async def list_tenant_trends(
    tenant_id: UUID,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    enforce_tenant_scope(auth, tenant_id)
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")
    domain = tenant.domain_profile or {}
    return {
        "tenant_id": str(tenant_id),
        "updated_at": domain.get("trends_updated_at"),
        "suggestions": list(domain.get("trend_suggestions") or []),
    }


@router.post("/{tenant_id}/trends/scan")
async def scan_tenant_trends(
    tenant_id: UUID,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    from src.agents.trend_watcher import scan_trends_for_tenant
    from src.providers.registry import ProviderRegistry

    enforce_tenant_scope(auth, tenant_id)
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
    suggestions = await scan_trends_for_tenant(session, tenant, providers, max_suggestions=5)
    return {
        "tenant_id": str(tenant_id),
        "updated_at": (tenant.domain_profile or {}).get("trends_updated_at"),
        "suggestions": suggestions,
    }
