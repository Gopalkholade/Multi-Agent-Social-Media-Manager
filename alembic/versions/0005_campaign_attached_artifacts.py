"""Add attached_artifact_ids column to campaigns table.

Revision ID: 0005_campaign_attached_artifacts
Revises: 0004_campaign_failure_reason
Create Date: 2026-12-24 22:25:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005_campaign_attached_artifacts"
down_revision: str | None = "0004_campaign_failure_reason"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE campaigns ADD COLUMN attached_artifact_ids JSONB NOT NULL DEFAULT '[]'"
    )


def downgrade() -> None:
    op.drop_column("campaigns", "attached_artifact_ids")
