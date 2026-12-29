"""SQLAlchemy 2.0 async ORM models."""
from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

JSONBCompat = JSONB().with_variant(JSON(), "sqlite")


def VectorCompat(dim: int = 1536) -> Any:
    """Use pgvector VECTOR(dim) on PostgreSQL and JSON float list on SQLite for tests."""
    return Vector(dim).with_variant(JSON(), "sqlite")


def _utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class Tenant(Base):
    __tablename__ = "tenants"

    tenant_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    service_tier: Mapped[str] = mapped_column(Text, nullable=False, default="LEAN")
    workspace_mode: Mapped[str] = mapped_column(Text, nullable=False, default="HITL_APPROVAL")
    tier_config: Mapped[dict[str, Any]] = mapped_column(JSONBCompat, nullable=False, default=dict)
    encrypted_byok_keys: Mapped[dict[str, str]] = mapped_column(
        JSONBCompat, nullable=False, default=dict
    )
    domain_profile: Mapped[dict[str, Any]] = mapped_column(JSONBCompat, nullable=False)
    style_dna: Mapped[dict[str, Any]] = mapped_column(JSONBCompat, nullable=False)
    compliance_profile: Mapped[dict[str, Any]] = mapped_column(JSONBCompat, nullable=False)
    monthly_budget_usd: Mapped[Decimal] = mapped_column(
        Numeric(10, 4), nullable=False, default=Decimal("5.0000")
    )
    current_month_spend_usd: Mapped[Decimal] = mapped_column(
        Numeric(10, 4), nullable=False, default=Decimal("0.0000")
    )
    telegram_chat_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    telegram_allowed_user_ids: Mapped[list[str]] = mapped_column(
        JSONBCompat, nullable=False, default=list
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    oauth_tokens: Mapped[list[TenantOAuthToken]] = relationship(
        back_populates="tenant", cascade="all, delete-orphan"
    )
    proof_artifacts: Mapped[list[ProofArtifact]] = relationship(
        back_populates="tenant", cascade="all, delete-orphan"
    )
    campaigns: Mapped[list[Campaign]] = relationship(
        back_populates="tenant", cascade="all, delete-orphan"
    )
    published_posts: Mapped[list[PublishedPost]] = relationship(
        back_populates="tenant", cascade="all, delete-orphan"
    )


class TenantOAuthToken(Base):
    __tablename__ = "tenant_oauth_tokens"
    __table_args__ = (
        UniqueConstraint("tenant_id", "platform", "platform_account_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("tenants.tenant_id", ondelete="CASCADE"), nullable=False
    )
    platform: Mapped[str] = mapped_column(Text, nullable=False)
    platform_account_id: Mapped[str] = mapped_column(Text, nullable=False)
    encrypted_access_token: Mapped[str] = mapped_column(Text, nullable=False)
    encrypted_refresh_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="ACTIVE")

    tenant: Mapped[Tenant] = relationship(back_populates="oauth_tokens")


class ProofArtifact(Base):
    __tablename__ = "proof_artifacts"

    artifact_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("tenants.tenant_id", ondelete="CASCADE"), nullable=False
    )
    title: Mapped[str] = mapped_column(Text, nullable=False)
    artifact_type: Mapped[str] = mapped_column(Text, nullable=False)
    source_uri: Mapped[str | None] = mapped_column(Text, nullable=True)
    content_text: Mapped[str] = mapped_column(Text, nullable=False)
    embedding: Mapped[list[float] | None] = mapped_column(VectorCompat(1536), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    tenant: Mapped[Tenant] = relationship(back_populates="proof_artifacts")


class Campaign(Base):
    __tablename__ = "campaigns"
    __table_args__ = (Index("idx_campaigns_tenant_status", "tenant_id", "status"),)

    campaign_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("tenants.tenant_id", ondelete="CASCADE"), nullable=False
    )
    raw_seed: Mapped[str] = mapped_column(Text, nullable=False)
    quality_boost: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    selected_targets: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONBCompat, nullable=False, default=list
    )
    attached_artifact_ids: Mapped[list[str]] = mapped_column(
        JSONBCompat, nullable=False, default=list
    )
    evidence_ledger: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONBCompat, nullable=False, default=list
    )
    selected_angle: Mapped[dict[str, Any] | None] = mapped_column(JSONBCompat, nullable=True)
    drafts: Mapped[dict[str, Any]] = mapped_column(JSONBCompat, nullable=False, default=dict)
    gate_reports: Mapped[dict[str, Any]] = mapped_column(JSONBCompat, nullable=False, default=dict)
    usd_spent: Mapped[Decimal] = mapped_column(
        Numeric(10, 4), nullable=False, default=Decimal("0.0000")
    )
    billing_source: Mapped[str] = mapped_column(Text, nullable=False, default="PLATFORM")
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="RUNNING")
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    scheduled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )

    tenant: Mapped[Tenant] = relationship(back_populates="campaigns")
    published_posts: Mapped[list[PublishedPost]] = relationship(
        back_populates="campaign", cascade="all, delete-orphan"
    )


class PublishedPost(Base):
    __tablename__ = "published_posts"
    __table_args__ = (
        Index("idx_published_posts_tenant_date", "tenant_id", "published_at"),
    )

    post_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("tenants.tenant_id", ondelete="CASCADE"), nullable=False
    )
    campaign_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("campaigns.campaign_id"), nullable=False
    )
    platform: Mapped[str] = mapped_column(Text, nullable=False)
    format_type: Mapped[str] = mapped_column(Text, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    external_post_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    published_copy: Mapped[str] = mapped_column(Text, nullable=False)
    content_embedding: Mapped[list[float] | None] = mapped_column(
        VectorCompat(1536), nullable=True
    )
    metrics_24h: Mapped[dict[str, Any] | None] = mapped_column(JSONBCompat, nullable=True)
    metrics_72h: Mapped[dict[str, Any] | None] = mapped_column(JSONBCompat, nullable=True)
    is_outlier_winner: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    published_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    tenant: Mapped[Tenant] = relationship(back_populates="published_posts")
    campaign: Mapped[Campaign] = relationship(back_populates="published_posts")


class CommentReply(Base):
    """Queued safe replies to incoming comments (HITL_REPLY_QUEUE)."""

    __tablename__ = "comment_replies"

    reply_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("tenants.tenant_id", ondelete="CASCADE"), nullable=False
    )
    platform: Mapped[str] = mapped_column(Text, nullable=False)
    comment_id: Mapped[str] = mapped_column(Text, nullable=False)
    comment_text: Mapped[str] = mapped_column(Text, nullable=False)
    suggested_reply: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="QUEUED")
    external_reply_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )
