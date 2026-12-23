"""holidays: how many days the offer is on + the owner's own announcement text

Revision ID: a4d7c2e9b6f3
Revises: c3a8e5f1d7b2
Create Date: 2026-12-23
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "a4d7c2e9b6f3"
down_revision = "c3a8e5f1d7b2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "holidays", sa.Column("duration_days", sa.Integer(), nullable=False, server_default="1")
    )
    op.add_column("holidays", sa.Column("text", sa.String(length=1000), nullable=True))


def downgrade() -> None:
    op.drop_column("holidays", "text")
    op.drop_column("holidays", "duration_days")
