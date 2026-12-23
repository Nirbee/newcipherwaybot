"""Promo calendar («Календарь акций»): which holiday offers are live and who has used them.

An offer runs from 00:00 MSK of the holiday's date for ``duration_days`` calendar days, so a
three-day «Новогодняя ночь» covers 31.12, 01.01 and 02.01. PricingService puts the live offers
on the quote, the purchase freezes them in ``Transaction.pricing["holidays"]``, and fulfilment
hands out what was promised there — an invoice opened during the promo keeps its terms.

* discount — not added to the customer's own discounts: the bigger of the two is applied;
* days / balance — a gift for a PAID purchase, once per customer per holiday and year.
"""

from __future__ import annotations

import datetime as dt
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import String, cast, select

from src.core.enums import HolidayRewardType, TransactionStatus, TransactionType
from src.infrastructure.database.models.holiday import Holiday
from src.infrastructure.database.models.transaction import Transaction

if TYPE_CHECKING:
    from src.infrastructure.database.uow import UnitOfWork

MSK = dt.timezone(dt.timedelta(hours=3))

# Upper bounds per reward type — a typo must not give the VPN away.
MAX_REWARD: dict[HolidayRewardType, int] = {
    HolidayRewardType.DISCOUNT: 90,  # %
    HolidayRewardType.DAYS: 365,
    HolidayRewardType.BALANCE: 1_000_000,  # minor units = 10 000 ₽
}
MAX_DURATION_DAYS = 31

_MONTHS = (
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)

DEFAULT_TEXTS: dict[HolidayRewardType, str] = {
    HolidayRewardType.DISCOUNT: "🎉 {name}! Скидка {value}% на покупку и продление VPN — {until}.",
    HolidayRewardType.DAYS: (
        "🎉 {name}! Дарим дни VPN при покупке или продлении: +{value} дн. — {until}."
    ),
    HolidayRewardType.BALANCE: (
        "🎉 {name}! Дарим {value} ₽ на баланс за покупку или продление VPN — {until}."
    ),
}


@dataclass(frozen=True, slots=True)
class HolidayOffer:
    """One live promo; ``year`` is the year its window started in."""

    holiday_id: int
    year: int
    reward_type: HolidayRewardType
    value: int  # % / days / minor units

    def snapshot(self) -> dict[str, Any]:
        return {
            "id": self.holiday_id,
            "year": self.year,
            "type": self.reward_type.value,
            "value": self.value,
        }


def msk_date(now: dt.datetime | None = None) -> dt.date:
    return (now or dt.datetime.now(dt.UTC)).astimezone(MSK).date()


def window_start(holiday: Holiday, today: dt.date) -> dt.date | None:
    """The date the holiday's window covering ``today`` started on, or None when it is not on.
    The previous year is looked at too: a window opened on 31.12 is still on in January."""
    for year in (today.year, today.year - 1):
        try:
            start = dt.date(year, holiday.month, holiday.day)
        except ValueError:  # 29 February
            continue
        if 0 <= (today - start).days < max(1, holiday.duration_days):
            return start
    return None


def until_phrase(start: dt.date, duration_days: int) -> str:
    if duration_days <= 1:
        return "только сегодня"
    end = start + dt.timedelta(days=duration_days - 1)
    return f"до {end.day} {_MONTHS[end.month - 1]} включительно"


def value_text(reward_type: HolidayRewardType, value: int) -> str:
    """The number as customers see it (balance is stored in minor units)."""
    if reward_type is not HolidayRewardType.BALANCE:
        return str(value)
    return str(value // 100) if value % 100 == 0 else f"{value / 100:.2f}"


def message_text(holiday: Holiday, start: dt.date) -> str:
    """The announcement: the owner's text or the default one, placeholders filled in."""
    text = (holiday.text or "").strip() or DEFAULT_TEXTS[holiday.reward_type]
    return (
        text.replace("{name}", holiday.name)
        .replace("{value}", value_text(holiday.reward_type, holiday.value))
        .replace("{until}", until_phrase(start, holiday.duration_days))
    )


async def active_offers(uow: UnitOfWork, now: dt.datetime | None = None) -> list[HolidayOffer]:
    """The live offers, at most one per reward type (the biggest) when windows overlap."""
    today = msk_date(now)
    best: dict[HolidayRewardType, HolidayOffer] = {}
    for h in await uow.holidays.enabled():
        start = window_start(h, today)
        if start is None or h.value <= 0:
            continue
        value = min(h.value, MAX_REWARD[h.reward_type])
        known = best.get(h.reward_type)
        if known is None or value > known.value:
            best[h.reward_type] = HolidayOffer(h.id, start.year, h.reward_type, value)
    return list(best.values())


async def not_used_yet(
    uow: UnitOfWork,
    user_id: int,
    offers: Iterable[HolidayOffer],
    *,
    exclude_transaction_id: int | None = None,
) -> list[HolidayOffer]:
    """Drop the gifts (days / balance) this customer already got for the same holiday and year.
    Discounts always stay. At fulfilment call it under the user's row lock."""
    offers = list(offers)
    if all(o.reward_type is HolidayRewardType.DISCOUNT for o in offers):
        return offers
    stmt = select(Transaction.pricing).where(
        Transaction.user_id == user_id,
        Transaction.type == TransactionType.SUBSCRIPTION_PAYMENT,
        # a refunded purchase used its gift too, or buy + refund would repeat it
        Transaction.status.in_((TransactionStatus.COMPLETED, TransactionStatus.REFUNDED)),
    )
    if exclude_transaction_id is not None:
        stmt = stmt.where(Transaction.id != exclude_transaction_id)
    used = {
        (g.holiday_id, g.year)
        for pricing in await uow.session.scalars(stmt)
        for g in offers_from_snapshot(pricing, key="holidays_granted")
        if g.reward_type is not HolidayRewardType.DISCOUNT
    }
    return [
        o
        for o in offers
        if o.reward_type is HolidayRewardType.DISCOUNT or (o.holiday_id, o.year) not in used
    ]


async def paid_count(uow: UnitOfWork) -> dict[tuple[int, int], int]:
    """(holiday id, year) -> completed purchases that got the offer."""
    rows = await uow.session.scalars(
        select(Transaction.pricing).where(
            Transaction.type == TransactionType.SUBSCRIPTION_PAYMENT,
            Transaction.status == TransactionStatus.COMPLETED,
            cast(Transaction.pricing, String).contains("holidays_granted"),
        )
    )
    return Counter(
        (o.holiday_id, o.year)
        for pricing in rows
        for o in offers_from_snapshot(pricing, key="holidays_granted")
    )


def offers_from_snapshot(
    pricing: dict[str, Any] | None, *, key: str = "holidays"
) -> list[HolidayOffer]:
    return [
        HolidayOffer(int(o["id"]), int(o["year"]), HolidayRewardType(o["type"]), int(o["value"]))
        for o in (pricing or {}).get(key) or []
    ]
