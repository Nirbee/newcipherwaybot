"""Promo calendar: the offer the announcement promises is really given at payment."""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest

from src.application.dto.pricing import PurchaseRequest
from src.application.services.holiday import (
    HolidayOffer,
    active_offers,
    message_text,
    msk_date,
    paid_count,
    window_start,
)
from src.application.services.pricing import PricingService
from src.application.services.purchase import PurchaseService
from src.application.services.remnawave import RemnawaveService
from src.application.services.subscription import SubscriptionService
from src.core.enums import Currency, HolidayRewardType, PurchaseType, TransactionStatus
from src.infrastructure.database.models.constructor import TrafficPack
from src.infrastructure.database.models.holiday import Holiday
from src.infrastructure.database.models.sale_campaign import SaleCampaign
from src.infrastructure.database.models.transaction import Transaction
from src.infrastructure.database.uow import UnitOfWork
from tests.factories import make_plan, make_user
from tests.fakes import FakeRemnawaveClient, RecordingEventBus

DISCOUNT, DAYS, BALANCE = (
    HolidayRewardType.DISCOUNT,
    HolidayRewardType.DAYS,
    HolidayRewardType.BALANCE,
)


def _purchase() -> PurchaseService:
    subs = SubscriptionService(RemnawaveService(FakeRemnawaveClient()))
    return PurchaseService(PricingService(), subs, RecordingEventBus())


async def _today(uow: UnitOfWork, kind: HolidayRewardType, value: int, **over: Any) -> Holiday:
    """An enabled holiday on today's MSK date."""
    day = msk_date()
    fields: dict[str, Any] = {"month": day.month, "day": day.day, "name": "Праздник", **over}
    return await uow.holidays.add(
        Holiday(enabled=True, reward_type=kind, value=value, results={}, **fields)
    )


def _req(user_id: int, plan_id: int, **over: Any) -> PurchaseRequest:
    return PurchaseRequest(
        user_id=user_id, plan_id=plan_id, duration_days=30, currency=Currency.RUB, **over
    )


async def _pay(purchase: PurchaseService, uow: UnitOfWork, txn: Transaction) -> None:
    await uow.transactions.transition_status(
        txn.payment_id, TransactionStatus.COMPLETED, (TransactionStatus.PENDING,)
    )
    await purchase.fulfill(uow, txn)
    await uow.commit()


async def _days_left(uow: UnitOfWork, user_id: int) -> int:
    sub = (await uow.subscriptions.active_for_user(user_id))[0]
    assert sub.expire_at is not None
    return round((sub.expire_at - dt.datetime.now(dt.UTC)).total_seconds() / 86400)


def _night(**over: Any) -> Holiday:
    fields: dict[str, Any] = {
        "month": 12,
        "day": 31,
        "name": "Новогодняя ночь",
        "enabled": True,
        "reward_type": DISCOUNT,
        "value": 20,
        "duration_days": 3,
        "results": {},
        **over,
    }
    return Holiday(**fields)


@pytest.mark.parametrize(
    ("today", "start"),
    [
        (dt.date(2026, 12, 30), None),
        (dt.date(2026, 12, 31), dt.date(2026, 12, 31)),
        (dt.date(2027, 1, 1), dt.date(2026, 12, 31)),
        (dt.date(2027, 1, 2), dt.date(2026, 12, 31)),
        (dt.date(2027, 1, 3), None),
    ],
)
def test_window_crosses_new_year(today: dt.date, start: dt.date | None) -> None:
    assert window_start(_night(), today) == start


def test_window_one_day_and_leap_day() -> None:
    assert window_start(_night(duration_days=1), dt.date(2027, 1, 1)) is None
    leap = _night(month=2, day=29, duration_days=1)
    assert window_start(leap, dt.date(2027, 3, 1)) is None
    assert window_start(leap, dt.date(2028, 2, 29)) == dt.date(2028, 2, 29)


def test_message_text() -> None:
    start = dt.date(2026, 12, 31)
    assert message_text(_night(), start) == (
        "🎉 Новогодняя ночь! Скидка 20% на покупку и продление VPN — до 2 января включительно."
    )
    assert message_text(_night(duration_days=1), start).endswith("— только сегодня.")
    assert "50 ₽" in message_text(_night(reward_type=BALANCE, value=5000), start)
    own = _night(text="{name}: минус {value}% {until}, {как есть}")
    assert message_text(own, start) == (
        "Новогодняя ночь: минус 20% до 2 января включительно, {как есть}"
    )


async def test_offers_follow_moscow_midnight(uow: UnitOfWork) -> None:
    async with uow:
        h = await uow.holidays.add(_night())
        await uow.holidays.add(_night(month=1, day=1, enabled=False, value=50))
        offer = [HolidayOffer(h.id, 2026, DISCOUNT, 20)]

        def at(*args: int) -> dt.datetime:
            return dt.datetime(*args, tzinfo=dt.UTC)  # type: ignore[arg-type,misc]

        assert await active_offers(uow, at(2026, 12, 30, 20, 59)) == []
        assert await active_offers(uow, at(2026, 12, 30, 21, 0)) == offer
        assert await active_offers(uow, at(2027, 1, 2, 20, 59)) == offer
        assert await active_offers(uow, at(2027, 1, 2, 21, 0)) == []


async def test_discount_is_charged_and_counted(uow: UnitOfWork) -> None:
    purchase = _purchase()
    async with uow:
        user = await make_user(uow, balance_minor=100000)
        plan, _ = await make_plan(uow, price_minor=20000)
        holiday = await _today(uow, DISCOUNT, 20)
        await uow.commit()

        _, quote = await purchase.checkout_from_balance(uow, _req(user.id, plan.id))
        await uow.commit()
        assert (quote.discount_pct, quote.final.amount_minor) == (20, 16000)
        assert user.balance_minor == 84000
        assert await _days_left(uow, user.id) == 30
        assert await paid_count(uow) == {(holiday.id, msk_date().year): 1}


async def test_bigger_discount_wins_and_keeps_the_other(uow: UnitOfWork) -> None:
    """Never a sum. The holiday one leaves the customer's one-shot and the sale's quota alone."""
    purchase = _purchase()
    async with uow:
        user = await make_user(uow, balance_minor=100000, purchase_discount_pct=5)
        plan, _ = await make_plan(uow, price_minor=20000)
        sale = await uow.sales.add(
            SaleCampaign(discount_pct=10, start_day=1, end_day=31, enabled=True)
        )
        holiday = await _today(uow, DISCOUNT, 20)
        await uow.commit()

        _, quote = await purchase.checkout_from_balance(uow, _req(user.id, plan.id))
        await uow.commit()
        assert quote.discount_pct == 20 and quote.sale_campaign_id is None
        assert user.purchase_discount_pct == 5 and sale.used_count == 0

        user.purchase_discount_pct = 50  # a win-back offer
        await uow.commit()
        _, quote = await purchase.checkout_from_balance(uow, _req(user.id, plan.id))
        await uow.commit()
        assert quote.discount_pct == 60 and quote.holidays == ()
        assert user.purchase_discount_pct == 0 and sale.used_count == 1
        assert await paid_count(uow) == {(holiday.id, msk_date().year): 1}


async def test_gift_days_once_per_customer(uow: UnitOfWork) -> None:
    purchase = _purchase()
    async with uow:
        user = await make_user(uow)
        plan, _ = await make_plan(uow, price_minor=20000)
        await _today(uow, DAYS, 10)
        await uow.commit()

        # two invoices opened during the promo, both promise the days; the second gets none
        first, quote = await purchase.start(uow, _req(user.id, plan.id))
        second, _ = await purchase.start(uow, _req(user.id, plan.id))
        assert quote.gift_days == 10 and quote.final.amount_minor == 20000
        await uow.commit()
        await _pay(purchase, uow, first)
        assert await _days_left(uow, user.id) == 40
        await _pay(purchase, uow, second)
        assert await _days_left(uow, user.id) == 70

        assert (await PricingService().quote(uow, _req(user.id, plan.id))).gift_days == 0
        other = await make_user(uow, telegram_id=222)
        assert (await PricingService().quote(uow, _req(other.id, plan.id))).gift_days == 10


async def test_gift_days_on_plan_change(uow: UnitOfWork) -> None:
    purchase = _purchase()
    async with uow:
        user = await make_user(uow, balance_minor=100000)
        plan_a, _ = await make_plan(uow, price_minor=20000)
        plan_b, _ = await make_plan(uow, code="b", price_minor=20000)
        await purchase.checkout_from_balance(uow, _req(user.id, plan_a.id))
        await _today(uow, DAYS, 10)
        await uow.commit()
        await purchase.checkout_from_balance(uow, _req(user.id, plan_b.id))
        await uow.commit()
        assert await _days_left(uow, user.id) == 70  # 30 bought + 30 carried over + 10


async def test_balance_gift_credited_after_payment(uow: UnitOfWork) -> None:
    purchase = _purchase()
    async with uow:
        user = await make_user(uow, balance_minor=0)
        plan, _ = await make_plan(uow, price_minor=20000)
        await _today(uow, BALANCE, 5000)
        await uow.commit()
        txn, quote = await purchase.start(uow, _req(user.id, plan.id))
        await uow.commit()
        assert quote.gift_balance_minor == 5000 and user.balance_minor == 0
        await _pay(purchase, uow, txn)
        assert user.balance_minor == 5000


@pytest.mark.parametrize("kind", [DAYS, BALANCE])
async def test_no_gifts_for_free_purchases(uow: UnitOfWork, kind: HolidayRewardType) -> None:
    """A zero-price plan must not farm days or balance."""
    purchase = _purchase()
    async with uow:
        user = await make_user(uow, balance_minor=0)
        plan, _ = await make_plan(uow, price_minor=0)
        await _today(uow, kind, 100)
        await uow.commit()
        _, quote = await purchase.start(uow, _req(user.id, plan.id))
        await uow.commit()
        assert quote.is_free and quote.holidays == ()
        assert await _days_left(uow, user.id) == 30 and user.balance_minor == 0


async def test_invoice_keeps_its_terms_after_the_promo(uow: UnitOfWork) -> None:
    purchase = _purchase()
    async with uow:
        user = await make_user(uow)
        plan, _ = await make_plan(uow, price_minor=20000)
        holiday = await _today(uow, DAYS, 10)
        txn, _ = await purchase.start(uow, _req(user.id, plan.id))
        holiday.enabled = False
        await uow.commit()
        await _pay(purchase, uow, txn)
        assert await _days_left(uow, user.id) == 40


async def test_traffic_topup_not_discounted(uow: UnitOfWork) -> None:
    async with uow:
        user = await make_user(uow)
        plan, _ = await make_plan(uow)
        pack = TrafficPack(gb=50, price_minor=10000, is_active=True)
        uow.session.add(pack)
        await _today(uow, DISCOUNT, 20)
        await uow.flush()
        req = _req(
            user.id, plan.id, purchase_type=PurchaseType.TRAFFIC_TOPUP, traffic_pack_id=pack.id
        )
        assert (await PricingService().quote(uow, req)).final.amount_minor == 10000


async def test_storewide_discount_for_guests(uow: UnitOfWork) -> None:
    async with uow:
        assert await PricingService().storewide_discount(uow) == 0
        await _today(uow, DISCOUNT, 20)
        assert await PricingService().storewide_discount(uow) == 20
        await uow.sales.add(SaleCampaign(discount_pct=30, start_day=1, end_day=31, enabled=True))
        assert await PricingService().storewide_discount(uow) == 30


async def test_refund_does_not_renew_the_gift(uow: UnitOfWork) -> None:
    purchase = _purchase()
    async with uow:
        user = await make_user(uow)
        plan, _ = await make_plan(uow, price_minor=20000)
        holiday = await _today(uow, DISCOUNT, 20)
        await uow.commit()
        txn, _ = await purchase.start(uow, _req(user.id, plan.id))
        await _pay(purchase, uow, txn)

        # the owner switches the same holiday to days: a discount buyer still gets them once
        holiday.reward_type, holiday.value = DAYS, 10
        await uow.commit()
        txn, quote = await purchase.start(uow, _req(user.id, plan.id))
        assert quote.gift_days == 10
        await _pay(purchase, uow, txn)
        await uow.transactions.transition_status(
            txn.payment_id, TransactionStatus.REFUNDED, (TransactionStatus.COMPLETED,)
        )
        await uow.commit()
        assert (await PricingService().quote(uow, _req(user.id, plan.id))).gift_days == 0


async def test_announcement_sent_once_with_button(
    uow: UnitOfWork, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.infrastructure.taskiq import tasks
    from tests.unit.test_winback import _container

    sent: list[tuple[int, str, Any]] = []

    class Bot:
        def __init__(self, token: str) -> None:
            self.session = self

        async def close(self) -> None: ...

        async def send_message(self, chat_id: int, text: str, reply_markup: Any = None) -> None:
            sent.append((chat_id, text, reply_markup))

    container = _container(uow)
    now = dt.datetime(2026, 12, 31, 10, 2, tzinfo=dt.UTC)  # MSK wall clock
    monkeypatch.setattr(tasks, "get_container", lambda: container)
    monkeypatch.setattr(tasks, "_msk_now", lambda: now)
    monkeypatch.setattr("aiogram.Bot", Bot)
    async with uow:
        h = await uow.holidays.add(_night())
        await uow.holidays.add(_night(month=1, day=1, name="Новый год"))
        await make_user(uow, telegram_id=1)
        await make_user(uow, telegram_id=2, bot_blocked_at=now)
        await uow.commit()

    assert await tasks.send_holiday_promos() == 1
    assert await tasks.send_holiday_promos() == 0  # the next tick
    [(chat_id, text, markup)] = sent
    assert chat_id == 1 and "до 2 января включительно" in text
    assert markup.inline_keyboard[0][0].text == "Продлить"
    async with uow:
        row = await uow.holidays.get(h.id)
        assert row is not None and row.results == {"2026": {"sent": 1}}
