"""router_devices.lan_bypass: «Устройства без VPN» — the customer's picked LAN devices

Revision ID: d5e2b8f4a917
Revises: a4d7c2e9b6f3
Create Date: 2026-12-25

Nullable: an existing router stays exactly as it was (every device through VPN).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "d5e2b8f4a917"
down_revision = "a4d7c2e9b6f3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "router_devices",
        sa.Column(
            "lan_bypass",
            postgresql.JSONB(astext_type=sa.Text()).with_variant(sa.JSON(), "sqlite"),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("router_devices", "lan_bypass")
