"""Paid-for trials are not trials: clear subscriptions.is_trial where a payment was made

Revision ID: c3a8e5f1d7b2
Revises: b7e3d9a2c5f1
Create Date: 2026-11-24

Router trials (router_onboarding) are granted with is_trial=True, and a paid renewal used to
leave the flag set (only a plan CHANGE cleared it). Paying customers then showed as «Пробная»
in the admin, were told «Пробный период до …» and got no carry-over on a plan change. The
code now clears the flag on a paid renewal; this fixes the subscriptions already affected:
is_trial -> false where a completed, non-test, non-zero subscription payment (new / renew /
change) for that very subscription was made after it was created. The transaction names its
subscription in ``pricing.subscription_id`` (set on fulfilment and by autopay).
"""

from __future__ import annotations

import datetime as dt
import json

import sqlalchemy as sa
from alembic import op

revision = "c3a8e5f1d7b2"
down_revision = "b7e3d9a2c5f1"
branch_labels = None
depends_on = None

# Enum(native_enum=False) columns store the member NAME.
_PAID_KINDS = ("NEW", "RENEW", "CHANGE")


def _as_dict(value: object) -> dict[str, object]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _as_dt(value: object) -> dt.datetime | None:
    if isinstance(value, dt.datetime):
        return value if value.tzinfo else value.replace(tzinfo=dt.UTC)
    if isinstance(value, str) and value:
        try:
            parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.UTC)
    return None


def upgrade() -> None:
    conn = op.get_bind()
    trials = {
        int(row[0]): (int(row[1]), _as_dt(row[2]))
        for row in conn.execute(
            sa.text("SELECT id, user_id, created_at FROM subscriptions WHERE is_trial = :trial"),
            {"trial": True},
        )
    }
    if not trials:
        return
    payments = conn.execute(
        sa.text(
            "SELECT user_id, pricing, purchase_type, completed_at, created_at FROM transactions "
            "WHERE type = :type AND status = :status AND amount_minor > :zero "
            "AND is_test = :test"
        ),
        {"type": "SUBSCRIPTION_PAYMENT", "status": "COMPLETED", "zero": 0, "test": False},
    ).all()
    paid: set[int] = set()
    for user_id, pricing, purchase_type, completed_at, created_at in payments:
        if purchase_type not in _PAID_KINDS:
            continue
        raw_id = _as_dict(pricing).get("subscription_id")
        try:
            sub_id = int(str(raw_id))
        except ValueError:
            continue
        trial = trials.get(sub_id)
        if trial is None or trial[0] != int(user_id):
            continue
        paid_at = _as_dt(completed_at) or _as_dt(created_at)
        if paid_at is None or (trial[1] is not None and paid_at < trial[1]):
            continue
        paid.add(sub_id)
    for sub_id in sorted(paid):
        conn.execute(
            sa.text("UPDATE subscriptions SET is_trial = :trial WHERE id = :id"),
            {"trial": False, "id": sub_id},
        )


def downgrade() -> None:
    # Data fix: which flags were set before is not recorded, and setting them back would
    # re-create the bug. Nothing to undo.
    pass
