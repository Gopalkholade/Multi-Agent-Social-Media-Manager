"""Add per-tenant Telegram reviewer allow-list.

Revision ID: 0002_telegram_allowed_user_ids
Revises: 0001_initial_schema
Create Date: 2026-12-17
"""
from __future__ import annotations

from alembic import op

revision = "0002_telegram_allowed_user_ids"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE tenants "
        "ADD COLUMN telegram_allowed_user_ids JSONB NOT NULL DEFAULT '[]';"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE tenants DROP COLUMN IF EXISTS telegram_allowed_user_ids;")
