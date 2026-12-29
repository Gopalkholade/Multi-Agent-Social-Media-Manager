"""Initial multi-tenant PostgreSQL + pgvector schema.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-07
"""
from __future__ import annotations

from alembic import op

revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute('CREATE EXTENSION IF NOT EXISTS "uuid-ossp";')
    op.execute('CREATE EXTENSION IF NOT EXISTS "vector";')

    op.execute(
        """
        CREATE TABLE tenants (
            tenant_id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            name TEXT NOT NULL,
            service_tier TEXT NOT NULL DEFAULT 'LEAN',
            workspace_mode TEXT NOT NULL DEFAULT 'HITL_APPROVAL',
            tier_config JSONB NOT NULL DEFAULT '{}',
            encrypted_byok_keys JSONB NOT NULL DEFAULT '{}',
            domain_profile JSONB NOT NULL,
            style_dna JSONB NOT NULL,
            compliance_profile JSONB NOT NULL,
            monthly_budget_usd NUMERIC(10, 4) NOT NULL DEFAULT 5.0000,
            current_month_spend_usd NUMERIC(10, 4) NOT NULL DEFAULT 0.0000,
            telegram_chat_id TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """
    )

    op.execute(
        """
        CREATE TABLE tenant_oauth_tokens (
            id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
            platform TEXT NOT NULL,
            platform_account_id TEXT NOT NULL,
            encrypted_access_token TEXT NOT NULL,
            encrypted_refresh_token TEXT,
            expires_at TIMESTAMPTZ,
            status TEXT NOT NULL DEFAULT 'ACTIVE',
            UNIQUE (tenant_id, platform, platform_account_id)
        );
        """
    )

    op.execute(
        """
        CREATE TABLE proof_artifacts (
            artifact_id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            artifact_type TEXT NOT NULL,
            source_uri TEXT,
            content_text TEXT NOT NULL,
            embedding VECTOR(1536),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """
    )

    op.execute(
        """
        CREATE TABLE campaigns (
            campaign_id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
            raw_seed TEXT NOT NULL,
            quality_boost BOOLEAN NOT NULL DEFAULT FALSE,
            selected_targets JSONB NOT NULL,
            evidence_ledger JSONB NOT NULL DEFAULT '[]',
            selected_angle JSONB,
            drafts JSONB NOT NULL DEFAULT '{}',
            gate_reports JSONB NOT NULL DEFAULT '{}',
            usd_spent NUMERIC(10, 4) NOT NULL DEFAULT 0.0000,
            billing_source TEXT NOT NULL DEFAULT 'PLATFORM',
            retry_count INT NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'RUNNING',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """
    )

    op.execute(
        """
        CREATE TABLE published_posts (
            post_id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
            campaign_id UUID NOT NULL REFERENCES campaigns(campaign_id),
            platform TEXT NOT NULL,
            format_type TEXT NOT NULL,
            idempotency_key TEXT UNIQUE NOT NULL,
            external_post_id TEXT,
            published_copy TEXT NOT NULL,
            content_embedding VECTOR(1536),
            metrics_24h JSONB,
            metrics_72h JSONB,
            is_outlier_winner BOOLEAN NOT NULL DEFAULT FALSE,
            published_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """
    )

    op.execute("CREATE INDEX idx_campaigns_tenant_status ON campaigns(tenant_id, status);")
    op.execute("CREATE INDEX idx_published_posts_tenant_date ON published_posts(tenant_id, published_at DESC);")
    op.execute(
        "CREATE INDEX idx_published_embedding ON published_posts USING ivfflat (content_embedding vector_cosine_ops) WITH (lists = 100);"
    )
    op.execute(
        "CREATE INDEX idx_proof_embedding ON proof_artifacts USING ivfflat (embedding vector_cosine_ops) WITH (lists = 100);"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS published_posts;")
    op.execute("DROP TABLE IF EXISTS campaigns;")
    op.execute("DROP TABLE IF EXISTS proof_artifacts;")
    op.execute("DROP TABLE IF EXISTS tenant_oauth_tokens;")
    op.execute("DROP TABLE IF EXISTS tenants;")
