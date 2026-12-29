"""Add comment_replies queue and campaign scheduling column.

Revision ID: 0003_reply_queue_and_scheduling
Revises: 0002_telegram_allowed_user_ids
Create Date: 2026-12-17
"""
from __future__ import annotations

from alembic import op

revision = "0003_reply_queue_and_scheduling"
down_revision = "0002_telegram_allowed_user_ids"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE campaigns ADD COLUMN scheduled_at TIMESTAMPTZ;"
    )
    op.execute(
        """
        CREATE TABLE comment_replies (
            reply_id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
            platform TEXT NOT NULL,
            comment_id TEXT NOT NULL,
            comment_text TEXT NOT NULL,
            suggested_reply TEXT,
            status TEXT NOT NULL DEFAULT 'QUEUED',
            external_reply_id TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """
    )
    op.execute(
        "CREATE INDEX idx_comment_replies_tenant_status "
        "ON comment_replies(tenant_id, status);"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS comment_replies;")
    op.execute("ALTER TABLE campaigns DROP COLUMN IF EXISTS scheduled_at;")
