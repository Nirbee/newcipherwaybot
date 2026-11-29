"""Windows-app renewal (/api/app/v1/renew/*): the screen data and a hosted payment for the ONE
subscription the link token proves — never the account's «current» one.

Reuses the ApiTestContainer/client fixture (test_admin_api.py) and the token/panel helpers of
test_app_api.py.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

import httpx

from src.application.common.payments import (
    GatewayCapabilities,
    PaymentContext,
    PaymentResult,
    PaymentResultKind,
    WebhookRequest,
    WebhookResult,
)
from src.core.enums import (
    Currency,
    PaymentGatewayType,
    PlanCategory,
    PurchaseType,
    SubscriptionStatus,
    TransactionStatus,
)
from src.infrastructure.database.models.payment_gateway import PaymentGateway
from src.infrastructure.payments.base import BasePaymentGateway
from tests.factories import make_plan
from tests.integration.test_admin_api import ApiTestContainer, client
from tests.integration.test_app_api import _h, _sub

_FIXTURES = (client,)  # the shared ASGI-client fixture, re-exported (keeps ruff F401/F811 quiet)

OPTIONS = "/api/app/v1/renew/options"
PAY = "/api/app/v1/renew/pay"


class _StubGateway(BasePaymentGateway):
    """No network: every payment opens a hosted page."""

    gateway_type = PaymentGatewayType.YOOKASSA

    def __init__(self) -> None:
        super().__init__({})
        self.contexts: list[PaymentContext] = []

    @property
    def capabilities(self) -> GatewayCapabilities:
        return GatewayCapabilities(currencies=frozenset({Currency.RUB}))

    async def create_payment(self, ctx: PaymentContext) -> PaymentResult:
        self.contexts.append(ctx)
        return PaymentResult(
            kind=PaymentResultKind.REDIRECT,
            external_id=f"ext-{ctx.payment_id}",
            redirect_url=f"https://pay.example/checkout/{ctx.payment_id}",
        )

    async def handle_webhook(self, request: WebhookRequest) -> WebhookResult:
        raise NotImplementedError


class _StubFactory:
    def __init__(self, gateway: BasePaymentGateway) -> None:
        self._gateway = gateway

    def create(self, gt: PaymentGatewayType, settings: dict[str, Any]) -> BasePaymentGateway:
        return self._gateway

    def supported(self) -> set[PaymentGatewayType]:
        return {
            PaymentGatewayType.YOOKASSA,
            PaymentGatewayType.MANUAL,
            PaymentGatewayType.TELEGRAM_STARS,
        }


async def _gateways(container: ApiTestContainer, *types: PaymentGatewayType) -> None:
    async with container.uow() as uow:
        for gt in types:
            uow.session.add(PaymentGateway(type=gt, is_active=True, settings={}))
        await uow.commit()


async def _catalogue(container: ApiTestContainer) -> dict[str, int]:
    """Plans: «other» listed before «current», a premium offer and a retired plan."""
    async with container.uow() as uow:
        other, _ = await make_plan(uow, code="other", name="Другой", price_minor=50000)
        current, _ = await make_plan(uow, code="cur", name="Текущий", price_minor=30000)
        premium, _ = await make_plan(uow, code="prem", name="Премиум", price_minor=90000)
        retired, _ = await make_plan(uow, code="old", name="Старый", price_minor=10000)
        other.order_index, current.order_index = 0, 1
        premium.category = PlanCategory.PREMIUM
        retired.is_active = False
        await uow.commit()
        return {"other": other.id, "current": current.id, "premium": premium.id, "old": retired.id}


async def _customer(
    container: ApiTestContainer, token: str, plan_id: int, *, tg: int = 5600001
) -> tuple[int, int]:
    """A customer on ``plan_id`` (10 days left) whose link token is ``token``."""
    user_id, sub_id = await _sub(container, token, tg=tg)
    async with container.uow() as uow:
        sub = await uow.subscriptions.get(sub_id)
        plan = await uow.plans.get(plan_id)
        assert sub is not None and plan is not None
        sub.plan_id = plan_id
        sub.plan_snapshot = {"plan_id": plan_id, "name": plan.name}
        sub.expire_at = dt.datetime.now(dt.UTC) + dt.timedelta(days=10)
        await uow.commit()
    return user_id, sub_id


def _reset_limits(container: ApiTestContainer) -> None:
    """Drop the per-minute renew-pay counters (IP + token); the daily one stays."""
    for key in [k for k in container.redis.store if k.startswith("rl:auth:app-renew-pay")]:
        del container.redis.store[key]


async def _complete(container: ApiTestContainer, user_id: int) -> None:
    """The provider's webhook: complete the user's one pending payment."""
    async with container.uow() as uow:
        txns = await uow.transactions.list(user_id=user_id)
        pending = [t for t in txns if t.status is TransactionStatus.PENDING]
        assert len(pending) == 1
        await container.payments.process(
            uow, payment_id=pending[0].payment_id, status=TransactionStatus.COMPLETED
        )
        await uow.commit()


async def test_bad_tokens_get_the_same_401(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, _container = client
    body = {"plan_id": 1, "days": 30, "method": "yookassa"}
    answers = [
        await http.get(OPTIONS),
        await http.get(OPTIONS, headers=_h("x")),
        await http.get(OPTIONS, headers=_h("UnknownTok12345")),
        await http.post(PAY, json=body),
        await http.post(PAY, json=body, headers=_h("UnknownTok12345")),
        await http.post(PAY, json={"junk": True}, headers=_h("UnknownTok54321")),
    ]
    assert {r.status_code for r in answers} == {401}
    assert len({r.text for r in answers}) == 1


async def test_options_current_plan_first_online_methods_only(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, container = client
    plans = await _catalogue(container)
    await _customer(container, "OptTok12345678", plans["current"])
    await _gateways(
        container,
        PaymentGatewayType.YOOKASSA,
        PaymentGatewayType.MANUAL,
        PaymentGatewayType.TELEGRAM_STARS,
    )
    container.gateway_factory = _StubFactory(_StubGateway())  # type: ignore[assignment]

    res = await http.get(OPTIONS, headers=_h("OptTok12345678"))
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["ok"] is True and body["active"] is True
    assert body["plan_name"] == "Текущий" and body["current_plan_id"] == plans["current"]
    assert dt.datetime.fromisoformat(body["expire_at"]) > dt.datetime.now(dt.UTC)
    ids = [p["id"] for p in body["items"]]
    assert ids == [plans["current"], plans["other"]]  # no premium / retired plans
    assert body["items"][0]["is_current"] is True
    assert body["items"][0]["durations"][0]["price_minor"] == 30000
    assert [m["id"] for m in body["payment_methods"]] == ["yookassa"]  # no manual / Stars
    text = res.text
    assert "balance" not in text and "email" not in text and "subscription_url" not in text


async def test_no_online_methods(client: tuple[httpx.AsyncClient, ApiTestContainer]) -> None:
    http, container = client
    plans = await _catalogue(container)
    await _customer(container, "NoPayTok123456", plans["current"])
    await _gateways(container, PaymentGatewayType.MANUAL)
    res = await http.get(OPTIONS, headers=_h("NoPayTok123456"))
    assert res.status_code == 200 and res.json()["payment_methods"] == []
    res = await http.post(
        PAY,
        headers=_h("NoPayTok123456"),
        json={"plan_id": plans["current"], "days": 30, "method": "yookassa"},
    )
    assert res.status_code == 400
    assert res.json()["detail"].startswith("Онлайн-оплата сейчас недоступна")


async def test_pay_renews_the_token_subscription_not_the_current_one(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    """Two subscriptions: the app runs on the OLDER one, the account's current is the other.
    Paying in the app extends the token's subscription; the current one is untouched."""
    http, container = client
    plans = await _catalogue(container)
    user_id, app_sub = await _customer(container, "PayTok12345678", plans["current"])
    _, other_user_sub = await _customer(container, "CurTok12345678", plans["other"], tg=5600002)
    async with container.uow() as uow:  # move that second sub onto the same account, current
        other = await uow.subscriptions.get(other_user_sub)
        user = await uow.users.get(user_id)
        assert other is not None and user is not None
        other.user_id = user_id
        user.current_subscription_id = other.id
        await uow.commit()
        other_expiry = other.expire_at
    await _gateways(container, PaymentGatewayType.YOOKASSA)
    gateway = _StubGateway()
    container.gateway_factory = _StubFactory(gateway)  # type: ignore[assignment]

    options = (await http.get(OPTIONS, headers=_h("PayTok12345678"))).json()
    assert options["current_plan_id"] == plans["current"]  # the token's sub, not the account's
    assert options["items"][0]["id"] == plans["current"]

    res = await http.post(
        PAY,
        headers=_h("PayTok12345678"),
        json={"plan_id": plans["current"], "days": 30, "method": "yookassa"},
    )
    assert res.status_code == 200, res.text
    assert res.json() == {
        "ok": True,
        "redirect_url": f"https://pay.example/checkout/{gateway.contexts[0].payment_id}",
    }
    assert gateway.contexts[0].amount.amount_minor == 30000
    async with container.uow() as uow:
        (txn,) = await uow.transactions.list(user_id=user_id)
    assert txn.purchase_type is PurchaseType.RENEW
    assert txn.pricing["subscription_id"] == app_sub
    assert txn.pricing["pinned_subscription_id"] == app_sub

    await _complete(container, user_id)
    async with container.uow() as uow:
        renewed = await uow.subscriptions.get(app_sub)
        untouched = await uow.subscriptions.get(other_user_sub)
        user = await uow.users.get(user_id)
    assert renewed is not None and renewed.expire_at is not None
    assert renewed.expire_at > dt.datetime.now(dt.UTC) + dt.timedelta(days=39)  # 10 + 30
    assert untouched is not None and untouched.expire_at == other_expiry
    assert user is not None and user.current_subscription_id == other_user_sub


async def test_pay_for_another_plan_switches_the_token_subscription(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, container = client
    plans = await _catalogue(container)
    user_id, sub_id = await _customer(container, "ChgTok12345678", plans["current"])
    await _gateways(container, PaymentGatewayType.YOOKASSA)
    container.gateway_factory = _StubFactory(_StubGateway())  # type: ignore[assignment]
    res = await http.post(
        PAY,
        headers=_h("ChgTok12345678"),
        json={"plan_id": plans["other"], "days": 30, "method": "yookassa"},
    )
    assert res.status_code == 200, res.text
    await _complete(container, user_id)
    async with container.uow() as uow:
        sub = await uow.subscriptions.get(sub_id)
        (txn,) = await uow.transactions.list(user_id=user_id)
    assert txn.purchase_type is PurchaseType.CHANGE
    assert sub is not None and sub.plan_id == plans["other"]


async def test_pay_validation(client: tuple[httpx.AsyncClient, ApiTestContainer]) -> None:
    http, container = client
    plans = await _catalogue(container)
    await _customer(container, "ValTok12345678", plans["current"])
    await _gateways(container, PaymentGatewayType.YOOKASSA)
    container.gateway_factory = _StubFactory(_StubGateway())  # type: ignore[assignment]

    async def pay(**body: Any) -> httpx.Response:
        _reset_limits(container)  # 5 payments a minute — this test makes more
        payload = {"plan_id": plans["current"], "days": 30, "method": "yookassa"} | body
        return await http.post(PAY, headers=_h("ValTok12345678"), json=payload)

    for method in ("balance", "stars"):
        res = await pay(method=method)
        assert res.status_code == 400
        assert res.json()["detail"] == "В приложении оплата только онлайн-способами"  # noqa: RUF001
    assert (await pay(method="manual")).json()["detail"] == "Этот способ оплаты недоступен"
    assert (await pay(method="telegram_stars")).status_code == 400
    assert (await pay(plan_id=plans["premium"])).status_code == 404
    assert (await pay(plan_id=plans["old"])).status_code == 404
    assert (await pay(plan_id=999999)).status_code == 404
    assert (await pay(days=45)).status_code == 400  # the plan has no such duration
    assert (await pay(days=0)).status_code == 422
    assert (await pay(method="x")).status_code == 422


async def test_renew_rate_limits(client: tuple[httpx.AsyncClient, ApiTestContainer]) -> None:
    http, container = client
    plans = await _catalogue(container)
    user_id, _ = await _customer(container, "RlTok123456789", plans["current"])
    codes = [(await http.get(OPTIONS, headers=_h("RlTok123456789"))).status_code for _ in range(21)]
    assert codes[:20] == [200] * 20 and codes[20] == 429

    body = {"plan_id": plans["current"], "days": 30, "method": "balance"}
    codes = [
        (await http.post(PAY, headers=_h("RlTok123456789"), json=body)).status_code
        for _ in range(6)
    ]
    assert codes[:5] == [400] * 5 and codes[5] == 429

    # the daily cap on payment attempts, per customer
    _reset_limits(container)
    container.redis.store[f"rl:auth:app-day-renew-pay:{user_id}"] = "30"
    assert (await http.post(PAY, headers=_h("RlTok123456789"), json=body)).status_code == 429


async def test_a_subscription_that_cannot_be_extended_is_not_paid_for(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    """The token's subscription is DELETED on our side: resolving would fall back to another
    subscription (or a brand-new one) — the app refuses instead of paying for that."""
    http, container = client
    plans = await _catalogue(container)
    user_id, sub_id = await _customer(container, "DelTok12345678", plans["current"])
    async with container.uow() as uow:
        sub = await uow.subscriptions.get(sub_id)
        assert sub is not None
        sub.status = SubscriptionStatus.DELETED
        await uow.commit()
    await _gateways(container, PaymentGatewayType.YOOKASSA)
    container.gateway_factory = _StubFactory(_StubGateway())  # type: ignore[assignment]
    res = await http.post(
        PAY,
        headers=_h("DelTok12345678"),
        json={"plan_id": plans["current"], "days": 30, "method": "yookassa"},
    )
    assert res.status_code == 400
    assert res.json()["detail"].startswith("Эту подписку нельзя продлить из приложения")
    async with container.uow() as uow:
        assert list(await uow.transactions.list(user_id=user_id)) == []


async def _router_catalogue(container: ApiTestContainer) -> dict[str, int]:
    """App plans plus two router family variants (2 and 4 phones besides the router)."""
    plans = await _catalogue(container)
    async with container.uow() as uow:
        small, _ = await make_plan(uow, code="r2", name="Роутер + 2", price_minor=40000)
        big, _ = await make_plan(uow, code="r4", name="Роутер + 4", price_minor=60000)
        small.category = big.category = PlanCategory.ROUTER
        small.device_limit, big.device_limit = 3, 5
        await uow.commit()
        return plans | {"router": small.id, "router_big": big.id}


async def _attach_router(container: ApiTestContainer, sub_id: int) -> None:
    """A router riding on the subscription — what makes it a router one for the app."""
    from src.infrastructure.database.models.router_device import RouterDevice

    async with container.uow() as uow:
        uow.session.add(RouterDevice(token_hash="r" * 64, label="home", subscription_id=sub_id))
        await uow.commit()


async def test_router_subscription_sees_and_pays_router_plans_only(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    """A router customer can't switch the router's subscription to an app plan from the app
    (another bucket's squads/limits would break the router) — router plans only, switching
    between the family variants is the usual CHANGE."""
    http, container = client
    plans = await _router_catalogue(container)
    user_id, sub_id = await _customer(container, "RtrTok12345678", plans["router"])
    await _attach_router(container, sub_id)
    await _gateways(container, PaymentGatewayType.YOOKASSA)
    container.gateway_factory = _StubFactory(_StubGateway())  # type: ignore[assignment]

    body = (await http.get(OPTIONS, headers=_h("RtrTok12345678"))).json()
    assert [p["id"] for p in body["items"]] == [plans["router"], plans["router_big"]]
    assert {p["category"] for p in body["items"]} == {"router"}

    for app_plan in (plans["current"], plans["other"]):
        _reset_limits(container)
        res = await http.post(
            PAY,
            headers=_h("RtrTok12345678"),
            json={"plan_id": app_plan, "days": 30, "method": "yookassa"},
        )
        assert res.status_code == 404 and res.json()["detail"] == "Тариф недоступен"
    async with container.uow() as uow:
        assert list(await uow.transactions.list(user_id=user_id)) == []

    _reset_limits(container)
    res = await http.post(
        PAY,
        headers=_h("RtrTok12345678"),
        json={"plan_id": plans["router_big"], "days": 30, "method": "yookassa"},
    )
    assert res.status_code == 200, res.text
    await _complete(container, user_id)
    async with container.uow() as uow:
        sub = await uow.subscriptions.get(sub_id)
        (txn,) = await uow.transactions.list(user_id=user_id)
    assert txn.purchase_type is PurchaseType.CHANGE
    assert sub is not None and sub.plan_id == plans["router_big"] and sub.device_limit == 5


async def test_app_subscription_never_sees_or_pays_router_plans(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, container = client
    plans = await _router_catalogue(container)
    user_id, _ = await _customer(container, "AppTok12345678", plans["current"])
    await _gateways(container, PaymentGatewayType.YOOKASSA)
    container.gateway_factory = _StubFactory(_StubGateway())  # type: ignore[assignment]

    body = (await http.get(OPTIONS, headers=_h("AppTok12345678"))).json()
    assert [p["id"] for p in body["items"]] == [plans["current"], plans["other"]]
    res = await http.post(
        PAY,
        headers=_h("AppTok12345678"),
        json={"plan_id": plans["router"], "days": 30, "method": "yookassa"},
    )
    assert res.status_code == 404 and res.json()["detail"] == "Тариф недоступен"
    async with container.uow() as uow:
        assert list(await uow.transactions.list(user_id=user_id)) == []


async def test_migrated_subscription_without_plan_counts_as_app(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    """A plan-less (migrated) subscription: app plans only; paying one RENEWs it."""
    http, container = client
    plans = await _router_catalogue(container)
    user_id, sub_id = await _sub(container, "MigTok12345678", tg=5600003)
    async with container.uow() as uow:
        sub = await uow.subscriptions.get(sub_id)
        assert sub is not None
        sub.plan_id = None
        await uow.commit()
    await _gateways(container, PaymentGatewayType.YOOKASSA)
    container.gateway_factory = _StubFactory(_StubGateway())  # type: ignore[assignment]

    body = (await http.get(OPTIONS, headers=_h("MigTok12345678"))).json()
    assert body["current_plan_id"] is None
    assert {p["id"] for p in body["items"]} == {plans["current"], plans["other"]}
    res = await http.post(
        PAY,
        headers=_h("MigTok12345678"),
        json={"plan_id": plans["router"], "days": 30, "method": "yookassa"},
    )
    assert res.status_code == 404
    _reset_limits(container)
    res = await http.post(
        PAY,
        headers=_h("MigTok12345678"),
        json={"plan_id": plans["current"], "days": 30, "method": "yookassa"},
    )
    assert res.status_code == 200, res.text
    async with container.uow() as uow:
        (txn,) = await uow.transactions.list(user_id=user_id)
    assert txn.purchase_type is PurchaseType.RENEW


async def test_router_plan_without_a_router_gets_app_plans(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    """A subscription carrying a router plan but no router attached (a tested router purchase,
    an admin pick) is an app subscription for the app: app plans only, a switch is a CHANGE."""
    http, container = client
    plans = await _router_catalogue(container)
    user_id, sub_id = await _customer(container, "NoRtrTok123456", plans["router"])
    await _gateways(container, PaymentGatewayType.YOOKASSA)
    container.gateway_factory = _StubFactory(_StubGateway())  # type: ignore[assignment]

    body = (await http.get(OPTIONS, headers=_h("NoRtrTok123456"))).json()
    assert {p["category"] for p in body["items"]} == {"app"}
    assert plans["router"] not in [p["id"] for p in body["items"]]
    assert body["payment_methods"][0]["label"] != "yookassa"

    res = await http.post(
        PAY,
        headers=_h("NoRtrTok123456"),
        json={"plan_id": plans["router"], "days": 30, "method": "yookassa"},
    )
    assert res.status_code == 404
    _reset_limits(container)
    res = await http.post(
        PAY,
        headers=_h("NoRtrTok123456"),
        json={"plan_id": plans["current"], "days": 30, "method": "yookassa"},
    )
    assert res.status_code == 200, res.text
    await _complete(container, user_id)
    async with container.uow() as uow:
        (txn,) = await uow.transactions.list(user_id=user_id)
        sub = await uow.subscriptions.get(sub_id)
    assert txn.purchase_type is PurchaseType.CHANGE
    assert sub is not None and sub.plan_id == plans["current"]
