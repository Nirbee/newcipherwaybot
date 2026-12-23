"""Paid money is delivered exactly once.

* One one-shot discount frozen in several open invoices buys ONE period at that price; the other
  payments go to the wallet in full.
* A renewal whose DB transaction was rolled back after the panel write is not added twice.
* Charged Telegram Stars are delivered whatever error the first attempt hit.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy.dialects.postgresql.asyncpg import AsyncAdapt_asyncpg_dbapi
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.application.dto.pricing import PurchaseRequest
from src.application.services.bot_config import BotConfigService
from src.application.services.clients import pull_from_panel
from src.application.services.panel_ledger import PanelExpiryLedger
from src.application.services.payment import PaymentService
from src.application.services.pricing import PricingService
from src.application.services.purchase import DISCOUNT_SPENT_NOTE, PurchaseService
from src.application.services.referral import ReferralService
from src.application.services.remnawave import RemnawaveService
from src.application.services.resync import RemnawaveResyncService
from src.application.services.subscription import SubscriptionService
from src.bot.handlers import purchase as handlers
from src.core.enums import (
    Currency,
    PaymentGatewayType,
    PurchaseType,
    TransactionStatus,
    TransactionType,
)
from src.core.exceptions import PurchaseError, RemnawaveTransientError
from src.infrastructure.database.dao.subscription import SubscriptionDAO
from src.infrastructure.database.models.subscription import Subscription
from src.infrastructure.database.models.transaction import Transaction
from src.infrastructure.database.models.user import User
from src.infrastructure.database.uow import UnitOfWork
from src.infrastructure.taskiq import tasks
from src.infrastructure.taskiq.broker import is_transient_infra
from src.web.routes.panel import _apply_user_event
from tests.factories import make_plan, make_user
from tests.fakes import FakeRemnawaveClient, RecordingEventBus

PRICE = 20000


class FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def set(self, key: str, value: str, **_: Any) -> bool:
        self.store[key] = value
        return True

    async def delete(self, key: str) -> None:
        self.store.pop(key, None)


class Notifier:
    def __init__(self) -> None:
        self.users: list[str] = []
        self.admins: list[str] = []

    async def notify_user(self, _tg: int, text: str) -> None:
        self.users.append(text)

    async def notify_admins(self, text: str, **_: Any) -> None:
        self.admins.append(text)


@pytest.fixture
def box(session_factory: async_sessionmaker) -> SimpleNamespace:
    panel, bus, redis = FakeRemnawaveClient(), RecordingEventBus(), FakeRedis()
    subscriptions = SubscriptionService(
        RemnawaveService(panel),
        PanelExpiryLedger(redis),  # type: ignore[arg-type]
    )
    pricing = PricingService()
    purchase = PurchaseService(pricing, subscriptions, bus)
    return SimpleNamespace(
        pricing=pricing,
        panel=panel,
        redis=redis,
        subscriptions=subscriptions,
        purchase=purchase,
        payments=PaymentService(purchase, bus, ReferralService(bus)),
        notifier=Notifier(),
        uow=lambda: UnitOfWork(session_factory),
    )


async def _seed(box: SimpleNamespace, **user_fields: Any) -> PurchaseRequest:
    async with box.uow() as uow:
        user = await make_user(uow, **user_fields)
        plan, _ = await make_plan(uow, price_minor=PRICE)
        await uow.commit()
    return PurchaseRequest(
        user_id=user.id, plan_id=plan.id, duration_days=30, currency=Currency.RUB
    )


async def _invoice(box: SimpleNamespace, req: PurchaseRequest, **fields: Any) -> UUID:
    async with box.uow() as uow:
        txn, _ = await box.purchase.start(uow, req)
        for name, value in fields.items():
            setattr(txn, name, value)
        await uow.commit()
        return txn.payment_id


async def _pay(box: SimpleNamespace, payment_id: UUID, *, commit: bool = True) -> None:
    async with box.uow() as uow:
        await box.payments.process(uow, payment_id=payment_id, status=TransactionStatus.COMPLETED)
        if commit:
            await uow.commit()


async def _state(box: SimpleNamespace, req: PurchaseRequest) -> tuple[User, Subscription]:
    async with box.uow() as uow:
        user = await uow.users.get(req.user_id)
        assert user is not None
        [sub] = await uow.subscriptions.active_for_user(user.id)
        return user, sub


def _days(sub: Subscription) -> int:
    assert sub.expire_at is not None
    return round((sub.expire_at - dt.datetime.now(dt.UTC)).total_seconds() / 86400)


# --- the one-shot discount ------------------------------------------------------------


async def test_one_discount_buys_one_period(box: SimpleNamespace) -> None:
    req = await _seed(box, purchase_discount_pct=50)
    first, second = await _invoice(box, req), await _invoice(box, req)
    await _pay(box, first)
    await _pay(box, second)

    user, sub = await _state(box, req)
    assert _days(sub) == 30
    assert user.balance_minor == PRICE // 2  # nothing of the second payment is lost
    async with box.uow() as uow:
        txn = await uow.transactions.get_by_payment_id(second)
        assert txn is not None
        assert txn.type is TransactionType.DEPOSIT and txn.purchase_type is None
        assert txn.pricing["discount_spent"] and txn.pricing["subscription_id"] is None

    await _pay(box, second)  # a repeated webhook credits nothing more
    assert (await _state(box, req))[0].balance_minor == PRICE // 2

    await tasks._notify_paid(box, second)
    assert DISCOUNT_SPENT_NOTE in box.notifier.users[-1]


async def test_a_new_offer_does_not_revive_an_old_invoice(box: SimpleNamespace) -> None:
    req = await _seed(box, purchase_discount_pct=50)
    first, second = await _invoice(box, req), await _invoice(box, req)
    await _pay(box, first)
    async with box.uow() as uow:
        user = await uow.users.get(req.user_id)
        assert user is not None and user.purchase_discount_pct == 0
        user.purchase_discount_pct = 55  # the next win-back step
        await uow.commit()
    await _pay(box, second)
    user, sub = await _state(box, req)
    assert _days(sub) == 30 and user.balance_minor == PRICE // 2
    assert user.purchase_discount_pct == 55  # the new offer is untouched


async def test_replaced_discount_still_honours_the_open_invoice(box: SimpleNamespace) -> None:
    req = await _seed(box, purchase_discount_pct=50)
    invoice = await _invoice(box, req)
    async with box.uow() as uow:
        user = await uow.users.get(req.user_id)
        assert user is not None
        user.purchase_discount_pct = 10  # a promo code replaced it; the 50 % was never used
        await uow.commit()
    await _pay(box, invoice)
    user, sub = await _state(box, req)
    assert _days(sub) == 30 and user.balance_minor == 0


async def test_full_price_invoices_are_all_delivered(box: SimpleNamespace) -> None:
    req = await _seed(box)
    first, second = await _invoice(box, req), await _invoice(box, req)
    async with box.uow() as uow:
        user = await uow.users.get(req.user_id)
        assert user is not None
        user.purchase_discount_pct = 50  # granted after both invoices were made
        await uow.commit()
    await _pay(box, first)
    await _pay(box, second)
    user, sub = await _state(box, req)
    assert _days(sub) == 60 and user.balance_minor == 0
    assert user.purchase_discount_pct == 50  # not in the price -> not spent


async def test_a_full_discount_gives_one_free_period(
    box: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    req = await _seed(box, purchase_discount_pct=100)
    async with box.uow() as uow:
        quoted_before = await box.pricing.quote(uow, req)
    await _invoice(box, req)

    async def stale(*_: Any) -> Any:
        return quoted_before

    monkeypatch.setattr(box.pricing, "quote", stale)
    with pytest.raises(PurchaseError):
        await _invoice(box, req)
    assert _days((await _state(box, req))[1]) == 30


async def test_without_a_balance_the_subscription_is_delivered(box: SimpleNamespace) -> None:
    box.purchase._config = BotConfigService()
    req = await _seed(box, purchase_discount_pct=50)
    first, second = await _invoice(box, req), await _invoice(box, req)
    async with box.uow() as uow:
        await box.purchase._config.set_values(uow, {"BALANCE_ENABLED": False})
        await uow.commit()
    await _pay(box, first)
    await _pay(box, second)
    user, sub = await _state(box, req)
    assert _days(sub) == 60 and user.balance_minor == 0


# --- rolled back after the panel write ------------------------------------------------


async def test_retry_after_a_rollback_renews_once(box: SimpleNamespace) -> None:
    req = await _seed(box)
    await _pay(box, await _invoice(box, req))
    invoice = await _invoice(box, req)
    await _pay(box, invoice, commit=False)
    await _pay(box, invoice, commit=False)
    await _pay(box, invoice)
    _, sub = await _state(box, req)
    assert _days(sub) == 60
    assert box.panel.users[sub.remnawave_uuid].expire_at == sub.expire_at

    await _pay(box, await _invoice(box, req))  # the next real purchase still adds up
    assert _days((await _state(box, req))[1]) == 90


async def test_panel_timeout_after_the_write_was_applied(
    box: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    req = await _seed(box)
    await _pay(box, await _invoice(box, req))
    invoice = await _invoice(box, req)
    real = box.panel.update_user

    async def applied_but_timed_out(*args: Any) -> None:
        await real(*args)
        raise RemnawaveTransientError("timeout")

    monkeypatch.setattr(box.panel, "update_user", applied_but_timed_out)
    with pytest.raises(RemnawaveTransientError):
        await _pay(box, invoice)
    monkeypatch.setattr(box.panel, "update_user", real)
    await _pay(box, invoice)
    assert _days((await _state(box, req))[1]) == 60


async def test_two_writes_in_one_rolled_back_transaction(box: SimpleNamespace) -> None:
    """A purchase plus the referral days: both steps are undone, not only the last."""
    req = await _seed(box)
    await _pay(box, await _invoice(box, req))
    invoice = await _invoice(box, req)

    async def attempt(*, commit: bool) -> None:
        async with box.uow() as uow:
            await box.payments.process(uow, payment_id=invoice, status=TransactionStatus.COMPLETED)
            [sub] = await uow.subscriptions.active_for_user(req.user_id)
            await box.subscriptions.renew(uow, sub, days=7)
            if commit:
                await uow.commit()

    await attempt(commit=False)
    await attempt(commit=True)
    assert _days((await _state(box, req))[1]) == 67


async def test_owner_extension_in_the_panel_still_counts(box: SimpleNamespace) -> None:
    req = await _seed(box)
    await _pay(box, await _invoice(box, req))
    _, sub = await _state(box, req)
    panel_user = box.panel.users[sub.remnawave_uuid]
    box.panel.users[sub.remnawave_uuid] = dataclasses.replace(
        panel_user, expire_at=panel_user.expire_at + dt.timedelta(days=100)
    )
    invoice = await _invoice(box, req)
    await _pay(box, invoice, commit=False)
    await _pay(box, invoice)
    assert _days((await _state(box, req))[1]) == 160


async def test_hourly_pull_skips_an_uncommitted_renewal(box: SimpleNamespace) -> None:
    req = await _seed(box)
    await _pay(box, await _invoice(box, req))
    invoice = await _invoice(box, req)
    await _pay(box, invoice, commit=False)

    async def pull() -> int:
        async with box.uow() as uow:
            report = await pull_from_panel(
                uow,
                await box.panel.list_users(),
                dt.datetime.now(dt.UTC),
                service_patterns=(),
                confirmed_expiry=box.subscriptions.confirmed_expiry,
            )
            await uow.commit()
            return len(report.changed)

    assert await pull() == 0
    await _pay(box, invoice)
    _, sub = await _state(box, req)
    assert _days(sub) == 60

    panel_user = box.panel.users[sub.remnawave_uuid]  # a real extension is still taken over
    box.panel.users[sub.remnawave_uuid] = dataclasses.replace(
        panel_user, expire_at=panel_user.expire_at + dt.timedelta(days=5)
    )
    assert await pull() == 1
    assert _days((await _state(box, req))[1]) == 65


async def test_plan_change_ignores_an_uncommitted_renewal(box: SimpleNamespace) -> None:
    req = await _seed(box)
    await _pay(box, await _invoice(box, req))
    await _pay(box, await _invoice(box, req), commit=False)
    async with box.uow() as uow:
        [sub] = await uow.subscriptions.active_for_user(req.user_id)
        await box.subscriptions.push_limits(uow, sub)
        await uow.commit()
    _, sub = await _state(box, req)
    assert _days(sub) == 30
    assert box.panel.users[sub.remnawave_uuid].expire_at == sub.expire_at


async def test_plan_change_keeps_committed_renewals(box: SimpleNamespace) -> None:
    req = await _seed(box)
    for _ in range(4):
        await _pay(box, await _invoice(box, req))
    async with box.uow() as uow:
        plan, _ = await make_plan(uow, code="other", price_minor=99900)
        user = await uow.users.get(req.user_id)
        [sub] = await uow.subscriptions.active_for_user(req.user_id)
        other = dataclasses.replace(req, plan_id=plan.id)
        await box.subscriptions.change(uow, sub, user=user, plan=plan, req=other)
        await uow.commit()
    assert _days((await _state(box, req))[1]) == 120


async def test_a_payment_next_to_another_write_keeps_its_days(box: SimpleNamespace) -> None:
    """A promo code / the nightly sweep loaded the subscription before a payment committed."""
    req = await _seed(box)
    await _pay(box, await _invoice(box, req))
    async with box.uow() as uow:
        [stale] = await uow.subscriptions.active_for_user(req.user_id)
        await _pay(box, await _invoice(box, req))
        assert _days(stale) == 30
        await box.subscriptions.renew(uow, stale, days=7)
        await uow.commit()
    assert _days((await _state(box, req))[1]) == 67


async def test_nightly_sweep_keeps_a_payment_made_meanwhile(
    box: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    req = await _seed(box)
    await _pay(box, await _invoice(box, req))
    pending = [await _invoice(box, req)]
    real = box.panel.get_user

    async def get_user(ref: Any) -> Any:
        if pending:
            await _pay(box, pending.pop())
        return await real(ref)

    monkeypatch.setattr(box.panel, "get_user", get_user)
    async with box.uow() as uow:
        await RemnawaveResyncService(box.panel, box.subscriptions).resync(uow)
        await uow.commit()
    _, sub = await _state(box, req)
    assert _days(sub) == 60
    assert box.panel.users[sub.remnawave_uuid].expire_at == sub.expire_at


async def test_panel_webhook_does_not_confirm_an_uncommitted_renewal(
    box: SimpleNamespace,
) -> None:
    req = await _seed(box)
    await _pay(box, await _invoice(box, req))
    invoice = await _invoice(box, req)
    await _pay(box, invoice, commit=False)

    async def echo(shift: int = 0) -> None:
        _, sub = await _state(box, req)
        expire = box.panel.users[sub.remnawave_uuid].expire_at + dt.timedelta(days=shift)
        payload = {
            "uuid": str(sub.remnawave_uuid),
            "username": sub.panel_username,
            "status": "ACTIVE",
            "shortUuid": "abc",
            "expireAt": expire.isoformat(),
            "subscriptionUrl": sub.subscription_url,
        }
        assert await _apply_user_event(box, "user.modified", payload)  # type: ignore[arg-type]

    await echo()
    assert _days((await _state(box, req))[1]) == 30
    await _pay(box, invoice)
    assert _days((await _state(box, req))[1]) == 60
    await echo(shift=5)  # the owner extended it in the panel
    assert _days((await _state(box, req))[1]) == 65


async def test_a_long_outage_does_not_lose_the_first_step(box: SimpleNamespace) -> None:
    ledger = PanelExpiryLedger(box.redis)
    bot = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    written = bot + dt.timedelta(days=30)
    await ledger.note(1, before=bot, target=written)
    for minute in range(1, 300):  # the panel is down: each retry aims a little later
        await ledger.note(1, before=None, target=written + dt.timedelta(minutes=minute))
    assert await ledger.confirmed(1, bot=bot, panel=written) == bot


async def test_grace_does_not_land_on_top_of_a_payment(
    box: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    box.bot_config = BotConfigService()
    monkeypatch.setattr(tasks, "get_container", lambda: box)
    req = await _seed(box)
    await _pay(box, await _invoice(box, req))
    async with box.uow() as uow:
        await box.bot_config.set_values(uow, {"GRACE_ENABLED": True, "GRACE_DAYS": 2})
        [sub] = await uow.subscriptions.active_for_user(req.user_id)
        ended = dt.datetime.now(dt.UTC) - dt.timedelta(hours=1)
        await box.subscriptions.set_expiry(uow, sub, expire_at=ended)
        await uow.commit()
    pending = [await _invoice(box, req)]
    real = SubscriptionDAO.grace_candidates

    async def listed_then_paid(self: SubscriptionDAO, *args: Any, **kwargs: Any) -> Any:
        rows = await real(self, *args, **kwargs)
        await _pay(box, pending.pop())
        return rows

    monkeypatch.setattr(SubscriptionDAO, "grace_candidates", listed_then_paid)
    assert await tasks.apply_grace() == 0
    _, sub = await _state(box, req)
    assert _days(sub) == 30 and sub.grace_until is None
    assert box.panel.users[sub.remnawave_uuid].expire_at == sub.expire_at


async def test_redis_down_does_not_stop_a_renewal(box: SimpleNamespace) -> None:
    async def down(*_: Any, **__: Any) -> None:
        raise ConnectionError("redis")

    box.redis.get = box.redis.set = down
    req = await _seed(box)
    await _pay(box, await _invoice(box, req))
    await _pay(box, await _invoice(box, req))
    assert _days((await _state(box, req))[1]) == 60


# --- Telegram Stars -------------------------------------------------------------------


def _db_error(sqlstate: str) -> DBAPIError:
    orig = AsyncAdapt_asyncpg_dbapi.Error("db")
    orig.sqlstate = orig.pgcode = sqlstate  # type: ignore[attr-defined]
    return DBAPIError("UPDATE", {}, orig)


def test_deadlock_is_transient() -> None:
    assert is_transient_infra(_db_error("40P01"))
    assert is_transient_infra(_db_error("40001"))
    assert not is_transient_infra(_db_error("23505"))  # a unique violation won't heal


class Kicker:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    async def kiq(self, *args: Any) -> None:
        self.calls.append(args)


async def test_any_error_after_the_charge_is_retried(
    box: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    req = await _seed(box)
    invoice = await _invoice(box, req)
    kicker, answers = Kicker(), []
    monkeypatch.setattr(tasks, "process_payment", kicker)

    async def deadlock(*_: Any, **__: Any) -> bool:
        raise _db_error("40P01")

    monkeypatch.setattr(box.payments, "process", deadlock)

    async def answer(text: str, **_: Any) -> None:
        answers.append(text)

    message = SimpleNamespace(
        successful_payment=SimpleNamespace(
            invoice_payload=str(invoice), telegram_payment_charge_id="charge-1"
        ),
        answer=answer,
    )
    async with box.uow() as uow:
        user = await uow.users.get(req.user_id)
    await handlers.successful_payment(message, box, user)  # type: ignore[arg-type]

    assert kicker.calls == [(str(invoice), "completed")]
    assert "автоматически" in answers[0]
    async with box.uow() as uow:
        now = dt.datetime.now(dt.UTC)
        hour = dt.timedelta(hours=1)
        [stuck] = await uow.transactions.list_stuck_stars(
            older_than=now + hour, newer_than=now - hour
        )
        assert stuck.payment_id == invoice and stuck.external_id == "charge-1"


async def test_reconciler_picks_up_charged_stars_only(
    box: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    req = await _seed(box)
    now = dt.datetime.now(dt.UTC)
    old = {"created_at": now - dt.timedelta(days=40), "updated_at": now - dt.timedelta(minutes=5)}
    paid = await _invoice(box, req, external_id="c1", payment_method="telegram_stars", **old)
    await _invoice(box, req, **old)  # opened, never paid
    await _invoice(box, req, external_id="g1", gateway_type=PaymentGatewayType.MANUAL, **old)
    kicker = Kicker()
    monkeypatch.setattr(tasks, "process_payment", kicker)
    await tasks._reconcile_pending(box, 30)  # type: ignore[arg-type]
    assert kicker.calls == [(str(paid), "completed")]


async def test_stars_invoice_with_a_spent_discount_is_refused_before_the_charge(
    box: SimpleNamespace,
) -> None:
    req = await _seed(box, purchase_discount_pct=50)
    first, second = await _invoice(box, req), await _invoice(box, req)

    async def checkout(payment_id: UUID) -> bool:
        result: list[bool] = []

        async def answer(ok: bool, error_message: str | None = None) -> None:
            result.append(ok)

        query = SimpleNamespace(invoice_payload=str(payment_id), answer=answer)
        await handlers.pre_checkout(query, box)  # type: ignore[arg-type]
        return result == [True]

    assert await checkout(first)
    await _pay(box, first)
    assert not await checkout(second)
    charged = await _invoice(box, req, external_id="c1", payment_method="telegram_stars")
    assert not await checkout(charged)  # no second charge while the delivery is retried


async def test_balance_autopay_records_when_it_was_paid(box: SimpleNamespace) -> None:
    req = await _seed(box, purchase_discount_pct=50, balance_minor=PRICE)
    invoice = await _invoice(box, req)
    async with box.uow() as uow:
        user = await uow.users.get(req.user_id)
        plan = await uow.plans.get(req.plan_id)
        assert user is not None and plan is not None
        sub = await box.subscriptions.grant(uow, user=user, plan=plan, req=req)
        sub.autopay_enabled, sub.autopay_period_days = True, 30
        await uow.commit()
    assert await tasks._autopay_one(box, sub.id, dt.datetime(2099, 1, 1, tzinfo=dt.UTC))
    async with box.uow() as uow:
        [txn] = await uow.transactions.list(purchase_type=PurchaseType.RENEW)
        assert isinstance(txn, Transaction) and txn.completed_at is not None
    await _pay(box, invoice)  # the discount went into the autopay
    user, sub = await _state(box, req)
    assert _days(sub) == 60 and user.balance_minor == PRICE
