"""Admin + cabinet API integration tests: ASGI app over in-memory sqlite + fakes."""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import sqlite3
import time
import urllib.parse
import uuid as uuid_mod
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.application.common.payments import (
    GatewayCapabilities,
    PaymentContext,
    PaymentResult,
    WebhookRequest,
    WebhookResult,
)
from src.application.services.bot_config import BotConfigService
from src.application.services.clients import PanelSnapshotService
from src.application.services.connection import sign_dl, verify_dl
from src.application.services.panel_sync import PanelSyncService
from src.application.services.payment import PaymentService
from src.application.services.pricing import PricingService
from src.application.services.promo import PromoService
from src.application.services.purchase import PurchaseService
from src.application.services.referral import ReferralService
from src.application.services.remnawave import RemnawaveService
from src.application.services.subscription import SubscriptionService
from src.application.services.traffic import TrafficService
from src.core.config import get_settings
from src.core.enums import (
    Currency,
    PaymentGatewayType,
    TransactionStatus,
    TransactionType,
)
from src.core.security import hash_password
from src.infrastructure.database.models.payment_gateway import (
    PaymentGateway as PaymentGatewayModel,
)
from src.infrastructure.database.models.transaction import Transaction
from src.infrastructure.database.models.user import User
from src.infrastructure.database.uow import UnitOfWork
from src.infrastructure.events import InProcessEventBus
from src.infrastructure.payments.base import BasePaymentGateway
from src.infrastructure.payments.crypto import SecretBox
from src.infrastructure.payments.factory import GatewayFactory
from src.infrastructure.services.notification import LogNotifier
from src.infrastructure.services.telemetry import TelemetryReporter
from tests.fakes.panel import FakeRemnawaveClient

BOT_TOKEN = "12345:TESTTOKEN"
ADMIN_PASSWORD = "AdminPass123!"


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def ping(self) -> bool:
        return True

    async def set(self, key: str, value: str, nx: bool = False, ex: int | None = None) -> bool:
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def delete(self, *keys: str) -> int:
        return sum(1 for k in keys if self.store.pop(k, None) is not None)

    async def incr(self, key: str) -> int:
        self.store[key] = str(int(self.store.get(key, "0")) + 1)
        return int(self.store[key])

    async def expire(self, key: str, seconds: int) -> bool:
        return key in self.store

    async def eval(self, script: str, numkeys: int, *args: str) -> int:
        # Only the compare-and-delete lock release (src/infrastructure/services/lan.py).
        key, token = args[0], args[1]
        if "del" in script and self.store.get(key) == token:
            del self.store[key]
            return 1
        return 0

    async def ttl(self, key: str) -> int:
        # Expiry isn't modelled: report "has a TTL" so limiters don't re-arm on every hit.
        return 60 if key in self.store else -2

    async def aclose(self) -> None: ...


class ApiTestContainer:
    """Route-facing surface of AppContainer, wired with fakes + test sqlite."""

    def __init__(self, session_factory: async_sessionmaker, settings: Any) -> None:
        self.settings = settings
        self._session_factory = session_factory
        self.redis = _FakeRedis()
        self.remnawave_client = FakeRemnawaveClient()
        self.gateway_factory = GatewayFactory()
        self.secret_box = SecretBox(settings.app.crypt_key)
        self.event_bus = InProcessEventBus()
        self.remnawave = RemnawaveService(self.remnawave_client)
        self.pricing = PricingService()
        self.subscriptions = SubscriptionService(self.remnawave)
        self.purchase = PurchaseService(self.pricing, self.subscriptions, self.event_bus)
        self.referrals = ReferralService(self.event_bus)
        self.payments = PaymentService(self.purchase, self.event_bus, self.referrals)
        self.promo = PromoService()
        self.bot_config = BotConfigService(self.secret_box)
        # Routes that DM a customer (user card «Сообщение», refunds, withdrawals) need one;
        # the logging notifier keeps the harness offline but exercises the same call path.
        self.notifier = LogNotifier()
        self.panel_sync = PanelSyncService(self.remnawave_client)
        self.traffic = TrafficService(self.remnawave_client)  # no cache: deterministic
        self.panel_snapshot = PanelSnapshotService(self.remnawave_client)
        self.telemetry = TelemetryReporter(
            enabled=False, url="", app_version="test", install_id="test"
        )

    async def build_mailer(self):  # type: ignore[no-untyped-def]
        """Same as AppContainer.build_mailer: SMTP settings from the hot-reload config."""
        from src.infrastructure.services.mailer import Mailer

        async with self.uow() as uow:
            cfg = self.bot_config
            return Mailer(
                host=str(await cfg.value(uow, "SMTP_HOST") or ""),
                port=int(await cfg.value(uow, "SMTP_PORT") or 587),
                user=str(await cfg.value(uow, "SMTP_USER") or ""),
                password=str(await cfg.value(uow, "SMTP_PASSWORD") or ""),
                from_addr=str(await cfg.value(uow, "SMTP_FROM") or ""),
            )

    def uow(self) -> UnitOfWork:
        return UnitOfWork(self._session_factory)

    async def aclose(self) -> None: ...


@pytest_asyncio.fixture
async def client(
    session_factory: async_sessionmaker, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[httpx.AsyncClient, ApiTestContainer]]:
    monkeypatch.setenv("APP__JWT_SECRET", "test-jwt-secret-for-api")
    monkeypatch.setenv("APP__CRYPT_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("BOT__TOKEN", BOT_TOKEN)
    monkeypatch.setenv("ADMIN__DEMO_ENABLED", "false")  # hermetic: ignore local .env
    get_settings.cache_clear()
    settings = get_settings()

    from src.web.app import create_app

    app = create_app()
    container = ApiTestContainer(session_factory, settings)
    app.state.container = container

    # Seed the admin account (bootstrap normally runs in lifespan).
    from src.application.services.ids import generate_referral_code
    from src.core.enums import AuthType, Role
    from src.infrastructure.database.models.user import User

    async with container.uow() as uow:
        await uow.users.add(
            User(
                username="root_admin",
                auth_type=AuthType.EMAIL,
                role=Role.OWNER,
                referral_code=generate_referral_code(),
                password_hash=hash_password(ADMIN_PASSWORD),
            )
        )
        await uow.commit()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http, container
    get_settings.cache_clear()


async def _login(http: httpx.AsyncClient) -> dict[str, str]:
    res = await http.post(
        "/api/admin/auth/login",
        json={"username": "root_admin", "password": ADMIN_PASSWORD},
    )
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['token']}"}


def _tma_headers(tg_id: int = 777000111) -> dict[str, str]:
    user = {"id": tg_id, "first_name": "Тест", "username": "e2e", "language_code": "ru"}
    pairs = {
        "auth_date": str(int(time.time())),
        "query_id": "AAE",
        "user": json.dumps(user, separators=(",", ":")),
    }
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return {"Authorization": f"tma {urllib.parse.urlencode(pairs)}"}


# --- auth ----------------------------------------------------------------------


async def test_login_and_me(client: tuple[httpx.AsyncClient, ApiTestContainer]) -> None:
    http, _ = client
    auth = await _login(http)
    res = await http.get("/api/admin/auth/me", headers=auth)
    assert res.status_code == 200
    assert res.json()["username"] == "root_admin"
    assert res.json()["role"] == "OWNER"


async def test_stats_user_and_subscription_breakdowns(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    """/stats counts users (blocked, bot-blocked, with-sub) and subs (active, unlimited)."""
    from src.application.services.ids import generate_referral_code, generate_short_id
    from src.core.enums import SubscriptionStatus, UserStatus
    from src.infrastructure.database.models.subscription import Subscription

    http, container = client
    auth = await _login(http)
    async with container.uow() as uow:
        subbed = User(referral_code=generate_referral_code())
        await uow.users.add(subbed)
        await uow.session.flush()
        sub = Subscription(
            user_id=subbed.id,
            short_id=generate_short_id(),
            status=SubscriptionStatus.ACTIVE,
            traffic_limit_bytes=0,  # unlimited
        )
        await uow.subscriptions.add(sub)
        await uow.session.flush()
        subbed.current_subscription_id = sub.id
        await uow.users.add(
            User(
                referral_code=generate_referral_code(),
                status=UserStatus.BLOCKED,
                bot_blocked_at=dt.datetime.now(dt.UTC),
            )
        )
        await uow.commit()

    res = await http.get("/api/admin/stats", headers=auth)
    assert res.status_code == 200
    body = res.json()
    assert body["users"]["with_sub"] >= 1
    assert body["users"]["blocked"] >= 1
    assert body["users"]["bot_blocked"] >= 1
    assert len(body["users"]["chart"]) == 30  # default period
    assert body["subs"]["active"] >= 1
    assert body["subs"]["unlimited_traffic"] >= 1
    for days, expected in ((7, 7), (90, 90), (13, 30)):  # an unknown period falls back to 30
        res = await http.get(f"/api/admin/stats?days={days}", headers=auth)
        assert len(res.json()["users"]["chart"]) == expected
        assert len(res.json()["sales"]["chart"]) == expected


async def test_delete_user_cascades_and_protects_staff(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    """DELETE /users/{id} removes the user + cascades their rows; staff accounts are protected."""
    from src.application.services.ids import generate_referral_code
    from src.core.enums import AuthType, Currency, Role, TransactionStatus, TransactionType
    from src.infrastructure.database.models.transaction import Transaction
    from src.infrastructure.database.models.user import User

    http, container = client
    async with container.uow() as uow:
        buyer = User(
            telegram_id=8080,
            auth_type=AuthType.TELEGRAM,
            referral_code=generate_referral_code(),
        )
        await uow.users.add(buyer)
        await uow.flush()
        await uow.transactions.add(
            Transaction(
                user_id=buyer.id,
                type=TransactionType.DEPOSIT,
                status=TransactionStatus.COMPLETED,
                amount_minor=10000,
                currency=Currency.RUB,
            )
        )
        await uow.commit()
        buyer_id = buyer.id

    auth = await _login(http)
    # staff (the seeded root_admin, OWNER) cannot be deleted
    async with container.uow() as uow:
        staff = await uow.users.find_one(username="root_admin")
        assert staff is not None and staff.role is Role.OWNER
        staff_id = staff.id
    res = await http.delete(f"/api/admin/users/{staff_id}", headers=auth)
    assert res.status_code == 400

    # a normal user is deleted (related rows cascade via ON DELETE CASCADE on the prod Postgres;
    # the in-memory sqlite test DB doesn't enforce FKs, so we assert the user itself is gone).
    res = await http.delete(f"/api/admin/users/{buyer_id}", headers=auth)
    assert res.status_code == 200
    async with container.uow() as uow:
        assert await uow.users.get(buyer_id) is None


async def test_plans_endpoint_survives_malformed_snapshot(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    """The Tariffs screen must not 500 when a completed payment carries a plan_snapshot
    whose plan_id isn't cleanly numeric (regression: an in-SQL CAST aborted the txn)."""
    from src.application.services.ids import generate_referral_code
    from src.core.enums import AuthType, Currency, TransactionStatus, TransactionType
    from src.infrastructure.database.models.transaction import Transaction
    from src.infrastructure.database.models.user import User
    from tests.factories import make_plan

    http, container = client
    async with container.uow() as uow:
        plan, _ = await make_plan(uow, code="tariff-a")
        buyer = User(
            telegram_id=555,
            auth_type=AuthType.TELEGRAM,
            referral_code=generate_referral_code(),
        )
        await uow.users.add(buyer)
        await uow.flush()
        for snap in ({"plan_id": plan.id}, {"plan_id": "oops"}, {"plan_id": None}):
            await uow.transactions.add(
                Transaction(
                    user_id=buyer.id,
                    type=TransactionType.SUBSCRIPTION_PAYMENT,
                    status=TransactionStatus.COMPLETED,
                    amount_minor=30000,
                    currency=Currency.RUB,
                    plan_snapshot=snap,
                )
            )
        await uow.commit()

    auth = await _login(http)
    res = await http.get("/api/admin/plans", headers=auth)
    assert res.status_code == 200
    row = next(p for p in res.json()["items"] if p["id"] == plan.id)
    assert row["sales"] == 1  # only the clean numeric plan_id is counted; poison/None skipped


async def test_bad_password_401(client: tuple[httpx.AsyncClient, ApiTestContainer]) -> None:
    http, _ = client
    res = await http.post(
        "/api/admin/auth/login", json={"username": "root_admin", "password": "wrong"}
    )
    assert res.status_code == 401


async def test_protected_requires_token(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, _ = client
    assert (await http.get("/api/admin/dashboard")).status_code == 401
    assert (
        await http.get("/api/admin/dashboard", headers={"Authorization": "Bearer junk"})
    ).status_code == 401


# --- settings hot-reload ---------------------------------------------------------


async def test_settings_patch_and_search(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, _ = client
    auth = await _login(http)
    res = await http.patch(
        "/api/admin/settings",
        headers=auth,
        json={"changes": {"TRIAL_DURATION_DAYS": 9, "NALOGO_TOKEN": "sss"}},
    )
    assert res.status_code == 200
    assert set(res.json()["applied"]) == {"TRIAL_DURATION_DAYS", "NALOGO_TOKEN"}

    res = await http.get("/api/admin/settings", headers=auth, params={"q": "TRIAL_DURATION"})
    row = res.json()["params"][0]
    assert row["value"] == 9
    assert row["is_overridden"] is True

    res = await http.get("/api/admin/settings", headers=auth, params={"q": "NALOGO_TOKEN"})
    assert res.json()["params"][0]["value"] == "••••••••"

    res = await http.patch("/api/admin/settings", headers=auth, json={"changes": {"BOGUS_KEY": 1}})
    assert res.status_code == 400


# --- menu constructor -------------------------------------------------------------


async def test_menu_save_and_cycle_guard(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, _ = client
    auth = await _login(http)
    nodes = [
        {"id": "root1", "label": "Купить", "kind": "action", "payload": "buy"},
        {"id": "scr", "label": "Инфо", "kind": "screen", "payload": "Текст"},
        {"id": "child", "parent": "scr", "label": "FAQ", "kind": "link", "payload": "https://x"},
    ]
    res = await http.put("/api/admin/bot-menu", headers=auth, json={"nodes": nodes})
    assert res.status_code == 200
    saved = res.json()["nodes"]
    assert len(saved) == 3
    child = next(n for n in saved if n["label"] == "FAQ")
    parent = next(n for n in saved if n["label"] == "Инфо")
    assert child["parent"] == parent["id"]

    # cycle: a->b->a
    bad = [
        {"id": "a", "parent": "b", "label": "A", "kind": "screen"},
        {"id": "b", "parent": "a", "label": "B", "kind": "screen"},
    ]
    res = await http.put("/api/admin/bot-menu", headers=auth, json={"nodes": bad})
    assert res.status_code == 400


async def test_menu_row_layout_and_action_validation(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, _ = client
    auth = await _login(http)
    # The constructor's row-layout control persists row_index/order_index so the bot renders
    # the operator's chosen grid (two buttons on row 0, one on row 1).
    nodes = [
        {
            "id": "a",
            "label": "A",
            "kind": "action",
            "payload": "buy",
            "row_index": 0,
            "order_index": 0,
        },
        {
            "id": "b",
            "label": "B",
            "kind": "action",
            "payload": "balance",
            "row_index": 0,
            "order_index": 1,
        },
        {
            "id": "c",
            "label": "C",
            "kind": "action",
            "payload": "support",
            "row_index": 1,
            "order_index": 0,
        },
    ]
    res = await http.put("/api/admin/bot-menu", headers=auth, json={"nodes": nodes})
    assert res.status_code == 200
    saved = {n["label"]: n for n in res.json()["nodes"]}
    assert saved["A"]["row_index"] == 0 and saved["B"]["row_index"] == 0
    assert saved["C"]["row_index"] == 1

    # A NON-EMPTY unknown code is rejected — it would be a dead button (immediate typo feedback).
    bad = [{"id": "x", "label": "Опечатка", "kind": "action", "payload": "by"}]
    res = await http.put("/api/admin/bot-menu", headers=auth, json={"nodes": bad})
    assert res.status_code == 400

    # But an EMPTY payload (an unconfigured placeholder button, common in menus built under an
    # older version) is allowed — rejecting it would lock the operator out of saving the menu.
    placeholder = [{"id": "p", "label": "Новая кнопка", "kind": "action", "payload": None}]
    res = await http.put("/api/admin/bot-menu", headers=auth, json={"nodes": placeholder})
    assert res.status_code == 200


async def test_deep_link_redirect_wraps_allowed_scheme(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, container = client
    secret = container.settings.app.jwt_secret

    def signed(to: str) -> dict[str, str]:
        return {"to": to, "sig": sign_dl(to, secret)}

    # A client-app scheme is returned inside an https page that fires it (openable from the
    # external browser, unlike the Telegram WebView which errors on ERR_UNKNOWN_URL_SCHEME).
    happ = "happ://add/https://sub.example/abc"
    res = await http.get("/dl", params=signed(happ))
    assert res.status_code == 200
    assert "text/html" in res.headers["content-type"]
    assert happ in res.text

    # Android needs an intent:// URL to launch the app from a web link; iOS/desktop use the
    # plain scheme. The page adapts to the User-Agent.
    droid = await http.get(
        "/dl",
        params=signed(happ),
        headers={"user-agent": "Mozilla/5.0 (Linux; Android 14; Pixel) Chrome/126"},
    )
    assert "intent://add/https://sub.example/abc#Intent;scheme=happ;end" in droid.text

    # Disallowed schemes (open-redirect / XSS vectors) are rejected, not reflected — even
    # signed; scheme matching is case-sensitive.
    for bad in (
        "javascript:alert(1)",
        "https://evil.example",
        "data:text/html,x",
        "ms-msdt:x",
        "HAPP://add/x",
    ):
        r = await http.get("/dl", params=signed(bad))
        assert r.status_code == 400, bad

    # Only links the server signed open: someone mailing out our-domain/dl?to=clash://…evil
    # (no signature, a wrong one, or one for a different link) gets refused.
    evil = "clash://install-config?url=https://evil.example/profile"
    assert (await http.get("/dl", params={"to": evil})).status_code == 400
    assert (await http.get("/dl", params={"to": evil, "sig": "0" * 64})).status_code == 400
    assert (
        await http.get("/dl", params={"to": evil, "sig": sign_dl(happ, secret)})
    ).status_code == 400
    assert (
        await http.get("/dl", params={"to": evil, "sig": sign_dl(evil, "another-secret")})
    ).status_code == 400
    long_link = "happ://add/https://sub.example/" + "a" * 2048
    assert (await http.get("/dl", params=signed(long_link))).status_code == 400

    # Apps of the panel's subscription page launch the same way (koala-clash://, clashmi://…).
    to = "koala-clash://install-config?url=https://sub.example/abc"
    res = await http.get("/dl", params=signed(to))
    assert res.status_code == 200 and "koala-clash://install-config" in res.text
    droid = await http.get(
        "/dl", params=signed(to), headers={"user-agent": "Mozilla/5.0 (Linux; Android 14)"}
    )
    assert "#Intent;scheme=koala-clash;end" in droid.text


async def test_menu_actions_catalog(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, _ = client
    auth = await _login(http)
    assert (await http.get("/api/admin/bot-menu/actions")).status_code == 401  # protected
    res = await http.get("/api/admin/bot-menu/actions", headers=auth)
    assert res.status_code == 200
    actions = res.json()["actions"]
    codes = {a["code"] for a in actions}
    assert {"buy", "connect", "support"} <= codes
    buy = next(a for a in actions if a["code"] == "buy")
    assert buy["label_ru"] and "needs_subscription" in buy


async def test_menu_reset_default_seeds_editable_menu(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, _ = client
    auth = await _login(http)
    res = await http.post("/api/admin/bot-menu/reset-default", headers=auth)
    assert res.status_code == 200, res.text
    nodes = res.json()["nodes"]
    assert len(nodes) >= 2
    assert all(n["parent"] is None and n["kind"] == "action" for n in nodes)
    # persisted + editable: a follow-up GET returns the same seeded tree
    got = (await http.get("/api/admin/bot-menu", headers=auth)).json()["nodes"]
    assert len(got) == len(nodes)
    assert any("Купить" in n["label"] for n in got)


async def test_bootstrap_menu_seeds_once(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    from src.bot.default_menu import DEFAULT_MENU
    from src.web.routes.admin.menu import bootstrap_menu

    _, container = client
    async with container.uow() as uow:
        assert await uow.menu_nodes.count() == 0  # fresh DB: empty menu
    await bootstrap_menu(container)  # first boot -> seeds the default
    async with container.uow() as uow:
        assert await uow.menu_nodes.count() == len(DEFAULT_MENU)
    await bootstrap_menu(container)  # idempotent: never overwrites an existing menu
    async with container.uow() as uow:
        assert await uow.menu_nodes.count() == len(DEFAULT_MENU)


# --- expiry reminders --------------------------------------------------------------


async def test_reminders_crud(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, _ = client
    auth = await _login(http)
    res = await http.post(
        "/api/admin/reminders",
        headers=auth,
        json={"hours_before": 6, "text": "истекает через {time}", "button_enabled": True},
    )
    assert res.status_code == 200, res.text
    rid = res.json()["id"]
    # duplicate offset -> 409
    assert (
        await http.post("/api/admin/reminders", headers=auth, json={"hours_before": 6, "text": "x"})
    ).status_code == 409
    # list is ordered furthest-out first
    await http.post("/api/admin/reminders", headers=auth, json={"hours_before": 1, "text": "y"})
    listed = (await http.get("/api/admin/reminders", headers=auth)).json()["items"]
    hours = [i["hours_before"] for i in listed]
    assert hours == sorted(hours, reverse=True) and 6 in hours and 1 in hours
    # patch + delete
    res = await http.patch(f"/api/admin/reminders/{rid}", headers=auth, json={"enabled": False})
    assert res.status_code == 200 and res.json()["enabled"] is False
    assert (await http.delete(f"/api/admin/reminders/{rid}", headers=auth)).status_code == 200


async def test_bootstrap_reminders_seeds_once(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    from src.web.routes.admin.reminders import DEFAULT_STEPS, bootstrap_reminders

    _, container = client
    async with container.uow() as uow:
        assert await uow.reminders.count() == 0
    await bootstrap_reminders(container)
    async with container.uow() as uow:
        assert await uow.reminders.count() == len(DEFAULT_STEPS)
    await bootstrap_reminders(container)  # idempotent
    async with container.uow() as uow:
        assert await uow.reminders.count() == len(DEFAULT_STEPS)


# --- notification templates ---------------------------------------------------------


async def test_notifications_list_and_patch(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, _ = client
    auth = await _login(http)
    res = await http.get("/api/admin/notifications", headers=auth)
    assert res.status_code == 200
    events = {i["event"] for i in res.json()["items"]}
    assert {"purchase", "balance_topup", "trial_started", "refund"} <= events
    res = await http.patch(
        "/api/admin/notifications/purchase",
        headers=auth,
        json={"text": "Готово, {name}!", "enabled": True},
    )
    assert res.status_code == 200 and res.json()["text"] == "Готово, {name}!"
    assert (
        await http.patch("/api/admin/notifications/nope", headers=auth, json={"enabled": False})
    ).status_code == 404


async def test_bootstrap_notifications_additive_and_render(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    from src.web.routes.admin.notifications import (
        NOTIFICATION_EVENTS,
        bootstrap_notifications,
        notification_text,
    )

    _, container = client
    async with container.uow() as uow:
        assert await uow.notifications.count() == 0
    await bootstrap_notifications(container)
    async with container.uow() as uow:
        assert await uow.notifications.count() == len(NOTIFICATION_EVENTS)
        rendered = await notification_text(uow, "balance_topup", amount="777 ₽", balance="1000 ₽")
        assert rendered is not None and "777" in rendered
    await bootstrap_notifications(container)  # idempotent
    async with container.uow() as uow:
        assert await uow.notifications.count() == len(NOTIFICATION_EVENTS)
        # a disabled event yields None so the caller stays silent
        row = await uow.notifications.by_event("purchase")
        assert row is not None
        row.enabled = False
        await uow.commit()
    async with container.uow() as uow:
        assert await notification_text(uow, "purchase") is None


# --- sale campaigns -----------------------------------------------------------------


async def test_sales_crud_and_window_guard(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, _ = client
    auth = await _login(http)
    res = await http.post(
        "/api/admin/sales",
        headers=auth,
        json={"discount_pct": 25, "start_day": 1, "end_day": 3, "max_uses": 50},
    )
    assert res.status_code == 200, res.text
    sid = res.json()["id"]
    # start_day > end_day is rejected by validation
    bad = await http.post(
        "/api/admin/sales",
        headers=auth,
        json={"discount_pct": 10, "start_day": 5, "end_day": 2},
    )
    assert bad.status_code == 422
    listed = (await http.get("/api/admin/sales", headers=auth)).json()["items"]
    assert any(s["id"] == sid for s in listed)
    res = await http.patch(
        f"/api/admin/sales/{sid}", headers=auth, json={"enabled": True, "discount_pct": 30}
    )
    assert res.status_code == 200 and res.json()["discount_pct"] == 30
    assert (await http.delete(f"/api/admin/sales/{sid}", headers=auth)).status_code == 200


# --- users actions ------------------------------------------------------------------


async def test_user_balance_action_creates_transaction(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, container = client
    auth = await _login(http)
    # create an end user via the cabinet (auto-upsert)
    res = await http.get("/api/cabinet/me", headers=_tma_headers())
    assert res.status_code == 200, res.text
    user_id = res.json()["user"]["id"]

    res = await http.post(
        f"/api/admin/users/{user_id}/balance", headers=auth, json={"amount_minor": 50000}
    )
    assert res.status_code == 200
    async with container.uow() as uow:
        user = await uow.users.get(user_id)
        assert user is not None and user.balance_minor == 50000
        txs = await uow.transactions.list(user_id=user_id)
        assert len(txs) == 1 and txs[0].amount_minor == 50000

    # blocking staff is refused
    res = await http.post("/api/admin/users/1/block", headers=auth)
    assert res.status_code == 400


# --- cabinet flow ----------------------------------------------------------------------


async def test_cabinet_auth_rejects_bad_signature(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, _ = client
    res = await http.get(
        "/api/cabinet/me", headers={"Authorization": "tma hash=deadbeef&auth_date=1"}
    )
    assert res.status_code == 401


async def test_cabinet_purchase_with_balance(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, container = client
    auth = await _login(http)
    tma = _tma_headers()

    # plan via admin API
    res = await http.post(
        "/api/admin/plans",
        headers=auth,
        json={
            "name": "Test Plan",
            "traffic_limit_gb": 100,
            "device_limit": 3,
            "durations": [{"days": 30, "price_minor": 19900}],
        },
    )
    assert res.status_code == 200
    plan_id = res.json()["id"]

    user_id = (await http.get("/api/cabinet/me", headers=tma)).json()["user"]["id"]
    await http.post(
        f"/api/admin/users/{user_id}/balance", headers=auth, json={"amount_minor": 50000}
    )

    # insufficient -> then ok
    res = await http.post(
        "/api/cabinet/purchase",
        headers=tma,
        json={"plan_id": plan_id, "days": 30, "method": "balance"},
    )
    assert res.status_code == 200, res.text

    me = (await http.get("/api/cabinet/me", headers=tma)).json()
    assert me["subscription"] is not None
    assert me["subscription"]["status"] == "active"
    assert me["user"]["balance_minor"] == 50000 - 19900
    assert container.remnawave_client.created_count() == 1

    # connection endpoint serves the provisioned URL + per-app download links
    res = await http.get("/api/cabinet/connection", headers=tma)
    assert res.status_code == 200
    conn = res.json()
    assert conn["subscription_url"]
    happ = next(a for a in conn["apps"] if a["key"] == "happ")
    # The reported bug: the Windows download must be the owner's app, not Hiddify's repo.
    assert "happ-desktop" in happ["stores"]["windows"]
    # the panel has no subscription-page config -> the mini-app keeps the CONNECTION_APPS wizard
    assert conn["platforms"] is None


async def test_cabinet_connection_apps_from_panel_subscription_page(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, container = client
    auth = await _login(http)
    tma = _tma_headers(tg_id=777000333)
    fixture = Path(__file__).parents[1] / "fixtures" / "subpage_config.json"
    container.remnawave_client.subpage_config = json.loads(fixture.read_text(encoding="utf-8"))[
        "response"
    ]["config"]
    res = await http.post(
        "/api/admin/plans",
        headers=auth,
        json={"name": "Panel apps", "durations": [{"days": 30, "price_minor": 10000}]},
    )
    plan_id = res.json()["id"]
    uid = (await http.get("/api/cabinet/me", headers=tma)).json()["user"]["id"]
    await http.post(f"/api/admin/users/{uid}/balance", headers=auth, json={"amount_minor": 50000})
    res = await http.post(
        "/api/cabinet/purchase",
        headers=tma,
        json={"plan_id": plan_id, "days": 30, "method": "balance"},
    )
    assert res.status_code == 200, res.text

    conn = (await http.get("/api/cabinet/connection", headers=tma)).json()
    url = conn["subscription_url"]
    plats = {p["key"]: p for p in conn["platforms"]}
    ios = [a["label"] for a in plats["ios"]["apps"]]
    assert ios == ["Happ", "Clash Mi", "v2RayTun", "Shadowrocket", "INCY"]  # panel order + INCY
    # import links go out signed (/dl opens only those) — and the signed URL really opens
    happ = plats["ios"]["apps"][0]
    secret = container.settings.app.jwt_secret
    for link in (
        happ["deep_link"],
        happ["blocks"][1]["buttons"][0]["url"],
        conn["deep_links"]["incy"],
    ):
        parts = urllib.parse.urlsplit(link)
        q = dict(urllib.parse.parse_qsl(parts.query))
        assert parts.path == "/dl" and verify_dl(q["to"], q["sig"], secret)
        assert (await http.get(f"/dl?{parts.query}")).status_code == 200
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(happ["deep_link"]).query))
    assert q["to"] == f"happ://add/{url}"
    assert plats["windows"]["apps"][0]["label"] == "FlClashX"
    # back-compat fields for an older cached mini-app stay as they were
    assert [a["key"] for a in conn["apps"]] == ["happ", "incy"]

    # owner switch: off -> back to the CONNECTION_APPS list only
    res = await http.patch(
        "/api/admin/settings", headers=auth, json={"changes": {"CONNECTION_APPS_FROM_PANEL": False}}
    )
    assert res.status_code == 200, res.text
    conn = (await http.get("/api/cabinet/connection", headers=tma)).json()
    assert conn["platforms"] is None


async def test_cabinet_purchase_insufficient_balance(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, container = client
    auth = await _login(http)
    tma = _tma_headers(tg_id=555000222)
    res = await http.post(
        "/api/admin/plans",
        headers=auth,
        json={"name": "Pricey", "durations": [{"days": 30, "price_minor": 100000}]},
    )
    plan_id = res.json()["id"]
    await http.get("/api/cabinet/me", headers=tma)  # upsert
    res = await http.post(
        "/api/cabinet/purchase",
        headers=tma,
        json={"plan_id": plan_id, "days": 30, "method": "balance"},
    )
    assert res.status_code == 402
    assert container.remnawave_client.created_count() == 0


async def test_cabinet_reset_link(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, _ = client
    auth = await _login(http)
    tma = _tma_headers(tg_id=666000444)
    res = await http.post(
        "/api/admin/plans",
        headers=auth,
        json={"name": "Reset", "durations": [{"days": 30, "price_minor": 10000}]},
    )
    plan_id = res.json()["id"]
    uid = (await http.get("/api/cabinet/me", headers=tma)).json()["user"]["id"]
    await http.post(f"/api/admin/users/{uid}/balance", headers=auth, json={"amount_minor": 50000})
    res = await http.post(
        "/api/cabinet/purchase",
        headers=tma,
        json={"plan_id": plan_id, "days": 30, "method": "balance"},
    )
    assert res.status_code == 200, res.text
    res = await http.post("/api/cabinet/subscription/reset-link", headers=tma)
    assert res.status_code == 200, res.text
    assert res.json()["subscription_url"]
    # rate-limited on an immediate retry
    assert (await http.post("/api/cabinet/subscription/reset-link", headers=tma)).status_code == 429


async def test_cabinet_traffic(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, _ = client
    auth = await _login(http)
    tma = _tma_headers(tg_id=777000999)
    # no subscription yet -> zeros + empty series
    res = await http.get("/api/cabinet/traffic", headers=tma)
    assert res.status_code == 200 and res.json()["series"] == []
    # after a purchase -> current usage + limit reported
    r = await http.post(
        "/api/admin/plans",
        headers=auth,
        json={
            "name": "Traf",
            "traffic_limit_gb": 100,
            "durations": [{"days": 30, "price_minor": 10000}],
        },
    )
    plan_id = r.json()["id"]
    uid = (await http.get("/api/cabinet/me", headers=tma)).json()["user"]["id"]
    await http.post(f"/api/admin/users/{uid}/balance", headers=auth, json={"amount_minor": 50000})
    await http.post(
        "/api/cabinet/purchase",
        headers=tma,
        json={"plan_id": plan_id, "days": 30, "method": "balance"},
    )
    body = (await http.get("/api/cabinet/traffic", headers=tma)).json()
    assert "used_bytes" in body
    assert body["limit_bytes"] == 100 * 1024**3


async def test_blacklist_crud(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, _ = client
    auth = await _login(http)
    res = await http.post(
        "/api/admin/blacklist", headers=auth, json={"telegram_id": 999, "reason": "spam"}
    )
    assert res.status_code == 200, res.text
    dup = await http.post("/api/admin/blacklist", headers=auth, json={"telegram_id": 999})
    assert dup.status_code == 409
    items = (await http.get("/api/admin/blacklist", headers=auth)).json()["items"]
    assert 999 in [e["telegram_id"] for e in items]
    assert (await http.delete("/api/admin/blacklist/999", headers=auth)).status_code == 200
    assert (await http.delete("/api/admin/blacklist/999", headers=auth)).status_code == 404


# --- servers sync -------------------------------------------------------------------------


async def test_servers_sync_mirrors_nodes(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, _ = client
    auth = await _login(http)
    res = await http.post("/api/admin/servers/sync", headers=auth)
    assert res.status_code == 200
    body = res.json()
    assert body["synced"] >= 1
    assert body["items"][0]["status"] in ("online", "offline", "maintenance")

    # for-sale toggle persists
    node_id = body["items"][0]["id"]
    res = await http.patch(
        f"/api/admin/servers/{node_id}", headers=auth, json={"is_for_sale": False}
    )
    assert res.status_code == 200
    res = await http.get("/api/admin/servers", headers=auth)
    assert res.json()["items"][0]["is_for_sale"] is False


async def test_squad_rename_and_reset(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    """Своё название сквада: сохраняется, панельное видно рядом, пустая строка сбрасывает."""
    http, _ = client
    auth = await _login(http)
    await http.post("/api/admin/servers/sync", headers=auth)  # mirrors the fake squad
    squads = (await http.get("/api/admin/servers", headers=auth)).json()["squads"]
    assert squads and squads[0]["name"] == "test-squad"
    sq_id = squads[0]["id"]

    res = await http.patch(
        f"/api/admin/servers/squads/{sq_id}", headers=auth, json={"display_name": "🇩🇪 Германия"}
    )
    assert res.status_code == 200
    assert res.json()["squad"]["name"] == "🇩🇪 Германия"
    assert res.json()["squad"]["original_name"] == "test-squad"

    # пустая строка -> назад к панельному имени
    res = await http.patch(
        f"/api/admin/servers/squads/{sq_id}", headers=auth, json={"display_name": "  "}
    )
    assert res.json()["squad"]["name"] == "test-squad"

    res = await http.patch(
        "/api/admin/servers/squads/999999", headers=auth, json={"display_name": "x"}
    )
    assert res.status_code == 404


async def test_broadcast_templates_crud(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    """Save a composer preset, see it listed, overwrite by name, then delete it."""
    http, _ = client
    auth = await _login(http)
    payload = {
        "name": "Скидка 20%",
        "text": "🔥 <b>Скидка!</b>",
        "extras": {"btnOn": True, "btnText": "Купить", "btnAction": "buy"},
    }
    res = await http.post("/api/admin/broadcasts/templates", headers=auth, json=payload)
    assert res.status_code == 200
    tpl_id = res.json()["template"]["id"]

    items = (await http.get("/api/admin/broadcasts/templates", headers=auth)).json()["items"]
    assert any(t["id"] == tpl_id and t["extras"]["btnText"] == "Купить" for t in items)

    # same name overwrites, not duplicates
    payload["text"] = "updated"
    res = await http.post("/api/admin/broadcasts/templates", headers=auth, json=payload)
    assert res.json()["template"]["text"] == "updated"
    items = (await http.get("/api/admin/broadcasts/templates", headers=auth)).json()["items"]
    assert sum(1 for t in items if t["name"] == "Скидка 20%") == 1

    # "templates" is not swallowed by the /{broadcast_id} int route
    assert (await http.get("/api/admin/broadcasts/templates", headers=auth)).status_code == 200

    assert (
        await http.request("DELETE", f"/api/admin/broadcasts/templates/{tpl_id}", headers=auth)
    ).status_code == 200
    items = (await http.get("/api/admin/broadcasts/templates", headers=auth)).json()["items"]
    assert all(t["id"] != tpl_id for t in items)


# --- promocodes ------------------------------------------------------------------------------


async def test_promocode_lifecycle(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, _ = client
    auth = await _login(http)
    res = await http.post(
        "/api/admin/promocodes",
        headers=auth,
        json={"reward_type": "balance", "reward_value": 10000, "max_activations": 5},
    )
    assert res.status_code == 200
    promo_id, code = res.json()["id"], res.json()["code"]

    # cabinet user applies it -> balance credited
    tma = _tma_headers(tg_id=444000333)
    await http.get("/api/cabinet/me", headers=tma)
    res = await http.post("/api/cabinet/promocode", headers=tma, json={"code": code})
    assert res.status_code == 200 and res.json()["ok"] is True
    me = (await http.get("/api/cabinet/me", headers=tma)).json()
    assert me["user"]["balance_minor"] == 10000

    # re-apply rejected
    res = await http.post("/api/cabinet/promocode", headers=tma, json={"code": code})
    assert res.json()["ok"] is False

    res = await http.delete(f"/api/admin/promocodes/{promo_id}", headers=auth)
    assert res.status_code == 200


# --- demo mode -------------------------------------------------------------------------------


async def test_demo_login_read_only(
    client: tuple[httpx.AsyncClient, ApiTestContainer], monkeypatch: pytest.MonkeyPatch
) -> None:
    http, container = client
    # off by default -> 404
    assert (await http.post("/api/admin/auth/demo")).status_code == 404
    assert (await http.get("/api/admin/auth/demo")).json() == {"enabled": False}

    monkeypatch.setattr(container.settings.admin, "demo_enabled", True)
    res = await http.post("/api/admin/auth/demo")
    assert res.status_code == 200
    assert res.json()["role"] == "PREVIEW"
    demo_auth = {"Authorization": f"Bearer {res.json()['token']}"}

    # reads work
    assert (await http.get("/api/admin/dashboard", headers=demo_auth)).status_code == 200
    assert (await http.get("/api/admin/settings", headers=demo_auth)).status_code == 200
    # mutations are blocked
    res = await http.patch(
        "/api/admin/settings", headers=demo_auth, json={"changes": {"TRIAL_ENABLED": False}}
    )
    assert res.status_code == 403
    assert (await http.post("/api/admin/servers/sync", headers=demo_auth)).status_code == 403

    # demo cannot log in through the password form
    res = await http.post("/api/admin/auth/login", json={"username": "demo", "password": ""})
    assert res.status_code in (401, 422)

    # switching demo off kills existing demo sessions
    monkeypatch.setattr(container.settings.admin, "demo_enabled", False)
    assert (await http.get("/api/admin/dashboard", headers=demo_auth)).status_code == 401


async def test_bootstrap_public_urls_autowires_bot_miniapp_link(
    client: tuple[httpx.AsyncClient, ApiTestContainer], monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.web.routes.admin.maintenance import bootstrap_public_urls

    _, container = client
    monkeypatch.setattr(container.settings.web, "public_url", "https://vpn.example.com")
    await bootstrap_public_urls(container)
    async with container.uow() as uow:
        cfg = container.bot_config
        # Trailing slash is required so the mini-app's relative assets resolve (see 1.2.8).
        assert (
            str(await cfg.value(uow, "SUBSCRIPTION_MINI_APP_URL")) == "https://vpn.example.com/app/"
        )
        # /web/ — the cabinet SPA lives there ("/" is the landing). A bare host also
        # broke the OAuth callback, which must return to the SPA.
        assert str(await cfg.value(uow, "CABINET_URL")) == "https://vpn.example.com/web/"
        # a value the owner set by hand is never overwritten on the next boot
        await cfg.set_values(uow, {"SUBSCRIPTION_MINI_APP_URL": "https://custom.example/mini"})
        await uow.commit()
    await bootstrap_public_urls(container)
    async with container.uow() as uow:
        keep = str(await container.bot_config.value(uow, "SUBSCRIPTION_MINI_APP_URL"))
        assert keep == "https://custom.example/mini"


# --- migration (bedolaga / 3x-ui) -------------------------------------------------------


def _bedolaga_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE users (
            id INTEGER PRIMARY KEY, telegram_id INTEGER, username TEXT, first_name TEXT,
            last_name TEXT, status TEXT, language TEXT, balance_kopeks INTEGER,
            has_had_paid_subscription BOOLEAN, has_made_first_topup BOOLEAN,
            referred_by_id INTEGER, referral_code TEXT, referral_commission_percent INTEGER,
            remnawave_uuid TEXT, created_at TIMESTAMP
        );
        CREATE TABLE subscriptions (
            id INTEGER PRIMARY KEY, user_id INTEGER, status TEXT, is_trial BOOLEAN,
            start_date TIMESTAMP, end_date TIMESTAMP, traffic_limit_gb INTEGER,
            traffic_used_gb REAL, subscription_url TEXT, subscription_crypto_link TEXT,
            device_limit INTEGER, connected_squads TEXT, autopay_enabled BOOLEAN,
            autopay_days_before INTEGER, autopay_period_days INTEGER,
            remnawave_short_uuid TEXT, remnawave_uuid TEXT, remnawave_short_id TEXT,
            tariff_id INTEGER, created_at TIMESTAMP
        );
        CREATE TABLE transactions (
            id INTEGER PRIMARY KEY, user_id INTEGER, type TEXT, amount_kopeks INTEGER,
            description TEXT, payment_method TEXT, external_id TEXT, is_completed BOOLEAN,
            created_at TIMESTAMP, completed_at TIMESTAMP
        );
        CREATE TABLE promocodes (
            id INTEGER PRIMARY KEY, code TEXT, type TEXT, balance_bonus_kopeks INTEGER,
            subscription_days INTEGER, max_uses INTEGER, valid_until TIMESTAMP,
            is_active BOOLEAN, first_purchase_only BOOLEAN
        );
        CREATE TABLE tariffs (id INTEGER PRIMARY KEY, name TEXT);
        """
    )
    conn.execute(
        "INSERT INTO users VALUES (1, 555001, 'mig_alice', 'Alice', NULL, 'active', 'ru', "
        "12345, 1, 1, NULL, 'refMigAli1', NULL, "
        "'6f9619ff-8b86-4d01-b42d-00cf4fc964ff', '2025-01-15 12:00:00')"
    )
    conn.execute(
        "INSERT INTO subscriptions VALUES (1, 1, 'active', 0, '2025-01-15 12:00:00', "
        "'2099-01-01 00:00:00', 100, 1.5, 'https://sub.old/abc', NULL, 3, '[\"sq-1\"]', "
        "0, 3, NULL, 'shortuuid1', NULL, 'a1b2c3', 7, '2025-01-15 12:00:00')"
    )
    conn.execute(
        "INSERT INTO transactions VALUES (1, 1, 'deposit', 19900, NULL, 'pal24', "
        "'ext-mig-1', 1, '2025-05-01 10:00:00', '2025-05-01 10:01:00')"
    )
    conn.execute("INSERT INTO promocodes VALUES (1, 'MIG10', 'discount', 10, 24, 50, NULL, 1, 0)")
    conn.execute("INSERT INTO tariffs VALUES (7, 'Pro')")
    conn.commit()
    conn.close()


async def test_migration_bedolaga_upload_probe_run(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http, container = client
    monkeypatch.chdir(tmp_path)  # migration_inbox/ is created relative to CWD
    auth = await _login(http)

    src = tmp_path / "bot.db"
    _bedolaga_db(src)
    res = await http.post(
        "/api/admin/migration/upload",
        headers=auth,
        files={"file": ("bot.db", src.read_bytes(), "application/octet-stream")},
    )
    assert res.status_code == 200, res.text
    file_id = res.json()["file_id"]

    res = await http.post(
        "/api/admin/migration/bedolaga/probe", headers=auth, json={"file_id": file_id}
    )
    assert res.status_code == 200, res.text
    assert res.json()["ok"] is True
    assert res.json()["counts"]["users"] == 1

    res = await http.post(
        "/api/admin/migration/bedolaga/run", headers=auth, json={"file_id": file_id}
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["ok"] is True
    assert body["users_created"] == 1
    assert body["subscriptions"] == 1
    assert body["transactions"] == 1
    assert not (tmp_path / "migration_inbox" / f"{file_id}.src").exists()

    async with container.uow() as uow:
        user = await uow.users.find_one(telegram_id=555001)
        assert user is not None
        assert user.balance_minor == 12345  # kopeks adopted 1:1, not x100
        sub = await uow.subscriptions.find_one(user_id=user.id)
        assert sub is not None and str(sub.remnawave_uuid) == "6f9619ff-8b86-4d01-b42d-00cf4fc964ff"
        txn = await uow.transactions.find_one(external_id="ext-mig-1")
        assert txn is not None and txn.gateway_type is not None
        assert txn.gateway_type.value == "paypalych"  # pal24 -> paypalych


def _xui_db(path: Path) -> None:
    clients = {
        "clients": [
            {
                "id": "2d5a1f39-3c8e-4d5e-9a1b-0c2d3e4f5a6b",
                "email": "mike",
                "flow": "xtls-rprx-vision",
                "totalGB": 10737418240,
                "expiryTime": 4102444800000,
                "enable": True,
                "tgId": 555777,
                "subId": "mikesub123456789",
            }
        ]
    }
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE inbounds (
            id INTEGER PRIMARY KEY, user_id INTEGER, up INTEGER, down INTEGER, total INTEGER,
            remark TEXT, enable BOOLEAN, expiry_time INTEGER, listen TEXT, port INTEGER,
            protocol TEXT, settings TEXT, stream_settings TEXT, tag TEXT, sniffing TEXT
        );
        CREATE TABLE client_traffics (
            id INTEGER PRIMARY KEY, inbound_id INTEGER, enable BOOLEAN, email TEXT,
            up INTEGER, down INTEGER, expiry_time INTEGER, total INTEGER, reset INTEGER
        );
        """
    )
    conn.execute(
        "INSERT INTO inbounds VALUES (1, 1, 0, 0, 0, 'DE-Reality', 1, 0, '', 443, 'vless', "
        "?, '{}', 'inbound-1', '{}')",
        (json.dumps(clients),),
    )
    conn.execute(
        "INSERT INTO client_traffics VALUES (1, 1, 1, 'mike', 1000, 2000, 4102444800000, "
        "10737418240, 0)"
    )
    conn.commit()
    conn.close()


async def test_migration_threexui_creates_panel_users(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http, container = client
    monkeypatch.chdir(tmp_path)
    auth = await _login(http)

    src = tmp_path / "x-ui.db"
    _xui_db(src)
    res = await http.post(
        "/api/admin/migration/upload",
        headers=auth,
        files={"file": ("x-ui.db", src.read_bytes(), "application/octet-stream")},
    )
    assert res.status_code == 200, res.text
    file_id = res.json()["file_id"]

    res = await http.post(
        "/api/admin/migration/threexui/probe", headers=auth, json={"file_id": file_id}
    )
    assert res.status_code == 200, res.text
    probe_body = res.json()
    assert probe_body["ok"] is True
    assert probe_body["counts"]["with_telegram"] == 1
    assert probe_body["squads"], "probe must list panel squads"
    squad_uuid = probe_body["squads"][0]["uuid"]

    # No squad -> panel users would end up with zero inbounds; the server refuses.
    res = await http.post(
        "/api/admin/migration/threexui/run", headers=auth, json={"file_id": file_id}
    )
    assert res.status_code == 400

    res = await http.post(
        "/api/admin/migration/threexui/run",
        headers=auth,
        json={"file_id": file_id, "squad_uuid": squad_uuid},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["ok"] is True
    assert body["panel_users_created"] == 1

    assert len(container.remnawave_client.users) == 1  # created on the panel
    async with container.uow() as uow:
        user = await uow.users.find_one(telegram_id=555777)
        assert user is not None
        sub = await uow.subscriptions.find_one(user_id=user.id)
        assert sub is not None
        assert sub.short_id == "mikesub123456789"[:16]
        assert sub.traffic_limit_bytes == 10737418240  # totalGB is bytes, adopted verbatim


# --- telemetry / global error handling --------------------------------------------------


async def test_unhandled_error_returns_500_with_error_id(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, _ = client
    app = http._transport.app  # type: ignore[attr-defined]

    @app.get("/api/__telemetry_boom")
    async def _boom() -> None:
        raise RuntimeError("kaboom secret=topsecret")

    # The public site is mounted at "/" as a catch-all; move this late route ahead of it.
    app.router.routes.insert(0, app.router.routes.pop())

    # Starlette re-raises after the 500 handler runs (for server-side logging); uvicorn
    # swallows it and the client still gets the response. Emulate that, don't re-raise.
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as raw:
        res = await raw.get("/api/__telemetry_boom")
        assert res.status_code == 500
        body = res.json()
        assert body["ok"] is False
        assert body["error_id"].startswith("E")
        # The stack / exception text must never reach the client.
        assert "kaboom" not in res.text and "topsecret" not in res.text

        # A real 4xx (HTTPException) is NOT swallowed into a 500 by the catch-all handler.
        assert (await raw.get("/api/admin/dashboard")).status_code == 401
        assert (await raw.get("/api/nonexistent-route-xyz")).status_code == 404


# --- payment webhook route: enqueue-failure fallback ------------------------------------


class _StubGatewayBase(BasePaymentGateway):
    """Route-facing stub: webhook verification always succeeds with a canned result."""

    gateway_type = PaymentGatewayType.YOOKASSA

    def __init__(self, result: WebhookResult) -> None:
        super().__init__({})
        self._result = result

    @property
    def capabilities(self) -> GatewayCapabilities:
        return GatewayCapabilities(currencies=frozenset({Currency.RUB}))

    async def create_payment(self, ctx: PaymentContext) -> PaymentResult:
        raise NotImplementedError

    async def handle_webhook(self, request: WebhookRequest) -> WebhookResult:
        return self._result


class _PollableStubGateway(_StubGatewayBase):
    async def fetch_status(self, external_id: str) -> WebhookResult | None:
        return None  # overriding fetch_status marks the gateway reconciler-pollable


class _StubFactory:
    def __init__(self, gateway: BasePaymentGateway) -> None:
        self._gateway = gateway

    def create(self, gt: PaymentGatewayType, settings: dict) -> BasePaymentGateway:
        return self._gateway

    def supported(self) -> set[PaymentGatewayType]:
        return {PaymentGatewayType.YOOKASSA}


async def _seed_webhook_txn(
    container: ApiTestContainer, *, age: dt.timedelta = dt.timedelta(seconds=0)
) -> uuid_mod.UUID:
    from src.application.services.ids import generate_referral_code
    from src.core.enums import AuthType, Role

    async with container.uow() as uow:
        user = await uow.users.add(
            User(
                telegram_id=987654,
                auth_type=AuthType.TELEGRAM,
                role=Role.USER,
                referral_code=generate_referral_code(),
            )
        )
        await uow.flush()
        txn = Transaction(
            user_id=user.id,
            type=TransactionType.DEPOSIT,
            status=TransactionStatus.PENDING,
            amount_minor=10000,
            currency=Currency.RUB,
            gateway_type=PaymentGatewayType.YOOKASSA,
            external_id=f"wh-{uuid_mod.uuid4().hex[:8]}",
            created_at=dt.datetime.now(dt.UTC) - age,
        )
        uow.session.add(txn)
        gw = PaymentGatewayModel(type=PaymentGatewayType.YOOKASSA, is_active=True, settings={})
        uow.session.add(gw)
        await uow.commit()
        return txn.payment_id


async def _post_webhook_with_dead_broker(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
    monkeypatch: pytest.MonkeyPatch,
    *,
    pollable: bool,
    txn_age: dt.timedelta = dt.timedelta(seconds=0),
) -> tuple[httpx.Response, int]:
    """Seed a txn, break the broker enqueue, POST the webhook; returns (response, kiq calls)."""
    import src.web.routes.payments as payments_route

    http, container = client
    payment_id = await _seed_webhook_txn(container, age=txn_age)
    result = WebhookResult(status=TransactionStatus.COMPLETED, payment_id=payment_id)
    stub = _PollableStubGateway(result) if pollable else _StubGatewayBase(result)
    monkeypatch.setattr(container, "gateway_factory", _StubFactory(stub))
    monkeypatch.setattr(payments_route, "_ENQUEUE_PAUSES", (0.0, 0.0, 0.0))

    calls = 0

    async def _kiq_down(*args: object, **kwargs: object) -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError("redis down")

    monkeypatch.setattr(payments_route.process_payment, "kiq", _kiq_down)
    res = await http.post("/api/v1/payments/yookassa", content=b"{}")
    return res, calls


async def test_webhook_enqueue_failure_defers_to_reconciler_for_pollable_gateway(
    client: tuple[httpx.AsyncClient, ApiTestContainer], monkeypatch: pytest.MonkeyPatch
) -> None:
    res, calls = await _post_webhook_with_dead_broker(client, monkeypatch, pollable=True)
    assert res.status_code == 200
    assert res.json() == {"accepted": True}
    assert calls == 3  # all three enqueue attempts were made before deferring


async def test_webhook_enqueue_failure_503_for_non_pollable_gateway(
    client: tuple[httpx.AsyncClient, ApiTestContainer], monkeypatch: pytest.MonkeyPatch
) -> None:
    # No status API to poll -> the provider must redeliver; acking would lose the payment.
    res, calls = await _post_webhook_with_dead_broker(client, monkeypatch, pollable=False)
    assert res.status_code == 503
    assert calls == 3


async def test_webhook_enqueue_failure_503_when_txn_outside_reconciler_window(
    client: tuple[httpx.AsyncClient, ApiTestContainer], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pollable gateway BUT the txn is older than the reconciler's 24h sweep -> ack would
    # strand the payment forever, so the provider must redeliver.
    res, _ = await _post_webhook_with_dead_broker(
        client, monkeypatch, pollable=True, txn_age=dt.timedelta(hours=25)
    )
    assert res.status_code == 503


async def test_promogroup_crud_and_single_default(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, _ = client
    auth = await _login(http)

    # create two groups, both flagged default
    a = await http.post(
        "/api/admin/promogroups",
        headers=auth,
        json={"name": "Silver", "priority": 10, "is_default": True, "server_discount_pct": 5},
    )
    assert a.status_code == 200, a.text
    assert a.json()["is_default"] is True

    b = await http.post(
        "/api/admin/promogroups",
        headers=auth,
        json={"name": "Gold", "priority": 20, "is_default": True, "server_discount_pct": 15},
    )
    assert b.status_code == 200, b.text
    gold_id = b.json()["id"]

    # only the most recent default survives -> exactly one is_default across the list
    rows = (await http.get("/api/admin/promogroups", headers=auth)).json()["items"]
    defaults = [g for g in rows if g["is_default"]]
    assert [g["name"] for g in defaults] == ["Gold"]
    # sorted by priority desc
    assert [g["name"] for g in rows] == ["Gold", "Silver"]

    # duplicate name -> 409
    dup = await http.post("/api/admin/promogroups", headers=auth, json={"name": "Gold"})
    assert dup.status_code == 409

    # patch discounts + period map cleaning (bad keys dropped, pct clamped)
    patched = await http.patch(
        f"/api/admin/promogroups/{gold_id}",
        headers=auth,
        json={"server_discount_pct": 25, "period_discounts": {"30": 200, "x": 5, "0": 9}},
    )
    assert patched.status_code == 200, patched.text
    body = patched.json()
    assert body["server_discount_pct"] == 25
    assert body["period_discounts"] == {"30": 100}  # clamped to 100, "x"/"0" dropped

    # delete
    assert (await http.delete(f"/api/admin/promogroups/{gold_id}", headers=auth)).status_code == 200
    names = [
        g["name"] for g in (await http.get("/api/admin/promogroups", headers=auth)).json()["items"]
    ]
    assert names == ["Silver"]


async def test_grant_subscription_from_admin(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    """Operator ask: hand a user a SUBSCRIPTION (a tariff), not just days.

    /extend 400s when the user has none, so this was impossible from the cabinet. /grant
    provisions it from a plan, and re-granting the same plan extends the SAME panel account
    instead of minting a duplicate.
    """
    from src.application.services.ids import generate_referral_code
    from src.core.enums import AuthType
    from src.infrastructure.database.models.user import User
    from tests.factories import make_plan

    http, container = client
    async with container.uow() as uow:
        plan, _ = await make_plan(uow, code="grant-plan")
        buyer = User(
            telegram_id=777001,
            auth_type=AuthType.TELEGRAM,
            referral_code=generate_referral_code(),
        )
        await uow.users.add(buyer)
        await uow.commit()
        user_id, plan_id = buyer.id, plan.id

    auth = await _login(http)
    # без подписки /extend бессилен — ровно то, на что жаловался оператор
    assert (
        await http.post(f"/api/admin/users/{user_id}/extend", json={"days": 30}, headers=auth)
    ).status_code == 400

    res = await http.post(
        f"/api/admin/users/{user_id}/grant", json={"plan_id": plan_id, "days": 30}, headers=auth
    )
    assert res.status_code == 200, res.text
    async with container.uow() as uow:
        user = await uow.users.get(user_id)
        assert user is not None and user.current_subscription_id is not None
        sub = await uow.subscriptions.get(user.current_subscription_id)
        assert sub is not None and sub.plan_id == plan_id
        assert sub.expire_at is not None
        assert not user.has_had_paid_subscription  # подарок ≠ покупка
        first_uuid, first_expire = sub.remnawave_uuid, sub.expire_at

    # повторная выдача того же тарифа = продление той же учётки на панели
    res2 = await http.post(
        f"/api/admin/users/{user_id}/grant", json={"plan_id": plan_id, "days": 30}, headers=auth
    )
    assert res2.status_code == 200, res2.text
    async with container.uow() as uow:
        user = await uow.users.get(user_id)
        assert user is not None
        sub = await uow.subscriptions.get(user.current_subscription_id or 0)
        assert sub is not None
        assert sub.remnawave_uuid == first_uuid  # без дубля на панели
        assert sub.expire_at is not None and sub.expire_at > first_expire
        assert len(await uow.subscriptions.list(user_id=user_id)) == 1


async def test_customer_actions_discount_trial_message(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    """Operator ask (competitor parity): set a discount, revoke/restore the trial and DM the
    customer straight from their card."""
    from src.application.services.ids import generate_referral_code
    from src.core.enums import AuthType
    from src.infrastructure.database.models.user import User

    http, container = client
    async with container.uow() as uow:
        buyer = User(
            telegram_id=778899,
            auth_type=AuthType.TELEGRAM,
            referral_code=generate_referral_code(),
        )
        await uow.users.add(buyer)
        await uow.commit()
        user_id = buyer.id

    auth = await _login(http)
    assert (
        await http.post(f"/api/admin/users/{user_id}/discount", json={"percent": 25}, headers=auth)
    ).status_code == 200
    assert (
        await http.post(
            f"/api/admin/users/{user_id}/trial", json={"available": False}, headers=auth
        )
    ).status_code == 200
    assert (
        await http.post(
            f"/api/admin/users/{user_id}/message", json={"text": "привет"}, headers=auth
        )
    ).status_code == 200

    async with container.uow() as uow:
        user = await uow.users.get(user_id)
        assert user is not None
        assert user.personal_discount_pct == 25
        assert user.is_trial_available is False

    # границы: скидка вне 0..100 отклоняется, а не портит цену
    assert (
        await http.post(f"/api/admin/users/{user_id}/discount", json={"percent": 150}, headers=auth)
    ).status_code == 422
    # синк без подписки на панели — понятная 400, а не 500
    assert (await http.post(f"/api/admin/users/{user_id}/sync", headers=auth)).status_code == 400


async def test_message_reports_undelivered(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    """Бот заблокирован / чат не найден -> админ видит ошибку, а не «отправлено»."""
    from src.application.services.ids import generate_referral_code
    from src.core.enums import AuthType
    from src.infrastructure.database.models.user import User

    http, container = client

    class _DeadNotifier:
        async def notify_user(self, telegram_id: int, text: str) -> bool:
            return False  # Telegram отверг сообщение

    container.notifier = _DeadNotifier()  # type: ignore[assignment]
    async with container.uow() as uow:
        u = User(
            telegram_id=778800,
            auth_type=AuthType.TELEGRAM,
            referral_code=generate_referral_code(),
        )
        await uow.users.add(u)
        await uow.commit()
        uid = u.id

    auth = await _login(http)
    res = await http.post(f"/api/admin/users/{uid}/message", json={"text": "т"}, headers=auth)
    assert res.status_code == 502
    assert "не доставлено" in res.text


# --- manual user onboarding (technician registers a cash/router customer) -----------------


async def test_create_user_by_telegram_id(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, _ = client
    auth = await _login(http)
    res = await http.post(
        "/api/admin/users",
        headers=auth,
        json={"telegram_id": 909090, "username": "@newguy", "first_name": "Coстя"},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["telegram_id"] == 909090
    assert body["username"] == "newguy"  # leading @ stripped
    assert body["current_subscription_id"] is None


async def test_create_user_by_email(client: tuple[httpx.AsyncClient, ApiTestContainer]) -> None:
    http, _ = client
    auth = await _login(http)
    res = await http.post("/api/admin/users", headers=auth, json={"email": "Client@Example.com"})
    assert res.status_code == 200, res.text


async def test_create_user_requires_telegram_id_or_email(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, _ = client
    auth = await _login(http)
    res = await http.post("/api/admin/users", headers=auth, json={"username": "onlyname"})
    assert res.status_code == 422


async def test_create_user_rejects_duplicate_telegram_id(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, _ = client
    auth = await _login(http)
    body = {"telegram_id": 42424242}
    first = await http.post("/api/admin/users", headers=auth, json=body)
    assert first.status_code == 200
    second = await http.post("/api/admin/users", headers=auth, json=body)
    assert second.status_code == 409


async def test_create_user_rejects_duplicate_email(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, _ = client
    auth = await _login(http)
    first = await http.post("/api/admin/users", headers=auth, json={"email": "dup@example.com"})
    assert first.status_code == 200
    second = await http.post("/api/admin/users", headers=auth, json={"email": "DUP@example.com"})
    assert second.status_code == 409


# --- «Клиенты»: list, manual add, quick actions, service accounts ---------------------------


async def _subscribed(
    container: ApiTestContainer, telegram_id: int, *, days: int = 30, **user_fields: Any
) -> tuple[int, int]:
    """A bot user with a live subscription provisioned on the fake panel."""
    from src.application.dto.pricing import PurchaseRequest
    from tests.factories import make_plan, make_user

    async with container.uow() as uow:
        user = await make_user(uow, telegram_id=telegram_id, **user_fields)
        plan, _ = await make_plan(uow, code=f"p{telegram_id}")
        req = PurchaseRequest(
            user_id=user.id, plan_id=plan.id, duration_days=days, currency=Currency.RUB
        )
        sub = await container.subscriptions.grant(uow, user=user, plan=plan, req=req)
        await uow.commit()
        return user.id, sub.id


async def test_clients_list_counters_and_panel_columns(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    import dataclasses

    from src.core.enums import SubscriptionStatus
    from src.infrastructure.database.models.subscription import Subscription

    http, container = client
    auth = await _login(http)
    uid, sid = await _subscribed(container, 5551001, username="nina")
    async with container.uow() as uow:
        sub = await uow.subscriptions.get(sid)
        assert sub is not None and sub.remnawave_uuid is not None
        panel_uuid = sub.remnawave_uuid
        # a stale ACTIVE: expired in August, its panel user deleted since
        stale = User(telegram_id=5551002, referral_code="STALE1")
        await uow.users.add(stale)
        old = Subscription(
            user_id=stale.id,
            short_id="stale0001",
            status=SubscriptionStatus.ACTIVE,
            expire_at=dt.datetime(2026, 8, 1, tzinfo=dt.UTC),
        )
        await uow.subscriptions.add(old)
        stale.current_subscription_id = old.id
        await uow.commit()
    fake = container.remnawave_client
    fake.users[panel_uuid] = dataclasses.replace(
        fake.users[panel_uuid], online_at=dt.datetime.now(dt.UTC), tag="VIP"
    )

    res = await http.get("/api/admin/users/clients?sort=id&desc=false", headers=auth)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["panel"]["ok"] is True and body["can_export"] is True
    counters = body["counters"]
    assert counters["active"] == 1
    # its panel user is gone: not in «Все» / «Истёкшие» but under «Бывшие»
    assert counters["all"] == 1 and counters["former"] == 1 and counters["expired"] == 0
    assert body["tiles"]["total"] == 1 and body["tiles"]["active"] == 1
    assert counters["online"] == 1
    row = next(r for r in body["items"] if r["id"] == uid)
    assert row["tag"] == "VIP" and row["in_panel"] is True
    assert row["panel_username"].startswith("sub_")
    # search by the start of the Telegram ID and by the panel name
    found = (await http.get("/api/admin/users/clients?q=5551001", headers=auth)).json()
    assert [r["id"] for r in found["items"]] == [uid]
    former = (await http.get("/api/admin/users/clients?chip=former", headers=auth)).json()
    assert [r["telegram_id"] for r in former["items"]] == [5551002]

    # the legacy counters agree: no inflated «active»
    legacy = (await http.get("/api/admin/users/counters", headers=auth)).json()
    assert legacy["active"] == 1 and legacy["expired"] == 1

    # CSV of the current selection
    csv_res = await http.get("/api/admin/users/clients/export?chip=active", headers=auth)
    assert csv_res.status_code == 200
    assert csv_res.headers["content-type"].startswith("text/csv")
    assert "5551001" in csv_res.text and "5551002" not in csv_res.text


async def test_clients_list_works_while_the_panel_is_down(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, container = client
    auth = await _login(http)
    uid, _ = await _subscribed(container, 5552001)

    async def down() -> list[Any]:
        raise RuntimeError("connection refused")

    container.remnawave_client.list_users = down  # type: ignore[method-assign]
    body = (await http.get("/api/admin/users/clients", headers=auth)).json()
    assert body["panel"]["ok"] is False
    assert body["panel"]["error"] == "error"  # a code, not the exception text
    row = next(r for r in body["items"] if r["id"] == uid)
    assert row["status"] == "active" and row["in_panel"] is False and row["online_at"] is None


async def test_manual_client_without_telegram_or_email(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    from src.core.enums import AuthType

    http, container = client
    auth = await _login(http)
    res = await http.post(
        "/api/admin/users/manual",
        headers=auth,
        json={
            "name": "  Бабушка   Нина tg:999 ",
            "tag": "nl_017",
            "term": "days",
            "days": 30,
            "traffic_gb": 50,
            "device_limit": 2,
        },
    )
    assert res.status_code == 200, res.text
    out = res.json()
    assert out["subscription_url"] and out["panel_username"].startswith("sub_")
    async with container.uow() as uow:
        user = await uow.users.get(out["user_id"])
        assert user is not None
        assert user.auth_type is AuthType.MANUAL
        assert user.telegram_id is None and user.email is None
        assert user.first_name == "Бабушка Нина tg:999"
        assert user.current_subscription_id == out["subscription_id"]
        sub = await uow.subscriptions.get(out["subscription_id"])
        assert sub is not None and sub.plan_id is None
        assert (sub.plan_snapshot or {}).get("source") == "manual"
        assert sub.traffic_limit_bytes == 50 * 1024**3 and sub.device_limit == 2
        panel = container.remnawave_client.users[sub.remnawave_uuid]
    assert panel.tag == "NL_017"  # upper-cased like Remnawave wants it
    # a «tg:<id>» typed into the name never reaches the panel's description
    from src.web.routes.admin.users import ManualClientIn

    body = ManualClientIn(name="Нина tg:999 TG: 12", term="forever")
    assert body.panel_description(None) == "Нина"
    assert body.panel_description(4242) == "tg:4242 Нина"
    assert ManualClientIn(name="tg:1", term="forever").panel_description(None) == "клиент"
    assert panel.expire_at is not None
    assert (
        dt.timedelta(days=29) < panel.expire_at - dt.datetime.now(dt.UTC) <= dt.timedelta(days=30)
    )
    # the audit trail
    async with container.uow() as uow:
        rows = await uow.audit.list()
        assert any(r.action == "user.create_manual" for r in rows)


async def test_manual_client_by_plan_and_forever(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    from tests.factories import make_plan

    http, container = client
    auth = await _login(http)
    async with container.uow() as uow:
        plan, _ = await make_plan(uow, code="manual-plan", device_limit=5)
        await uow.commit()
        plan_id = plan.id
    res = await http.post(
        "/api/admin/users/manual",
        headers=auth,
        json={"name": "Петя", "telegram": "700700", "term": "plan", "plan_id": plan_id, "days": 90},
    )
    assert res.status_code == 200, res.text
    async with container.uow() as uow:
        sub = await uow.subscriptions.get(res.json()["subscription_id"])
        assert sub is not None and sub.plan_id == plan_id and sub.device_limit == 5
        user = await uow.users.get(res.json()["user_id"])
        assert user is not None and user.telegram_id == 700700
        assert not user.has_had_paid_subscription  # a gift, not a purchase
    res = await http.post(
        "/api/admin/users/manual",
        headers=auth,
        json={"name": "Вечный", "email": "Eternal@Example.com", "term": "forever"},
    )
    assert res.status_code == 200, res.text
    expire = dt.datetime.fromisoformat(res.json()["expire_at"])
    assert expire - dt.datetime.now(dt.UTC) > dt.timedelta(days=3000)


async def test_manual_client_conflicts_and_validation(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, container = client
    auth = await _login(http)
    uid, _ = await _subscribed(container, 800800, username="TakenName")
    before = container.remnawave_client.created_count()

    res = await http.post(
        "/api/admin/users/manual",
        headers=auth,
        json={"name": "Дубль", "telegram": "800800", "term": "days", "days": 7},
    )
    assert res.status_code == 409
    assert res.json()["detail"]["user_id"] == uid  # «открыть карточку»
    res = await http.post(
        "/api/admin/users/manual",
        headers=auth,
        json={"name": "Дубль", "telegram": "@takenname", "term": "days", "days": 7},
    )
    assert res.status_code == 409 and res.json()["detail"]["user_id"] == uid
    for bad in (
        {"name": "x", "term": "days"},  # no days
        {"name": "x", "term": "plan", "days": 30},  # no plan
        {"name": "x", "term": "until", "until": "2020-01-01"},  # in the past
        {"name": "x", "term": "days", "days": 7, "tag": "плохая метка"},
        {"name": "   ", "term": "days", "days": 7},
        {"name": "x", "term": "days", "days": 7, "email": "not-an-email"},
        {"name": "x", "term": "until", "until": "2100-01-01"},  # past Remnawave's «forever»
    ):
        res = await http.post("/api/admin/users/manual", headers=auth, json=bad)
        assert res.status_code == 422, bad
    assert container.remnawave_client.created_count() == before  # nothing reached the panel


async def test_manual_client_panel_failure_saves_nothing(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    from src.core.exceptions import RemnawaveError

    http, container = client
    auth = await _login(http)

    async def refuse(spec: Any) -> Any:
        raise RemnawaveError("panel 400: bad payload")

    container.remnawave_client.create_user = refuse  # type: ignore[method-assign]
    async with container.uow() as uow:
        users_before = await uow.users.count()
    res = await http.post(
        "/api/admin/users/manual",
        headers=auth,
        json={"name": "Не дошёл", "term": "days", "days": 7},
    )
    assert res.status_code == 502
    async with container.uow() as uow:
        assert await uow.users.count() == users_before


async def test_manual_client_local_failure_removes_the_panel_user(
    client: tuple[httpx.AsyncClient, ApiTestContainer], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Panel user created, bot record not saved -> the panel user is removed again."""
    from src.web.routes.admin import users as users_route

    http, container = client
    auth = await _login(http)

    async def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("db went away")

    monkeypatch.setattr(users_route, "_audit_manual", broken)
    with pytest.raises(RuntimeError):
        await http.post(
            "/api/admin/users/manual",
            headers=auth,
            json={"name": "Сирота", "term": "days", "days": 7},
        )
    fake = container.remnawave_client
    assert fake.users == {} and len(fake.deleted) == 1


async def test_quick_actions_forever_and_limits(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, container = client
    auth = await _login(http)
    uid, sid = await _subscribed(container, 900900)

    res = await http.post(f"/api/admin/users/{uid}/extend", headers=auth, json={"forever": True})
    assert res.status_code == 200, res.text
    res = await http.post(
        f"/api/admin/users/{uid}/extend", headers=auth, json={"forever": True, "days": 3}
    )
    assert res.status_code == 422
    res = await http.post(
        f"/api/admin/users/{uid}/limits",
        headers=auth,
        json={"traffic_gb": 100, "device_limit": 0, "tag": "family"},
    )
    assert res.status_code == 200, res.text
    async with container.uow() as uow:
        sub = await uow.subscriptions.get(sid)
        assert sub is not None and sub.expire_at is not None
        assert sub.expire_at - dt.datetime.now(dt.UTC) > dt.timedelta(days=3000)
        assert sub.traffic_limit_bytes == 100 * 1024**3 and sub.device_limit == 0
        panel = container.remnawave_client.users[sub.remnawave_uuid]
    assert panel.tag == "FAMILY" and panel.traffic_limit_bytes == 100 * 1024**3
    assert panel.device_limit == 0  # 0 on the panel = no device limit
    bad = await http.post(f"/api/admin/users/{uid}/limits", headers=auth, json={"tag": "a-b"})
    assert bad.status_code == 422
    res = await http.post(
        f"/api/admin/users/{uid}/extend", headers=auth, json={"until": "2100-01-01"}
    )
    assert res.status_code == 422  # after Remnawave's «forever»


async def test_limits_change_only_what_was_sent_and_respect_grace(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    import dataclasses

    http, container = client
    auth = await _login(http)
    uid, sid = await _subscribed(container, 901901)
    async with container.uow() as uow:
        sub = await uow.subscriptions.get(sid)
        assert sub is not None
        panel_uuid = sub.remnawave_uuid
    fake = container.remnawave_client
    # the panel's own expiry differs from the bot's (e.g. a grace window's short one)
    panel_expire = dt.datetime.now(dt.UTC) + dt.timedelta(days=2)
    fake.users[panel_uuid] = dataclasses.replace(fake.users[panel_uuid], expire_at=panel_expire)

    res = await http.post(f"/api/admin/users/{uid}/limits", headers=auth, json={"tag": "VIP"})
    assert res.status_code == 200, res.text
    panel = fake.users[panel_uuid]
    assert panel.tag == "VIP" and panel.expire_at == panel_expire  # expiry not sent

    async with container.uow() as uow:
        sub = await uow.subscriptions.get(sid)
        assert sub is not None
        sub.grace_until = dt.datetime.now(dt.UTC) + dt.timedelta(days=2)
        await uow.commit()
    res = await http.post(f"/api/admin/users/{uid}/limits", headers=auth, json={"traffic_gb": 500})
    assert res.status_code == 409 and "льготном" in res.json()["detail"]
    res = await http.post(f"/api/admin/users/{uid}/limits", headers=auth, json={"device_limit": 4})
    assert res.status_code == 200  # devices / tag are still fine in grace
    assert fake.users[panel_uuid].device_limit == 4
    assert fake.users[panel_uuid].expire_at == panel_expire


async def test_demo_session_sees_masked_clients_and_cannot_probe(
    client: tuple[httpx.AsyncClient, ApiTestContainer], monkeypatch: pytest.MonkeyPatch
) -> None:
    http, container = client
    uid, _ = await _subscribed(container, 902902, email="secret.client@example.com")
    monkeypatch.setattr(container.settings.admin, "demo_enabled", True)
    res = await http.post("/api/admin/auth/demo")
    demo = {"Authorization": f"Bearer {res.json()['token']}"}

    body = (await http.get("/api/admin/users/clients?refresh=true", headers=demo)).json()
    row = next(r for r in body["items"] if r["id"] == uid)
    assert row["email"] != "secret.client@example.com" and "***" in row["email"]
    assert row["short_id"] == "***"
    assert body["can_export"] is False
    # no search oracle by e-mail
    found = (await http.get("/api/admin/users/clients?q=secret.client", headers=demo)).json()
    assert found["total"] == 0
    detail = (await http.get(f"/api/admin/users/{uid}", headers=demo)).json()
    assert "***" in detail["email"]
    assert detail["subscription"]["subscription_url"] == "***"
    # the owner still finds them
    owner = await _login(http)
    found = (await http.get("/api/admin/users/clients?q=secret.client", headers=owner)).json()
    assert [r["id"] for r in found["items"]] == [uid]


async def test_service_account_setting_is_owner_only_and_safe(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    from src.application.services.ids import generate_referral_code
    from src.core.enums import AuthType, Role

    http, container = client
    owner = await _login(http)
    for bad in ("*", "s*", "sub_*", "user_*"):
        res = await http.patch(
            "/api/admin/settings",
            headers=owner,
            json={"changes": {"PANEL_SERVICE_USERNAMES": f"cascade_relay_*, {bad}"}},
        )
        assert res.status_code == 400, bad
    res = await http.patch(
        "/api/admin/settings",
        headers=owner,
        json={"changes": {"PANEL_SERVICE_USERNAMES": "ms-status-monitor, relay_backup_*"}},
    )
    assert res.status_code == 200, res.text

    async with container.uow() as uow:
        await uow.users.add(
            User(
                username="dev_admin",
                auth_type=AuthType.EMAIL,
                role=Role.DEV,
                referral_code=generate_referral_code(),
                password_hash=hash_password("DevAdmin123!"),
            )
        )
        await uow.commit()
    res = await http.post(
        "/api/admin/auth/login", json={"username": "dev_admin", "password": "DevAdmin123!"}
    )
    dev = {"Authorization": f"Bearer {res.json()['token']}"}
    res = await http.patch(
        "/api/admin/settings", headers=dev, json={"changes": {"PANEL_SERVICE_USERNAMES": ""}}
    )
    assert res.status_code == 403


async def test_service_accounts_are_hidden_and_never_written(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    """MultiScript's cascade relay adopted by the import: only under «Служебные», and every
    action that would write to the panel is refused before reaching it."""
    import dataclasses

    from src.core.enums import SubscriptionStatus
    from src.infrastructure.database.models.subscription import Subscription

    http, container = client
    auth = await _login(http)
    uid, sid = await _subscribed(container, 919191)
    async with container.uow() as uow:
        sub = await uow.subscriptions.get(sid)
        assert sub is not None
        sub.panel_username = "cascade_relay_b74178"
        panel_uuid = sub.remnawave_uuid
        monitor = User(first_name="ms-status-monitor", referral_code="MSMON1")
        await uow.users.add(monitor)
        msub = Subscription(
            user_id=monitor.id,
            short_id="msmon0001",
            status=SubscriptionStatus.ACTIVE,
            panel_username="ms-status-monitor",
            expire_at=dt.datetime.now(dt.UTC) + dt.timedelta(days=3650),
        )
        await uow.subscriptions.add(msub)
        monitor.current_subscription_id = msub.id
        await uow.commit()
    fake = container.remnawave_client
    fake.users[panel_uuid] = dataclasses.replace(
        fake.users[panel_uuid], username="cascade_relay_b74178"
    )
    panel_before = fake.users[panel_uuid]

    body = (await http.get("/api/admin/users/clients", headers=auth)).json()
    assert uid not in [r["id"] for r in body["items"]]
    assert body["counters"]["service"] == 2
    service = (await http.get("/api/admin/users/clients?chip=service", headers=auth)).json()
    assert {r["id"] for r in service["items"]} == {uid, monitor.id}
    detail = (await http.get(f"/api/admin/users/{uid}", headers=auth)).json()
    assert detail["is_service"] is True

    for path, payload in (
        ("/extend", {"days": 30}),
        ("/extend", {"forever": True}),
        ("/sync", None),
        ("/hwid", {"value": 5}),
        ("/limits", {"traffic_gb": 1}),
        ("/reset-traffic", None),
        ("/reset-devices", None),
    ):
        res = await http.post(f"/api/admin/users/{uid}{path}", headers=auth, json=payload)
        assert res.status_code == 403, (path, res.text)
        assert "служебная" in res.json()["detail"]
    res = await http.delete(f"/api/admin/users/{uid}", headers=auth)
    assert res.status_code == 403
    assert container.remnawave_client.users[panel_uuid] == panel_before
    async with container.uow() as uow:
        assert await uow.users.get(uid) is not None  # never deleted from the bot either


# --- scoped admin accounts (staff.py) ------------------------------------------------------


async def test_non_owner_cannot_manage_admins(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    from src.application.services.ids import generate_referral_code
    from src.core.enums import AuthType, Role

    http, container = client
    async with container.uow() as uow:
        plain_admin = User(
            username="plain_admin",
            auth_type=AuthType.EMAIL,
            role=Role.ADMIN,
            referral_code=generate_referral_code(),
            password_hash=hash_password("PlainAdmin123!"),
        )
        await uow.users.add(plain_admin)
        await uow.commit()

    res = await http.post(
        "/api/admin/auth/login",
        json={"username": "plain_admin", "password": "PlainAdmin123!"},
    )
    auth = {"Authorization": f"Bearer {res.json()['token']}"}
    res = await http.post(
        "/api/admin/admins", headers=auth, json={"username": "xx", "password": "xxxxxxxx"}
    )
    assert res.status_code == 403


async def test_owner_creates_scoped_admin_confined_to_its_screens(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, _ = client
    owner_auth = await _login(http)

    res = await http.post(
        "/api/admin/admins",
        headers=owner_auth,
        json={
            "username": "router_tech",
            "password": "RouterTech123!",
            "allowed_screens": ["routers"],
        },
    )
    assert res.status_code == 200, res.text
    assert res.json()["allowed_screens"] == ["routers"]

    login = await http.post(
        "/api/admin/auth/login",
        json={"username": "router_tech", "password": "RouterTech123!"},
    )
    assert login.status_code == 200
    tech_auth = {"Authorization": f"Bearer {login.json()['token']}"}

    # allowed screen: works
    assert (await http.get("/api/admin/routers", headers=tech_auth)).status_code == 200
    # always allowed regardless of scope
    assert (await http.get("/api/admin/auth/me", headers=tech_auth)).status_code == 200
    me = (await http.get("/api/admin/auth/me", headers=tech_auth)).json()
    assert me["allowed_screens"] == ["routers"]
    # not in the allowlist: blocked
    assert (await http.get("/api/admin/users", headers=tech_auth)).status_code == 403
    assert (await http.get("/api/admin/dashboard", headers=tech_auth)).status_code == 403


async def test_unscopable_screen_names_are_dropped_silently(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    """A frontend screen with no verified backend-prefix match (e.g. "tariffs") must never be
    grantable — it would look like access was given while the request 403s anyway."""
    http, _ = client
    auth = await _login(http)
    res = await http.post(
        "/api/admin/admins",
        headers=auth,
        json={
            "username": "half_bogus",
            "password": "HalfBogus123!",
            "allowed_screens": ["routers", "tariffs", "not-a-real-screen"],
        },
    )
    assert res.status_code == 200
    assert res.json()["allowed_screens"] == ["routers"]


async def test_patch_and_revoke_admin(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, _ = client
    auth = await _login(http)
    created = await http.post(
        "/api/admin/admins",
        headers=auth,
        json={
            "username": "temp_admin",
            "password": "TempAdmin123!",
            "allowed_screens": ["routers"],
        },
    )
    admin_id = created.json()["id"]

    res = await http.patch(
        f"/api/admin/admins/{admin_id}",
        headers=auth,
        json={"allowed_screens": ["routers", "servers"]},
    )
    assert res.status_code == 200
    listing = (await http.get("/api/admin/admins", headers=auth)).json()
    row = next(i for i in listing["items"] if i["id"] == admin_id)
    assert set(row["allowed_screens"]) == {"routers", "servers"}

    res = await http.post(f"/api/admin/admins/{admin_id}/revoke", headers=auth)
    assert res.status_code == 200

    login = await http.post(
        "/api/admin/auth/login",
        json={"username": "temp_admin", "password": "TempAdmin123!"},
    )
    assert login.status_code == 401  # password cleared, role demoted


async def test_patch_admin_can_change_password(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    """The Admins screen's edit modal changes a scoped admin's password via this same PATCH —
    regression for the case where an admin got locked out with no in-panel way to fix it."""
    http, _ = client
    auth = await _login(http)
    created = await http.post(
        "/api/admin/admins",
        headers=auth,
        json={
            "username": "pw_admin",
            "password": "OldPassword123!",
            "allowed_screens": ["routers"],
        },
    )
    admin_id = created.json()["id"]

    res = await http.patch(
        f"/api/admin/admins/{admin_id}",
        headers=auth,
        json={"password": "NewPassword456!"},
    )
    assert res.status_code == 200

    old_login = await http.post(
        "/api/admin/auth/login",
        json={"username": "pw_admin", "password": "OldPassword123!"},
    )
    assert old_login.status_code == 401

    new_login = await http.post(
        "/api/admin/auth/login",
        json={"username": "pw_admin", "password": "NewPassword456!"},
    )
    assert new_login.status_code == 200

    # allowed_screens must survive a password-only PATCH (field simply omitted, not cleared)
    listing = (await http.get("/api/admin/admins", headers=auth)).json()
    row = next(i for i in listing["items"] if i["id"] == admin_id)
    assert row["allowed_screens"] == ["routers"]


async def test_owner_account_cannot_be_edited_via_admins_endpoints(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
) -> None:
    http, container = client
    auth = await _login(http)
    async with container.uow() as uow:
        owner = await uow.users.find_one(username="root_admin")
        owner_id = owner.id

    res = await http.patch(
        f"/api/admin/admins/{owner_id}", headers=auth, json={"allowed_screens": ["routers"]}
    )
    assert res.status_code == 400
    res = await http.post(f"/api/admin/admins/{owner_id}/revoke", headers=auth)
    assert res.status_code == 400


async def test_version_tells_when_the_image_was_built(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from src.web import app as web_app

    http, _ = client
    monkeypatch.setattr(web_app, "_BUILD_DATE", tmp_path / "BUILD_DATE")
    assert (await http.get("/api/version")).json()["built_at"] is None
    (tmp_path / "BUILD_DATE").write_text("2026-12-23T07:05:00Z\n")
    assert (await http.get("/api/version")).json()["built_at"] == "2026-12-23T07:05:00Z"
