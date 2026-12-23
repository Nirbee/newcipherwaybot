"""Admin «Календарь акций»: validation, preview, and the price a guest sees on the site."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from typing import Any

import httpx

from src.application.dto.pricing import PurchaseRequest
from src.application.services.holiday import msk_date
from src.core.enums import Currency, HolidayRewardType, PlanCategory, TransactionType
from src.infrastructure.database.models.holiday import Holiday
from src.infrastructure.database.models.transaction import Transaction
from tests.factories import make_plan, make_user
from tests.integration.test_admin_api import ApiTestContainer, _login, client  # noqa: F401

URL = "/api/admin/holidays"


async def test_calendar_validation_and_preview(
    client: tuple[httpx.AsyncClient, ApiTestContainer],  # noqa: F811
) -> None:
    http, _ = client
    auth = await _login(http)
    items = (await http.get(URL, headers=auth)).json()["items"]
    night = next(i for i in items if i["date"] == "31.12")
    assert night["duration_days"] == 1 and night["text"] is None and not night["enabled"]
    one = f"{URL}/{night['id']}"

    async def patch(**body: object) -> int:
        return (await http.patch(one, headers=auth, json=body)).status_code

    assert await patch(enabled=True) == 400  # no size yet
    assert await patch(value=91) == 400
    assert await patch(duration_days=0) == 422
    assert await patch(duration_days=32) == 422
    assert await patch(value=20, duration_days=3, enabled=True, text="  ") == 200
    assert await patch(value=0) == 400  # would leave an empty promo switched on

    items = (await http.get(URL, headers=auth)).json()["items"]
    night = next(i for i in items if i["date"] == "31.12")
    assert (night["value"], night["duration_days"], night["enabled"]) == (20, 3, True)
    assert night["text"] is None and "до 2 января включительно" in night["preview"]

    assert await patch(text="Скидка {value}%!") == 200
    items = (await http.get(URL, headers=auth)).json()["items"]
    assert next(i for i in items if i["date"] == "31.12")["preview"] == "Скидка 20%!"
    assert await patch(text=None) == 200


async def test_guest_sees_the_holiday_price(
    client: tuple[httpx.AsyncClient, ApiTestContainer],  # noqa: F811
) -> None:
    http, container = client
    day = msk_date()
    async with container.uow() as uow:
        await make_plan(uow, price_minor=20000, code="guest-holiday")
        await uow.holidays.add(
            Holiday(
                month=day.month,
                day=day.day,
                name="Праздник",
                enabled=True,
                reward_type=HolidayRewardType.DISCOUNT,
                value=20,
                results={},
            )
        )
        await uow.commit()
    plans = (await http.get("/api/cabinet/public/landing")).json()["plans"]
    plan = next(p for p in plans if p["public_code"] == "guest-holiday")
    assert plan["durations"][0]["price_minor"] == 16000
    assert plan["durations"][0]["base_price_minor"] == 20000


async def test_balance_gift_is_smaller_than_a_purchase_and_refunded(
    client: tuple[httpx.AsyncClient, ApiTestContainer],  # noqa: F811
) -> None:
    http, container = client
    auth = await _login(http)
    day = msk_date()
    async with container.uow() as uow:
        user = await make_user(uow, telegram_id=555, balance_minor=20000)
        plan, _ = await make_plan(uow, price_minor=20000, code="gift")
        holiday = await uow.holidays.add(
            Holiday(month=day.month, day=day.day, name="Праздник", results={})
        )
        await container.bot_config.set_values(uow, {"REFUND_ENABLED": True})
        await uow.commit()

    async def patch(**body: object) -> httpx.Response:
        return await http.patch(f"{URL}/{holiday.id}", headers=auth, json=body)

    res = await patch(reward_type="balance", value=20000, enabled=True)
    assert res.status_code == 400 and "200 ₽" in res.json()["detail"]
    assert (await patch(reward_type="balance", value=5000, enabled=True)).status_code == 200

    async with container.uow() as uow:
        txn, _ = await container.purchase.checkout_from_balance(
            uow,
            PurchaseRequest(
                user_id=user.id, plan_id=plan.id, duration_days=30, currency=Currency.RUB
            ),
        )
        await uow.commit()
    [row] = [
        i for i in (await http.get(URL, headers=auth)).json()["items"] if i["id"] == holiday.id
    ]
    assert row["live"] and row["results"] == {str(day.year): {"sent": 0, "conv": 1}}

    async def balance() -> int:
        async with container.uow() as uow:
            row = await uow.users.get(user.id)
            assert row is not None
            return row.balance_minor

    assert await balance() == 5000
    res = await http.post(f"/api/admin/payments/{txn.id}/refund", headers=auth, json={})
    assert res.status_code == 200, res.text
    assert await balance() == 20000  # the price is back, the gift is gone


async def test_router_cash_price_includes_the_promo(
    client: tuple[httpx.AsyncClient, ApiTestContainer],  # noqa: F811
) -> None:
    http, container = client
    auth = await _login(http)
    day = msk_date()
    async with container.uow() as uow:
        await make_plan(uow, price_minor=39000, code="router", category=PlanCategory.ROUTER)
        await uow.holidays.add(
            Holiday(
                month=day.month, day=day.day, name="Праздник", enabled=True, value=20, results={}
            )
        )
        await uow.commit()
    [plan] = (await http.get("/api/admin/routers/plans", headers=auth)).json()["items"]
    assert plan["durations"][0]["price_minor"] == 31200


async def test_stale_promo_stars_invoice_is_refused(
    client: tuple[httpx.AsyncClient, ApiTestContainer],  # noqa: F811
) -> None:
    from src.bot.handlers.purchase import pre_checkout

    _, container = client
    now = dt.datetime.now(dt.UTC)
    promo = {"holidays": [{"id": 1, "year": 2026, "type": "discount", "value": 20}]}

    async def allowed(age: dt.timedelta, pricing: dict[str, Any]) -> bool:
        async with container.uow() as uow:
            user = await make_user(uow, telegram_id=int(age.total_seconds()) + len(pricing))
            txn = await uow.transactions.add(
                Transaction(
                    user_id=user.id,
                    type=TransactionType.SUBSCRIPTION_PAYMENT,
                    amount_minor=100,
                    currency=Currency.RUB,
                    pricing=pricing,
                    created_at=now - age,
                )
            )
            await uow.commit()
        answers: list[bool] = []

        async def answer(ok: bool, error_message: str | None = None) -> None:
            answers.append(ok)

        query = SimpleNamespace(invoice_payload=str(txn.payment_id), answer=answer)
        await pre_checkout(query, container)  # type: ignore[arg-type]
        return answers == [True]

    assert await allowed(dt.timedelta(hours=1), promo)
    assert not await allowed(dt.timedelta(hours=25), promo)
    assert await allowed(dt.timedelta(hours=26), {})
