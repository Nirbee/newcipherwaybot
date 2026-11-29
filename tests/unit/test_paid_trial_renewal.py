"""A paid renewal ends a trial; a free one (100% promo, gift days) keeps it a trial.

Field bug: router trials (router_onboarding grants the router plan with is_trial=True) that
the customer then paid for kept ``is_trial`` — the admin showed «Пробная», the bot said
«Пробный период до …» and a later plan change got no carry-over. Only a CHANGE cleared it.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
from pathlib import Path
from types import ModuleType

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.application.dto.pricing import PurchaseRequest
from src.application.services.payment import PaymentService
from src.application.services.pricing import PricingService
from src.application.services.purchase import PurchaseService
from src.application.services.referral import ReferralService
from src.application.services.remnawave import RemnawaveService
from src.application.services.subscription import SubscriptionService
from src.core.enums import Currency, PurchaseType, SubscriptionStatus, TransactionStatus
from src.infrastructure.database.uow import UnitOfWork
from src.infrastructure.taskiq.tasks import _autopay_one
from tests.factories import make_plan, make_user
from tests.fakes import FakeRemnawaveClient, RecordingEventBus
from tests.unit.test_autopay_card import _FAR_HORIZON, make_container


def _build() -> tuple[PurchaseService, PaymentService, SubscriptionService]:
    bus = RecordingEventBus()
    subs = SubscriptionService(RemnawaveService(FakeRemnawaveClient()))
    purchase = PurchaseService(PricingService(), subs, bus)
    return purchase, PaymentService(purchase, bus, ReferralService(bus)), subs


async def _trial(
    uow: UnitOfWork, subs: SubscriptionService, **user_fields: object
) -> tuple[int, int, int]:
    """A router-style trial: the paid plan itself, granted with is_trial=True.
    Returns (user_id, plan_id, subscription_id)."""
    async with uow:
        user = await make_user(uow, **user_fields)
        plan, _ = await make_plan(uow, price_minor=30000, days=30)
        await uow.commit()
        req = PurchaseRequest(
            user_id=user.id, plan_id=plan.id, duration_days=7, currency=Currency.RUB
        )
        sub = await subs.grant(uow, user=user, plan=plan, req=req, is_trial=True)
        await uow.commit()
        return user.id, plan.id, sub.id


def _renew_req(user_id: int, plan_id: int, sub_id: int) -> PurchaseRequest:
    return PurchaseRequest(
        user_id=user_id,
        plan_id=plan_id,
        duration_days=30,
        currency=Currency.RUB,
        purchase_type=PurchaseType.RENEW,
        subscription_id=sub_id,
    )


async def test_paid_renewal_of_a_trial_ends_the_trial(uow: UnitOfWork) -> None:
    purchase, payments, subs = _build()
    user_id, plan_id, sub_id = await _trial(uow, subs)
    async with uow:
        txn, quote = await purchase.start(uow, _renew_req(user_id, plan_id, sub_id))
        await uow.commit()
        payment_id = txn.payment_id
    assert quote.final.amount_minor > 0
    async with uow:
        assert (await uow.subscriptions.get(sub_id)).is_trial is True  # type: ignore[union-attr]
        await payments.process(uow, payment_id=payment_id, status=TransactionStatus.COMPLETED)
        await uow.commit()
    async with uow:
        sub = await uow.subscriptions.get(sub_id)
        assert sub is not None and sub.is_trial is False
        assert sub.expire_at is not None
        assert sub.expire_at > dt.datetime.now(dt.UTC) + dt.timedelta(days=36)  # 7 + 30


async def test_free_promo_renewal_keeps_the_trial(uow: UnitOfWork) -> None:
    """100% off: start() fulfils inline with amount 0 — no money came in, still a trial."""
    purchase, _payments, subs = _build()
    user_id, plan_id, sub_id = await _trial(uow, subs, personal_discount_pct=100)
    async with uow:
        txn, quote = await purchase.start(uow, _renew_req(user_id, plan_id, sub_id))
        await uow.commit()
    assert quote.is_free and txn.status is TransactionStatus.COMPLETED
    async with uow:
        sub = await uow.subscriptions.get(sub_id)
        assert sub is not None and sub.is_trial is True
        assert sub.expire_at is not None
        assert sub.expire_at > dt.datetime.now(dt.UTC) + dt.timedelta(days=36)  # renewed


async def test_gift_days_keep_the_trial(uow: UnitOfWork) -> None:
    """Admin «продлить» / promo / referral days call renew() without ``paid``."""
    _purchase, _payments, subs = _build()
    _user_id, _plan_id, sub_id = await _trial(uow, subs)
    async with uow:
        sub = await uow.subscriptions.get(sub_id)
        assert sub is not None
        await subs.renew(uow, sub, days=10)
        await uow.commit()
    async with uow:
        sub = await uow.subscriptions.get(sub_id)
        assert sub is not None and sub.is_trial is True


async def test_autopay_from_balance_ends_the_trial(session_factory: async_sessionmaker) -> None:
    container = make_container(session_factory)
    uow = UnitOfWork(session_factory)
    _user_id, _plan_id, sub_id = await _trial(uow, container.subscriptions, balance_minor=50000)
    async with uow:
        sub = await uow.subscriptions.get(sub_id)
        assert sub is not None
        # autopay skips TRIAL-status subs; a trial extended for free (renew() -> ACTIVE) still
        # carries is_trial and is due like any other
        sub.status = SubscriptionStatus.ACTIVE
        sub.autopay_enabled = True
        sub.autopay_period_days = 30
        await uow.commit()

    assert await _autopay_one(container, sub_id, _FAR_HORIZON) is True

    async with uow:
        sub = await uow.subscriptions.get(sub_id)
        assert sub is not None and sub.is_trial is False
        user = await uow.users.get(sub.user_id)
        assert user is not None and user.balance_minor == 50000 - 30000


# --- the data fix for subscriptions already affected (revision c3a8e5f1d7b2) -------------
# The suite builds its schema with create_all (no migrations), so the upgrade's raw SQL is
# exercised here directly on a throwaway sqlite.

_MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "src/infrastructure/database/migrations/versions/c3a8e5f1d7b2_paid_trials_are_not_trials.py"
)


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("paid_trials_are_not_trials", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_clears_only_trials_paid_for_after_creation() -> None:
    migration = _load_migration()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE subscriptions (id INTEGER PRIMARY KEY, user_id INTEGER, "
            "created_at VARCHAR(40), is_trial BOOLEAN)"
        )
        conn.exec_driver_sql(
            "CREATE TABLE transactions (id INTEGER PRIMARY KEY, user_id INTEGER, "
            "type VARCHAR(32), status VARCHAR(16), amount_minor INTEGER, is_test BOOLEAN, "
            "purchase_type VARCHAR(16), pricing TEXT, completed_at VARCHAR(40), "
            "created_at VARCHAR(40))"
        )
        created = "2026-10-01T10:00:00+00:00"
        conn.exec_driver_sql(
            "INSERT INTO subscriptions (id, user_id, created_at, is_trial) VALUES "
            f"(1, 10, '{created}', 1), "  # paid renew after creation -> cleared
            f"(2, 20, '{created}', 1), "  # only a 0-amount (100% promo) renew -> kept
            f"(3, 30, '{created}', 1), "  # only a test payment -> kept
            f"(4, 40, '{created}', 1), "  # payment names it but by another user -> kept
            f"(5, 50, '{created}', 1), "  # paid before this sub existed -> kept
            f"(6, 60, '{created}', 1), "  # pending payment -> kept
            f"(7, 70, '{created}', 0)"  # not a trial at all -> untouched
        )
        later, earlier = "2026-10-05T10:00:00+00:00", "2026-09-01T10:00:00+00:00"
        rows = [
            (10, "COMPLETED", 30000, 0, "RENEW", '{"subscription_id": 1}', later),
            (20, "COMPLETED", 0, 0, "RENEW", '{"subscription_id": 2}', later),
            (30, "COMPLETED", 30000, 1, "RENEW", '{"subscription_id": 3}', later),
            (99, "COMPLETED", 30000, 0, "RENEW", '{"subscription_id": 4}', later),
            (50, "COMPLETED", 30000, 0, "NEW", '{"subscription_id": 5}', earlier),
            (60, "PENDING", 30000, 0, "RENEW", '{"subscription_id": 6}', later),
            (10, "COMPLETED", 30000, 0, "RENEW", "{}", later),  # names no sub -> skipped
        ]
        for user_id, status, amount, is_test, ptype, pricing, completed_at in rows:
            conn.execute(
                sa.text(
                    "INSERT INTO transactions (user_id, type, status, amount_minor, is_test, "
                    "purchase_type, pricing, completed_at, created_at) VALUES (:u, "
                    "'SUBSCRIPTION_PAYMENT', :s, :a, :t, :p, :pr, :c, :c)"
                ),
                {
                    "u": user_id,
                    "s": status,
                    "a": amount,
                    "t": is_test,
                    "p": ptype,
                    "pr": pricing,
                    "c": completed_at,
                },
            )
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
        result = conn.exec_driver_sql("SELECT id, is_trial FROM subscriptions ORDER BY id").all()
    assert [(r[0], bool(r[1])) for r in result] == [
        (1, False),
        (2, True),
        (3, True),
        (4, True),
        (5, True),
        (6, True),
        (7, False),
    ]
