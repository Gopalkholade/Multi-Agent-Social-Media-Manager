"""Add failure_reason column to campaigns table.

Revision ID: 0004_campaign_failure_reason
Revises: 0003_reply_queue_and_scheduling
Create Date: 2026-12-24 22:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0004_campaign_failure_reason"
down_revision: str | None = "0003_reply_queue_and_scheduling"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("campaigns", sa.Column("failure_reason", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("campaigns", "failure_reason")
