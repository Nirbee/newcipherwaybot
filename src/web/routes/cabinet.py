"""Mini-app cabinet API: Telegram initData auth + subscriber self-service.

Auth: every request carries ``Authorization: tma <initData>`` (Telegram Mini Apps).
The user is resolved (or created) by the verified telegram id — the same row the bot
maintains. Endpoints mirror miniapp/CONTRACT.md and power all 8 visual themes.
"""

from __future__ import annotations

import contextlib
import math
from collections.abc import Iterable
from dataclasses import replace
from typing import Any
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from src.application.common.payments import PaymentContext, PaymentResultKind
from src.application.dto.pricing import PurchaseRequest
from src.application.events import UserRegistered
from src.application.services.connection import (
    build_deep_links,
    connection_apps,
    dl_url,
    parse_enabled_apps,
)
from src.application.services.ids import generate_referral_code
from src.application.services.promo import PromoError
from src.application.services.remnawave import RemnawaveService
from src.application.services.subpage_apps import platform_apps, sign_import_links
from src.bot.handlers.purchase import fmt_money  # single source for money labels (#7)
from src.core.constants import MAX_DEPOSIT_AMOUNT_MINOR
from src.core.enums import (
    Currency,
    Locale,
    PlanCategory,
    PurchaseType,
    TicketSource,
    TransactionStatus,
    TransactionType,
    UserStatus,
)
from src.core.exceptions import (
    DomainError,
    InsufficientBalance,
    InvalidStateTransition,
    RemnawaveError,
)
from src.core.logging import get_logger
from src.core.money import Money
from src.core.security import validate_init_data
from src.infrastructure.database.models.plan import Plan
from src.infrastructure.database.models.transaction import Transaction
from src.infrastructure.database.models.user import User
from src.infrastructure.di import AppContainer
from src.infrastructure.payments.crypto import decrypt_gateway_settings
from src.web import support
from src.web.deps import dl_secret, get_container, public_base
from src.web.support import SupportIn

log = get_logger(__name__)

router = APIRouter(prefix="/api/cabinet", tags=["cabinet"])

GIB = 1024**3

# MAX_DEPOSIT_AMOUNT_MINOR (self-serve top-up ceiling) now lives in src/core/constants.py —
# shared with the bot's own topup flow (src/bot/handlers/purchase.py) so the two surfaces
# can never drift apart.


# Shown when the admin left a gateway's display name empty (not the bare id «yookassa»).
_GATEWAY_LABELS = {
    "yookassa": "Банковская карта (ЮKassa)",
    "yoomoney": "ЮMoney",
    "robokassa": "Robokassa",
    "platega": "Platega",
    "cryptobot": "CryptoBot",
    "cryptomus": "Cryptomus",
    "heleket": "Heleket",
    "freekassa": "FreeKassa",
    "cloudpayments": "Банковская карта (CloudPayments)",
}


def _gateway_methods(gateways: Iterable[Any], supported: Iterable[Any]) -> list[dict[str, str]]:
    """Online payment methods for the cabinet, expanding a form-routable gateway (Platega)
    into one entry per enabled method — id ``"platega@sbp"``, label ``"Platega · СБП"``."""
    from src.application.services.pay_forms import gateway_form_options

    out: list[dict[str, str]] = []
    for g in gateways:
        if not (
            g.is_active and g.type in supported and g.type.value not in ("manual", "telegram_stars")
        ):
            continue
        name = g.display_name or _GATEWAY_LABELS.get(g.type.value, g.type.value)
        options = gateway_form_options(g.type, (g.settings or {}).get("enabled_forms"))
        if options:
            out.extend(
                {"id": f"{g.type.value}@{form}", "label": f"{name} · {flabel}"}
                for form, flabel in options
            )
        else:
            out.append({"id": g.type.value, "label": name})
    return out


def _proxy_link(raw: str) -> str:
    """Normalize an MTProto proxy link to the https://t.me/proxy?... form."""
    raw = raw.strip()
    if raw.startswith("tg://proxy"):
        return "https://t.me/proxy" + raw.removeprefix("tg://proxy")
    if raw.startswith("t.me/"):
        return "https://" + raw
    return raw


async def cabinet_user(request: Request, container: AppContainer = Depends(get_container)) -> User:
    auth = request.headers.get("Authorization", "")
    # Web-cabinet users authenticate with a Bearer access JWT (email/OAuth login),
    # everyone else with Telegram Mini App initData. Same endpoints serve both.
    if auth.startswith("Bearer "):
        from src.web.routes.cabinet_auth import web_user_from_bearer

        web_user = await web_user_from_bearer(request, container)
        if web_user is None:
            raise HTTPException(401, "bad token")
        request.state.cabinet_source = TicketSource.WEB
        return web_user
    if not auth.startswith("tma "):
        raise HTTPException(401, "unauthorized")
    data = validate_init_data(auth.removeprefix("tma "), container.settings.bot.token)
    if data is None or "user_parsed" not in data:
        raise HTTPException(401, "bad initData")
    tg: dict[str, Any] = data["user_parsed"]
    tg_id = int(tg["id"])

    async with container.uow() as uow:
        # Race-safe: the mini-app can fire several /me calls for a brand-new user at once;
        # get_or_create makes the losers re-read instead of crashing on the duplicate
        # telegram_id (previously the #1 crash in telemetry — IntegrityError on /api/cabinet/me).
        user, created = await uow.users.get_or_create(
            User(
                telegram_id=tg_id,
                username=tg.get("username"),
                first_name=tg.get("first_name"),
                last_name=tg.get("last_name"),
                language=Locale.EN if (tg.get("language_code") or "ru")[:2] == "en" else Locale.RU,
                referral_code=generate_referral_code(),
            )
        )
        await uow.commit()
    if created:
        # First contact came through the mini-app — same event the bot middleware emits.
        await container.event_bus.publish(UserRegistered(user_id=user.id, telegram_id=tg_id))
    if user.status is UserStatus.BLOCKED:
        raise HTTPException(403, "blocked")
    request.state.cabinet_source = TicketSource.MINIAPP
    return user


def cabinet_source(request: Request) -> TicketSource:
    """Which surface the request came from, as PROVEN by the auth cabinet_user() accepted:
    a web-cabinet session (Bearer) is the site, Telegram initData is the mini-app. Set only
    after a successful auth — never derived from anything the client chose to send."""
    source = getattr(request.state, "cabinet_source", None)
    if not isinstance(source, TicketSource):
        raise RuntimeError("cabinet_source() before cabinet_user() authenticated the request")
    return source


def _sub_payload(sub: Any, *, hide_link: bool = False) -> dict[str, Any] | None:
    if sub is None:
        return None
    return {
        "status": sub.status.value,
        "is_trial": sub.is_trial,
        "plan_id": sub.plan_id,
        "plan_name": (sub.plan_snapshot or {}).get("name"),
        "start_at": sub.start_at.isoformat() if sub.start_at else None,
        "expire_at": sub.expire_at.isoformat() if sub.expire_at else None,
        "device_limit": sub.device_limit,
        "traffic": {
            "used_bytes": sub.traffic_used_bytes,
            "limit_bytes": sub.traffic_limit_bytes,
            "unlimited": not sub.traffic_limit_bytes,
        },
        # HIDE_SUBSCRIPTION_LINK hides the raw copyable URL on every surface (bot + all cabinets),
        # but keeps crypto_link so one-tap import still works (#5). Single-sourced here so /me and
        # /trial match /connection.
        "subscription_url": None if hide_link else sub.subscription_url,
        "crypto_link": sub.crypto_link,
        "autopay_enabled": sub.autopay_enabled,  # #10: contract field, was never returned
    }


@router.get("/me")
async def me(
    user: User = Depends(cabinet_user), container: AppContainer = Depends(get_container)
) -> dict[str, Any]:
    async with container.uow() as uow:
        sub = (
            await uow.subscriptions.get(user.current_subscription_id)
            if user.current_subscription_id
            else None
        )
        cfg = container.bot_config
        miniapp = await uow.miniapp.get_or_create()
        trial_enabled = bool(await cfg.value(uow, "TRIAL_ENABLED"))
        bot_username = str(await cfg.value(uow, "BOT_USERNAME") or "")
        proxy_enabled = bool(await cfg.value(uow, "MTPROTO_PROXY_ENABLED"))
        proxy_url = str(await cfg.value(uow, "MTPROTO_PROXY_URL") or "")
        sales_mode = str(await cfg.value(uow, "SALES_MODE"))
        hide_link = bool(await cfg.value(uow, "HIDE_SUBSCRIPTION_LINK"))
        show_traffic = bool(await cfg.value(uow, "SHOW_TRAFFIC_USAGE"))
        min_deposit_minor = int(await cfg.value(uow, "MIN_DEPOSIT_AMOUNT"))
        gateways = _gateway_methods(
            await uow.payment_gateways.list(), container.gateway_factory.supported()
        )
        # Operator-controlled payment-method order + Balance/Stars labels (shared with the bot).
        from src.core.payment_order import order_rank

        balance_on = bool(await cfg.value(uow, "BALANCE_ENABLED"))
        pay_balance_label = str(await cfg.value(uow, "PAYMENT_BALANCE_LABEL") or "").strip()
        pay_stars_label = str(await cfg.value(uow, "PAYMENT_STARS_LABEL") or "").strip()
        rank = order_rank(str(await cfg.value(uow, "PAYMENT_METHOD_ORDER") or ""))
        # Stars appear only while «Telegram Stars» is switched on in «Платежи» — the same
        # switch the bot obeys, so the two storefronts can't disagree.
        from src.bot.handlers.purchase import stars_enabled

        payment_order = ["balance"] if balance_on else []
        if await stars_enabled(uow):
            payment_order.append("stars")
        payment_order += [g["id"] for g in gateways]
        payment_order.sort(key=rank)  # stable — unlisted methods keep default order
        if sub is not None and sub.status.is_usable:
            await container.traffic.refresh_used_bytes(sub, telegram_id=user.telegram_id)
        await uow.commit()
    return {
        "user": {
            "id": user.id,
            "first_name": user.first_name,
            "username": user.username,
            "language": user.language.value,
            "currency": user.currency.value,
            "balance_minor": user.balance_minor,
            "referral_code": user.referral_code,
            "personal_discount_pct": user.personal_discount_pct,
            "is_trial_available": trial_enabled and user.is_trial_available,
        },
        "subscription": _sub_payload(sub, hide_link=hide_link),
        "app": {
            "template": miniapp.template,
            "title": miniapp.title,
            "greeting": miniapp.greeting,
            "accent_color": miniapp.accent_color,
            "bot_username": bot_username,
            "mtproto_proxy": _proxy_link(proxy_url) if proxy_enabled and proxy_url else None,
            "ui": miniapp.ui or {},
            "payment_methods": gateways,
            "payment_order": payment_order,
            "pay_balance_label": pay_balance_label,
            "pay_stars_label": pay_stars_label,
            "balance_enabled": balance_on,
            "hide_subscription_link": hide_link,
            "show_traffic_usage": show_traffic,  # #8: honored by bot; now exposed to cabinets too
            "sales_mode": sales_mode,
            # MIN_DEPOSIT_AMOUNT — floor the top-up UI must respect when building its amount
            # presets; the /topup endpoint re-validates it server-side regardless (#topup).
            "min_deposit_minor": max(1, min_deposit_minor),
            # Fixed ceiling (not admin-configurable, see src/core/constants.py) — lets the
            # top-up UI validate a free-typed custom amount client-side before it round-trips
            # to a 400 (#3/#4). /topup re-validates it server-side regardless.
            "max_deposit_minor": MAX_DEPOSIT_AMOUNT_MINOR,
        },
    }


def _storefront_plan(p: Plan) -> bool:
    """A plan a customer may pick in a storefront (cabinet, site, the Windows app)."""
    # Personal premium offers are paid via their own link, never shown in a storefront.
    return p.is_active and not p.is_trial and p.category is not PlanCategory.PREMIUM


async def _plan_items(
    container: AppContainer,
    user: User | None = None,
    *,
    subscription_id: int | None = None,
    category: PlanCategory | None = None,
) -> list[dict[str, Any]]:
    """Catalogue. With a ``user`` the per-duration price is the QUOTED final (personal + promo +
    sale, cap 100%) so the browse price equals the charge (#4); ``base_price_minor`` keeps the
    list price for a strikethrough. Without a user (public/guest) only the storewide discount
    (sale / promo calendar) is applied — what a guest checkout charges.
    ``subscription_id`` prices (and marks ``is_current``) against that subscription of the
    user instead of the current one — see ``resolve_purchase_type``. ``category`` keeps only
    the plans of that storefront bucket (the Windows app: a router sub sees router plans only).
    """
    from src.application.dto.pricing import PurchaseRequest

    async with container.uow() as uow:
        rows = [
            p
            for p in await uow.plans.list_with_durations()
            if _storefront_plan(p) and (category is None or p.category is category)
        ]
        stars_rate = int(await container.bot_config.value(uow, "STARS_RATE_RUB"))
        public_pct = await container.pricing.storewide_discount(uow) if user is None else 0
        current_plan_id: int | None = None
        cur_id = subscription_id or (user.current_subscription_id if user is not None else None)
        if user is not None and cur_id:
            cur = await uow.subscriptions.get(cur_id)
            current_plan_id = cur.plan_id if cur else None
        items = []
        for p in sorted(rows, key=lambda p: p.order_index):
            ptype = sub_id = None
            if user is not None:
                ptype, sub_id = await container.purchase.resolve_purchase_type(
                    uow, user.id, p.id, subscription_id=subscription_id
                )
            durations = []
            for d in p.durations:
                rub = next((pr.price_minor for pr in d.prices if pr.currency is Currency.RUB), None)
                if rub is None:
                    continue
                final = Money(rub, Currency.RUB).apply_discount(public_pct).amount_minor
                if user is not None:
                    req = PurchaseRequest(
                        user_id=user.id,
                        plan_id=p.id,
                        duration_days=d.days,
                        currency=Currency.RUB,
                        purchase_type=ptype,  # type: ignore[arg-type]
                        subscription_id=sub_id,
                    )
                    with contextlib.suppress(Exception):
                        final = (await container.pricing.quote(uow, req)).final.amount_minor
                durations.append(
                    {
                        "days": d.days,
                        "months": round(d.days / 30) or 1,
                        "price_minor": final,
                        "base_price_minor": rub,
                        "price_stars": max(1, math.ceil(final / max(1, stars_rate))),
                    }
                )
            items.append(
                {
                    "id": p.id,
                    "public_code": p.public_code,
                    "name": p.name,
                    "description": p.description,
                    "traffic_limit_bytes": p.traffic_limit_bytes,
                    "device_limit": p.device_limit,
                    "category": p.category.value,
                    "is_current": user is not None and p.id == current_plan_id,
                    "durations": durations,
                }
            )
    return items


@router.get("/plans")
async def plans(
    user: User = Depends(cabinet_user), container: AppContainer = Depends(get_container)
) -> dict[str, Any]:
    return {"currency": "RUB", "items": await _plan_items(container, user)}


@router.get("/public/plans")
async def public_plans(container: AppContainer = Depends(get_container)) -> dict[str, Any]:
    """Unauthenticated tariff + online-method list — the web/guest checkout needs it
    before login. Gated by WEB_CABINET_ENABLED so it isn't exposed unless the web
    storefront is on."""
    async with container.uow() as uow:
        if not bool(await container.bot_config.value(uow, "WEB_CABINET_ENABLED")):
            raise HTTPException(403, "web cabinet is disabled")
        methods = _gateway_methods(
            await uow.payment_gateways.list(), container.gateway_factory.supported()
        )
    return {"currency": "RUB", "items": await _plan_items(container), "payment_methods": methods}


# --- renew someone's subscription by Telegram @username (no login) -----------------------
# For a customer whose VPN ran out and who therefore can't open Telegram/the bot: on the site
# they (or anyone paying for them) type the @username, pay, and the SAME subscription is
# extended — the app they already have starts working again, nothing to re-import. Paying for
# someone grants nothing over their account, so no login is needed; the lookup reveals only a
# masked handle, the plan name and active/expired.

_RENEW_TTL = 30 * 60


def _mask_handle(user: User) -> str:
    name = user.username or ""
    if name:
        shown = (
            name[:2] + "•" * max(1, len(name) - 4) + name[-2:] if len(name) > 4 else name[0] + "•••"
        )
        return "@" + shown
    tid = str(user.telegram_id or "")
    return f"ID •••{tid[-3:]}" if tid else "аккаунт"


def _parse_who(raw: str) -> tuple[str | None, int | None]:
    who = raw.strip()
    for prefix in ("https://t.me/", "http://t.me/", "t.me/", "tg://resolve?domain="):
        if who.lower().startswith(prefix):
            who = who[len(prefix) :]
    who = who.lstrip("@").strip()
    if who.isascii() and who.isdigit() and 4 <= len(who) <= 15:
        return None, int(who)
    if 3 <= len(who) <= 64 and all(c.isalnum() or c == "_" for c in who) and who.isascii():
        return who.lower(), None
    return None, None


class RenewLookupIn(BaseModel):
    who: str = Field(..., min_length=2, max_length=80)


async def _renew_gate(container: AppContainer, request: Request, bucket: str) -> None:
    from src.web.routes.cabinet_auth import _client_ip, _rate_limit

    async with container.uow() as uow:
        if not bool(await container.bot_config.value(uow, "WEB_CABINET_ENABLED")):
            raise HTTPException(403, "web cabinet is disabled")
    await _rate_limit(container, bucket, _client_ip(request), limit=20, window=600)


@router.post("/public/renew/lookup")
async def renew_lookup(
    body: RenewLookupIn, request: Request, container: AppContainer = Depends(get_container)
) -> dict[str, Any]:
    from sqlalchemy import func, select

    from src.core.security import jwt_encode

    await _renew_gate(container, request, "renew_lookup")
    username, telegram_id = _parse_who(body.who)
    if username is None and telegram_id is None:
        raise HTTPException(400, "Укажите @username в Telegram или Telegram ID")
    async with container.uow() as uow:
        if telegram_id is not None:
            user = await uow.users.find_one(telegram_id=telegram_id)
        else:
            user = await uow.session.scalar(
                select(User).where(func.lower(User.username) == username).limit(1)
            )
        sub = (
            await uow.subscriptions.get(user.current_subscription_id)
            if user is not None and user.current_subscription_id
            else None
        )
    if user is None or user.telegram_id is None or sub is None:
        raise HTTPException(
            404,
            "Не нашли подписку у этого пользователя. Проверьте @username — если его меняли, "
            "введите Telegram ID (его показывает бот @userinfobot).",
        )
    token = jwt_encode(
        {"sub": user.id, "type": "renew"}, container.settings.app.jwt_secret, _RENEW_TTL
    )
    return {"token": token, "who": _mask_handle(user), **await _renew_offer(container, user, sub)}


async def _renew_offer(
    container: AppContainer, user: User, sub: Any, *, category: PlanCategory | None = None
) -> dict[str, Any]:
    """What a renewal screen shows for ``sub`` (the site's renew-by-@username, the Windows
    app): its plan, the catalogue priced for THIS subscription with its plan first, and the
    online methods only. Nothing about the account — no contacts, no balance. ``category``
    narrows the catalogue to one storefront bucket (see ``_plan_items``)."""
    async with container.uow() as uow:
        methods = _gateway_methods(
            await uow.payment_gateways.list(), container.gateway_factory.supported()
        )
    plans = await _plan_items(container, user, subscription_id=sub.id, category=category)
    # the plan they are on first — renewing it is the usual case
    plans.sort(key=lambda p: 0 if p.get("id") == sub.plan_id else 1)
    return {
        "plan_name": (sub.plan_snapshot or {}).get("name"),
        "current_plan_id": sub.plan_id,
        "active": sub.status.is_usable,
        "items": plans,
        "payment_methods": methods,
    }


def _renew_return_url(container: AppContainer) -> str | None:
    """Where the provider sends the payer back after a renewal: the web cabinet."""
    base = (container.settings.web.public_url or "").strip().rstrip("/")
    return f"{base}/web/?renewed=1" if base else None


class RenewPayIn(BaseModel):
    token: str = Field(..., min_length=10, max_length=2048)
    plan_id: int = Field(..., ge=1, le=2**31 - 1)
    days: int = Field(..., ge=1, le=3650)
    method: str = Field(..., min_length=2, max_length=32)


@router.post("/public/renew/pay")
async def renew_pay(
    body: RenewPayIn, request: Request, container: AppContainer = Depends(get_container)
) -> dict[str, Any]:
    from src.core.security import jwt_decode

    await _renew_gate(container, request, "renew_pay")
    if body.method in ("balance", "stars"):
        raise HTTPException(400, "оплата на сайте — только онлайн-способами")
    payload = jwt_decode(body.token, container.settings.app.jwt_secret)
    if not payload or payload.get("type") != "renew":
        raise HTTPException(401, "Поиск устарел — найдите пользователя ещё раз")
    async with container.uow() as uow:
        user = await uow.users.get(int(payload["sub"]))
        if user is None:
            raise HTTPException(404, "пользователь не найден")
        ptype, sub_id = await container.purchase.resolve_purchase_type(uow, user.id, body.plan_id)
    req = PurchaseRequest(
        user_id=user.id,
        plan_id=body.plan_id,
        duration_days=body.days,
        currency=Currency.RUB,
        purchase_type=ptype,
        subscription_id=sub_id,
    )
    return await _pay_with_gateway(
        container, user, req, body.method, return_url=_renew_return_url(container)
    )


@router.get("/public/landing")
async def public_landing(container: AppContainer = Depends(get_container)) -> dict[str, Any]:
    """Everything the public marketing site (served at ``/``) needs, unauthenticated:
    the chosen theme + branding, hero/features/FAQ copy, the tariff list, and where the
    «Личный кабинет» button points (the web auth window or the Telegram bot). «Поддержка»
    leads to the web cabinet's chat (login first) and, when support has a Telegram account,
    also to «Написать в Telegram» — there is no anonymous ticket form (spam)."""
    from src.infrastructure.services.user_mail import support_username, windows_app_url

    async with container.uow() as uow:
        cfg = container.bot_config
        miniapp = await uow.miniapp.get_or_create()
        landing = dict((miniapp.ui or {}).get("landing") or {})
        windows_app = await windows_app_url(container, uow, relative=True)
        web_enabled = bool(await cfg.value(uow, "WEB_CABINET_ENABLED"))
        bot_username = str(await cfg.value(uow, "BOT_USERNAME") or "")
        support_telegram = await support_username(container, uow)
        # The web cabinet is always mounted at /web on this same origin. Use the relative
        # path (not CABINET_URL, which may be a bare domain now fronted by this landing —
        # that would loop the «Личный кабинет» button back here).
        cabinet_url = "/web/"
        await uow.commit()
    # No web cabinet → the CTA can only go to the bot, whatever the admin picked.
    target = landing.get("cta_target") or "web"
    if target == "web" and not web_enabled:
        target = "bot"
    return {
        "enabled": landing.get("enabled", True),
        "template": miniapp.template,
        "title": miniapp.title,
        "greeting": miniapp.greeting,
        "accent_color": miniapp.accent_color,
        "headline": landing.get("headline") or "",
        "subheadline": landing.get("subheadline") or "",
        "features": landing.get("features") or [],
        "faq": landing.get("faq") or [],
        "cta_target": target,
        "renew_enabled": web_enabled,  # «Продлить по @username» lives in the web cabinet
        "bot_username": bot_username,
        "cabinet_url": cabinet_url,
        # The cabinet's support chat (/web/#support) exists only with the web cabinet on.
        "support_web": web_enabled,
        "support_telegram": support_telegram,
        # «Скачать для Windows» in the footer; "" — no button.
        "windows_app_url": windows_app,
        "currency": "RUB",
        "plans": await _plan_items(container),
    }


@router.get("/constructor")
async def constructor(
    user: User = Depends(cabinet_user), container: AppContainer = Depends(get_container)
) -> dict[str, Any]:
    """Constructor-mode price list: active periods + traffic packs (SALES_MODE=constructor)."""
    async with container.uow() as uow:
        periods = [p for p in await uow.constructor_periods.list() if p.is_active]
        packs = [t for t in await uow.traffic_packs.list() if t.is_active]
        stars_rate = int(await container.bot_config.value(uow, "STARS_RATE_RUB"))
    return {
        "currency": "RUB",
        "stars_rate": max(1, stars_rate),
        "periods": [
            {
                "id": p.id,
                "days": p.days,
                "months": round(p.days / 30) or 1,
                "price_minor": p.price_minor,
            }
            for p in sorted(periods, key=lambda p: p.days)
        ],
        "traffic_packs": [
            {"id": t.id, "gb": t.gb, "price_minor": t.price_minor}
            for t in sorted(packs, key=lambda t: (t.gb == 0, t.gb))
        ],
    }


@router.get("/referral")
async def referral(
    user: User = Depends(cabinet_user), container: AppContainer = Depends(get_container)
) -> dict[str, Any]:
    async with container.uow() as uow:
        cfg = container.bot_config
        bot_username = str(await cfg.value(uow, "BOT_USERNAME") or "")
        bonus_days = int(await cfg.value(uow, "REFERRAL_BONUS_DAYS"))
        percent = int(await cfg.value(uow, "REFERRAL_PERCENT"))
        invited = await uow.users.count(referred_by_id=user.id)
        earnings_minor = await uow.referral_earnings.total_minor(user.id)
    return {
        "code": user.referral_code,
        "link": f"https://t.me/{bot_username}?start=ref_{user.referral_code}",
        "bonus_days": bonus_days,
        "commission_percent": percent,
        "invited_count": invited,
        "earnings_minor": earnings_minor,
    }


@router.get("/payments")
async def payments_history(
    user: User = Depends(cabinet_user), container: AppContainer = Depends(get_container)
) -> dict[str, Any]:
    async with container.uow() as uow:
        txs = await uow.transactions.list_recent(user.id, limit=20)
    return {
        "items": [
            {
                "id": t.id,
                "type": t.type.value,
                "status": t.status.value,
                "amount_minor": t.amount_minor,
                "currency": t.currency.value,
                "method": t.payment_method or (t.gateway_type.value if t.gateway_type else None),
                "created_at": t.created_at.isoformat() if t.created_at else None,
            }
            for t in sorted(txs, key=lambda t: t.id, reverse=True)
        ]
    }


class PurchaseIn(BaseModel):
    # Plans mode: plan_id (or public_code) + days. Constructor mode: period_id + pack_id instead.
    plan_id: int | None = None
    public_code: str | None = Field(None, max_length=64)  # #6: template clients send this
    days: int | None = Field(None, ge=1, le=3650)
    period_id: int | None = None
    pack_id: int | None = None
    method: str = Field("balance", max_length=32)  # balance | stars | <gateway type>


@router.post("/purchase")
async def purchase(
    body: PurchaseIn,
    user: User = Depends(cabinet_user),
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    # Accept public_code as an alias for plan_id so the documented template contract works (#6).
    plan_id = body.plan_id
    if plan_id is None and body.public_code:
        async with container.uow() as uow:
            plan = await uow.plans.find_one(public_code=body.public_code)
        plan_id = plan.id if plan is not None else None

    if body.period_id is not None and body.pack_id is not None:
        async with container.uow() as uow:
            device_limit = int(await container.bot_config.value(uow, "DEFAULT_DEVICE_LIMIT"))
            try:
                req = await container.purchase.build_constructor_request(
                    uow,
                    user_id=user.id,
                    period_id=body.period_id,
                    pack_id=body.pack_id,
                    device_limit=device_limit,
                )
            except DomainError as exc:
                raise HTTPException(400, str(exc)) from exc
            await uow.commit()  # the hidden constructor plan may have just been created
    elif plan_id is not None and body.days is not None:
        async with container.uow() as uow:
            ptype, sub_id = await container.purchase.resolve_purchase_type(uow, user.id, plan_id)
        req = PurchaseRequest(
            user_id=user.id,
            plan_id=plan_id,
            duration_days=body.days,
            currency=Currency.RUB,
            purchase_type=ptype,
            subscription_id=sub_id,
        )
    else:
        raise HTTPException(400, "plan_id/public_code + days or period_id + pack_id required")

    if body.method == "balance":
        async with container.uow() as uow:
            if not bool(await container.bot_config.value(uow, "BALANCE_ENABLED")):
                raise HTTPException(400, "balance payments are disabled")
            try:
                # Shared checkout path — identical to the bot's balance purchase.
                await container.purchase.checkout_from_balance(uow, req)
            except InsufficientBalance as exc:
                raise HTTPException(402, "insufficient balance") from exc
            except InvalidStateTransition as exc:
                raise HTTPException(409, "already processed") from exc
            except RemnawaveError as exc:
                log.error("cabinet provision failed", error=str(exc))
                raise HTTPException(502, "provisioning temporarily unavailable") from exc
            except DomainError as exc:
                raise HTTPException(400, str(exc)) from exc
            await uow.commit()
        return {"ok": True, "paid_with": "balance"}

    if body.method not in ("balance", "stars"):
        return await _pay_with_gateway(container, user, req, body.method)

    # Stars: pending tx + invoice link opened via Telegram.WebApp.openInvoice.
    async with container.uow() as uow:
        from src.bot.handlers.purchase import stars_enabled

        if not await stars_enabled(uow):
            raise HTTPException(400, "оплата звёздами отключена")
        try:
            txn, quote = await container.purchase.start(uow, req)
        except RemnawaveError as exc:
            # A 100%-discount purchase fulfils inline and hits the panel; a panel blip must map
            # to 502 (retryable), never a 400 that leaks the raw panel response body to the user.
            log.error("cabinet free provision failed", error=str(exc))
            raise HTTPException(502, "provisioning temporarily unavailable") from exc
        except DomainError as exc:
            raise HTTPException(400, str(exc)) from exc
        if quote.is_free:
            await uow.commit()  # start() already fulfilled the 100%-discount purchase
            return {"ok": True, "paid_with": "free"}
        stars_rate = int(await container.bot_config.value(uow, "STARS_RATE_RUB"))
        title = str((txn.plan_snapshot or {}).get("name") or "VPN")
        await uow.commit()
        payment_id = str(txn.payment_id)
        stars = max(1, math.ceil(quote.final.amount_minor / max(1, stars_rate)))

    from aiogram import Bot
    from aiogram.exceptions import TelegramAPIError
    from aiogram.types import LabeledPrice

    bot = Bot(token=container.settings.bot.token)
    try:
        try:
            link = await bot.create_invoice_link(
                title=f"{title} · {req.duration_days} дн.",
                description="Оплата VPN-подписки",
                payload=payment_id,
                currency="XTR",
                prices=[LabeledPrice(label="VPN", amount=stars)],
            )
        except TelegramAPIError as exc:
            # Same orphan-PENDING-transaction hazard as /topup below — the txn was already
            # committed above (start() needs it to exist before quoting), so a refused invoice
            # must cancel it rather than leave a permanent «⏳» in the user's history (#1).
            # TelegramAPIError (not just TelegramBadRequest) — create_invoice_link can just as
            # well fail on a network blip, a flood-control retry-after, or the bot token being
            # revoked; aiogram wraps all three (plus a plain bad-request) under this one base,
            # so a narrower catch left the transaction stranded PENDING forever on any of them.
            log.warning(
                "cabinet purchase invoice failed",
                amount_minor=quote.final.amount_minor,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            async with container.uow() as uow:
                await uow.transactions.transition_status(
                    UUID(payment_id), TransactionStatus.CANCELED, (TransactionStatus.PENDING,)
                )
                await uow.commit()
            raise HTTPException(
                502, "failed to create the Stars invoice — try again or another payment method"
            ) from exc
    finally:
        await bot.session.close()
    return {"ok": True, "invoice_link": link}


async def _pay_with_gateway(
    container: AppContainer,
    user: User,
    req: PurchaseRequest,
    method: str,
    *,
    return_url: str | None = None,
) -> dict[str, Any]:
    """Hosted payment: pending tx -> provider invoice -> redirect URL.

    The provider webhook completes the transaction through the standard idempotent
    pipeline; nothing is fulfilled here.
    """
    from src.application.services.pay_forms import split_method
    from src.core.enums import PaymentGatewayType

    gateway_value, form = split_method(method)  # "platega@sbp" -> ("platega", "sbp")
    try:
        gtype = PaymentGatewayType(gateway_value)
    except ValueError as exc:
        raise HTTPException(400, "unknown payment method") from exc

    async with container.uow() as uow:
        gateways = await uow.payment_gateways.list()
        offered = {
            m["id"] for m in _gateway_methods(gateways, container.gateway_factory.supported())
        }
        if method not in offered:
            # Cross-check against exactly what /me's payment_methods (built by this same
            # _gateway_methods()) advertise — "manual"/"telegram_stars" pass the type+is_active
            # checks below but are deliberately excluded from the offered list (#5); previously
            # only "the gateway never returns REDIRECT" happened to save us here.
            raise HTTPException(400, "payment method is not enabled")
        row = await uow.payment_gateways.get_active(gtype)
        if row is None or gtype not in container.gateway_factory.supported():
            raise HTTPException(400, "payment method is not enabled")
        settings = decrypt_gateway_settings(container.secret_box, dict(row.settings))
        try:
            txn, quote = await container.purchase.start(uow, req)
        except RemnawaveError as exc:
            log.error("cabinet free provision failed", error=str(exc))
            raise HTTPException(502, "provisioning temporarily unavailable") from exc
        except DomainError as exc:
            raise HTTPException(400, str(exc)) from exc
        if quote.is_free:
            await uow.commit()
            return {"ok": True, "paid_with": "free"}
        miniapp_url = str(await container.bot_config.value(uow, "SUBSCRIPTION_MINI_APP_URL") or "")
        title = str((txn.plan_snapshot or {}).get("name") or "VPN")
        gateway = container.gateway_factory.create(gtype, settings)
        try:
            result = await gateway.create_payment(
                PaymentContext(
                    payment_id=txn.payment_id,
                    amount=Money(quote.final.amount_minor, txn.currency),
                    description=f"{title} · {req.duration_days} дн.",
                    user_id=user.id,
                    telegram_id=user.telegram_id,
                    return_url=return_url or miniapp_url or None,
                    metadata={"form": form} if form else {},
                )
            )
        except Exception as exc:
            log.error("gateway create_payment failed", gateway=method, error=str(exc))
            raise HTTPException(502, f"panel error: provider {method} failed") from exc
        if result.kind is not PaymentResultKind.REDIRECT or not result.redirect_url:
            raise HTTPException(502, f"provider {method} returned no payment url")
        txn.gateway_type = gtype
        txn.external_id = result.external_id
        txn.gateway_display_name = row.display_name or gtype.value
        await uow.commit()
        return {"ok": True, "redirect_url": result.redirect_url}


class TopupIn(BaseModel):
    # Upper bound checked in the handler (not here) so it shares the 400 code path with the
    # rest of this endpoint's errors instead of a bare pydantic 422 (#topup-max-code).
    amount_minor: int = Field(..., gt=0)
    method: str = Field(..., max_length=32)  # stars | <gateway type>[@form] — never "balance"


@router.post("/topup")
async def topup(
    body: TopupIn,
    user: User = Depends(cabinet_user),
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    """Wallet top-up: pending DEPOSIT tx -> Stars invoice or gateway redirect.

    Unlike /purchase this never touches ``PurchaseService.start()`` (always
    SUBSCRIPTION_PAYMENT) — the transaction is built here as a plain DEPOSIT, exactly like the
    bot's ``topup_amount`` handler. Fulfilment (crediting the balance) is generic: any COMPLETED
    DEPOSIT transaction is credited by ``PaymentService._fulfill`` regardless of its source.
    """
    if body.method == "balance":
        raise HTTPException(400, "cannot top up the balance from the balance")

    async with container.uow() as uow:
        if not bool(await container.bot_config.value(uow, "BALANCE_ENABLED")):
            # Old UI / cached responses could still show a top-up button after the owner turns
            # the wallet off — refuse here, or the money lands in a wallet nothing credits.
            raise HTTPException(400, "balance top-ups are disabled")
        min_dep = int(await container.bot_config.value(uow, "MIN_DEPOSIT_AMOUNT"))
        stars_rate = int(await container.bot_config.value(uow, "STARS_RATE_RUB"))
        if body.method == "stars":
            from src.bot.handlers.purchase import stars_enabled

            if not await stars_enabled(uow):
                raise HTTPException(400, "оплата звёздами отключена")

    # amount_minor is client-supplied and forgeable — re-validate the floor AND ceiling
    # server-side, never trust the UI preset the request claims to have used. Both bounds
    # raise the same 400 (not pydantic's 422 for the upper one) — consistent with every other
    # error on this endpoint and with the documented contract (#4).
    if body.amount_minor < max(1, min_dep):
        raise HTTPException(400, "amount below the minimum top-up")
    if body.amount_minor > MAX_DEPOSIT_AMOUNT_MINOR:
        raise HTTPException(400, "amount above the maximum top-up")

    txn = Transaction(
        user_id=user.id,
        type=TransactionType.DEPOSIT,
        status=TransactionStatus.PENDING,
        amount_minor=body.amount_minor,
        currency=Currency.RUB,
    )

    if body.method != "stars":
        return await _topup_with_gateway(container, user, txn, body.method)

    # Stars: pending tx + invoice link opened via Telegram.WebApp.openInvoice.
    async with container.uow() as uow:
        await uow.transactions.add(txn)
        await uow.commit()
        payment_id = str(txn.payment_id)
    stars = max(1, math.ceil(body.amount_minor / max(1, stars_rate)))

    from aiogram import Bot
    from aiogram.exceptions import TelegramAPIError
    from aiogram.types import LabeledPrice

    bot = Bot(token=container.settings.bot.token)
    try:
        try:
            link = await bot.create_invoice_link(
                title="Пополнение баланса",
                description=f"Пополнение на {fmt_money(body.amount_minor)}",
                payload=payment_id,
                currency="XTR",
                prices=[LabeledPrice(label="Баланс", amount=stars)],
            )
        except TelegramAPIError as exc:
            # Invoice refused (amount out of Telegram's limits, bot blocked, network hiccup…) —
            # cancel the orphan PENDING txn instead of stranding it as an eternal «⏳ Пополнение»
            # that list_stuck_pending() can never pick up (no gateway_type/external_id on a Stars
            # row). Mirrors the bot's own _topup_with_stars (src/bot/handlers/purchase.py) (#1).
            # TelegramAPIError (not just TelegramBadRequest) — aiogram wraps network errors and
            # flood-control retry-after under this same base, and a revoked/unauthorized bot
            # token raises TelegramUnauthorizedError, not TelegramBadRequest; the narrower catch
            # let every one of those slip past `except` and 500 out with the txn stuck PENDING.
            log.warning(
                "cabinet topup invoice failed",
                amount_minor=body.amount_minor,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            async with container.uow() as uow:
                await uow.transactions.transition_status(
                    UUID(payment_id), TransactionStatus.CANCELED, (TransactionStatus.PENDING,)
                )
                await uow.commit()
            raise HTTPException(
                502, "failed to create the Stars invoice — try again or another amount"
            ) from exc
    finally:
        await bot.session.close()
    return {"ok": True, "invoice_link": link}


async def _topup_with_gateway(
    container: AppContainer, user: User, txn: Transaction, method: str
) -> dict[str, Any]:
    """Hosted top-up: pending DEPOSIT tx -> provider invoice -> redirect URL.

    Mirrors ``_pay_with_gateway`` above; the provider webhook completes the transaction
    through the standard idempotent pipeline, crediting the balance — nothing is fulfilled
    here.
    """
    from src.application.services.pay_forms import split_method
    from src.core.enums import PaymentGatewayType

    gateway_value, form = split_method(method)  # "platega@sbp" -> ("platega", "sbp")
    try:
        gtype = PaymentGatewayType(gateway_value)
    except ValueError as exc:
        raise HTTPException(400, "unknown payment method") from exc

    async with container.uow() as uow:
        gateways = await uow.payment_gateways.list()
        offered = {
            m["id"] for m in _gateway_methods(gateways, container.gateway_factory.supported())
        }
        if method not in offered:
            # See the matching guard in _pay_with_gateway above (#5).
            raise HTTPException(400, "payment method is not enabled")
        row = await uow.payment_gateways.get_active(gtype)
        if row is None or gtype not in container.gateway_factory.supported():
            raise HTTPException(400, "payment method is not enabled")
        settings = decrypt_gateway_settings(container.secret_box, dict(row.settings))
        await uow.transactions.add(txn)
        miniapp_url = str(await container.bot_config.value(uow, "SUBSCRIPTION_MINI_APP_URL") or "")
        gateway = container.gateway_factory.create(gtype, settings)
        try:
            result = await gateway.create_payment(
                PaymentContext(
                    payment_id=txn.payment_id,
                    amount=Money(txn.amount_minor, txn.currency),
                    description=f"Пополнение баланса · {fmt_money(txn.amount_minor)}",
                    user_id=user.id,
                    telegram_id=user.telegram_id,
                    return_url=miniapp_url or None,
                    metadata={"form": form} if form else {},
                )
            )
        except Exception as exc:
            log.error("gateway create_payment failed", gateway=method, error=str(exc))
            raise HTTPException(502, f"panel error: provider {method} failed") from exc
        if result.kind is not PaymentResultKind.REDIRECT or not result.redirect_url:
            raise HTTPException(502, f"provider {method} returned no payment url")
        txn.gateway_type = gtype
        txn.external_id = result.external_id
        txn.gateway_display_name = row.display_name or gtype.value
        await uow.commit()
        return {"ok": True, "redirect_url": result.redirect_url}


class PromoIn(BaseModel):
    code: str = Field(..., min_length=2, max_length=64)


@router.post("/promocode")
async def apply_promocode(
    body: PromoIn,
    user: User = Depends(cabinet_user),
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    async with container.uow() as uow:
        u = await uow.users.get(user.id)
        assert u is not None
        try:
            reward = await container.promo.apply(uow, u, body.code.strip().upper())
        except PromoError as exc:
            return {"ok": False, "reward_type": None, "message": str(exc)}
        await uow.commit()
    return {"ok": True, "reward_type": reward.value, "message": None}  # #11: consistent shape


@router.get("/support")
async def support_history(
    user: User = Depends(cabinet_user), container: AppContainer = Depends(get_container)
) -> dict[str, Any]:
    """Current support conversation (mini-app / web-cabinet chat + polling operator replies)."""
    return await support.support_history(container, user)


@router.post("/support")
async def support_send(
    body: SupportIn,
    request: Request,
    user: User = Depends(cabinet_user),
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    """Post a support message; the AI answers/escalates (same engine as the bot tickets).
    The message is tagged mini-app or site by the auth that was used (cabinet_source)."""
    from src.web.routes.cabinet_auth import _client_ip, _rate_limit

    await _rate_limit(container, "cab-sup", _client_ip(request), limit=20, window=60)
    await _rate_limit(container, "cab-sup-u", str(user.id), limit=10, window=60)
    return await support.support_send(container, user, body.text, source=cabinet_source(request))


@router.post("/support/photo")
async def support_send_photo(
    request: Request,
    user: User = Depends(cabinet_user),
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    """A screenshot into the support conversation (mini-app / web cabinet). Stored like the
    bot's ticket screenshots (uploads/tickets/) so the admin thread renders it inline. The
    multipart body is parsed only after auth + rate limits (see support.photo_form)."""
    from src.web.routes.cabinet_auth import _client_ip, _rate_limit

    await _rate_limit(container, "cab-photo", _client_ip(request), limit=10, window=60)
    await _rate_limit(container, "cab-photo-u", str(user.id), limit=5, window=60)
    async with support.photo_form(request) as (file, text):
        return await support.support_send_photo(
            container, user, file, text, source=cabinet_source(request)
        )


@router.post("/trial")
async def activate_trial(
    user: User = Depends(cabinet_user), container: AppContainer = Depends(get_container)
) -> dict[str, Any]:
    async with container.uow() as uow:
        cfg = container.bot_config
        if not bool(await cfg.value(uow, "TRIAL_ENABLED")):
            raise HTTPException(400, "trial disabled")
        # FOR UPDATE: two concurrent /trial calls must not both pass the check.
        u = await uow.users.lock_for_update(user.id)
        if u is None or not u.is_trial_available:
            raise HTTPException(400, "trial already used")
        # A trial grant() creates a NEW panel user and overwrites current_subscription_id, so
        # activating it over a live (usually paid) subscription orphans that subscription and
        # hides its remaining days. Refuse while a usable subscription exists (buy-first users
        # keep is_trial_available=True, so the flag alone doesn't guard this).
        if u.current_subscription_id is not None:
            existing = await uow.subscriptions.get(u.current_subscription_id)
            if existing is not None and existing.status.is_usable:
                raise HTTPException(409, "already have an active subscription")
        days = int(await cfg.value(uow, "TRIAL_DURATION_DAYS"))
        traffic_gb = int(await cfg.value(uow, "TRIAL_TRAFFIC_GB"))
        devices = int(await cfg.value(uow, "TRIAL_DEVICE_LIMIT"))
        hide_link = bool(await cfg.value(uow, "HIDE_SUBSCRIPTION_LINK"))
        # Paid trial: charge the wallet before provisioning, exactly like the bot (#3) — grant()
        # itself never charges, so without this the mini-app/web gave a configured paid trial free.
        trial_price = int(await cfg.value(uow, "TRIAL_PRICE"))
        if trial_price > 0 and not await uow.users.debit_balance_guarded(u, trial_price):
            raise HTTPException(402, "insufficient balance for the paid trial")
        plan = await uow.plans.find_one(is_trial=True) or await uow.plans.find_one(name="Trial")
        if plan is not None and not plan.is_trial:
            plan.is_trial = True
        if plan is None:
            plan = Plan(
                public_code="trial",
                name="Trial",
                is_trial=True,
                is_active=False,
                traffic_limit_bytes=traffic_gb * GIB or None,
                device_limit=devices,
            )
            await uow.plans.add(plan)
        req = PurchaseRequest(
            user_id=u.id,
            plan_id=plan.id,
            duration_days=days,
            currency=Currency.RUB,
            purchase_type=PurchaseType.NEW,
        )
        try:
            sub = await container.subscriptions.grant(
                uow, user=u, plan=plan, req=req, is_trial=True
            )
        except RemnawaveError as exc:
            raise HTTPException(502, "provisioning temporarily unavailable") from exc
        await uow.commit()
        from src.application.events import TrialGranted

        await container.event_bus.publish(TrialGranted(user_id=u.id, subscription_id=sub.id))
        return {"ok": True, "days": days, "subscription": _sub_payload(sub, hide_link=hide_link)}


@router.get("/connection")
async def connection(
    request: Request,
    user: User = Depends(cabinet_user),
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    """Step-2 data for the Connect tab: personal subscription URL + deep links."""
    async with container.uow() as uow:
        sub = (
            await uow.subscriptions.get(user.current_subscription_id)
            if user.current_subscription_id
            else None
        )
        hide_link = bool(await container.bot_config.value(uow, "HIDE_SUBSCRIPTION_LINK"))
        enabled = parse_enabled_apps(str(await container.bot_config.value(uow, "CONNECTION_APPS")))
        from_panel = bool(await container.bot_config.value(uow, "CONNECTION_APPS_FROM_PANEL"))
    if sub is None or not sub.status.is_usable or not sub.subscription_url:
        raise HTTPException(404, "no active subscription")
    url = sub.subscription_url
    apps = connection_apps(url, sub.crypto_link, enabled)
    # Per-platform apps + steps from the panel's subscription page (None -> the mini-app keeps
    # the CONNECTION_APPS wizard below: panel down, no config, or switched off by the owner).
    platforms = (
        await platform_apps(
            container.remnawave_client,
            container.redis,
            subscription_url=url,
            crypto_link=sub.crypto_link,
            username=RemnawaveService.username_for(sub.short_id),
            enabled=enabled,
            hide_link=hide_link,
        )
        if from_panel
        else None
    )
    # App-scheme links go out as signed absolute /dl URLs: /dl opens only links we issued, and
    # an https link is what WebApp.openLink() takes (an older cached mini-app opens it as is).
    secret, base = dl_secret(container), public_base(container, request)
    for a in apps:
        a["deep_link"] = dl_url(a["deep_link"], secret, base)
    if platforms:
        sign_import_links(platforms, secret, base)
    return {
        # When the owner hides the raw link, the app still imports via deep links; it just
        # doesn't render the copyable URL box (HIDE-1). Deep links stay so import keeps working.
        "subscription_url": None if hide_link else url,
        "expires_at": sub.expire_at.isoformat() if sub.expire_at else None,
        # apps = only the owner-enabled clients (ordered); deep_links kept for back-compat.
        "apps": apps,
        "deep_links": {a["key"]: a["deep_link"] for a in apps},
        "platforms": platforms,
        "hide_link": hide_link,
    }


@router.post("/subscription/reset-link")
@router.post("/subscription/reset-devices")  # #7: contract/client name — same reset, kicks devices
async def reset_link(
    request: Request,
    background: BackgroundTasks,
    user: User = Depends(cabinet_user),
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    """Self-serve: rotate the subscription URL on the panel (revoke) and drop stale sessions.

    Rate-limited to once per 10 min per user so tap-spam can't churn the panel; the old link
    stops working immediately, so the client must show and re-import the returned new URL.
    """
    async with container.uow() as uow:
        sub = (
            await uow.subscriptions.get(user.current_subscription_id)
            if user.current_subscription_id
            else None
        )
    panel_ref = sub.panel_ref if sub is not None else None
    # Attach telegram_id: a uuid/short_id-only ref (2.x-era or imported subscriptions) can't be
    # resolved to a v3 numeric id when the panel username doesn't match this bot's own
    # `sub_<short_id>` convention — the client's last-resort lookup needs telegram_id, which
    # `sub.panel_ref` alone never carries (see PanelUserRef, subscription.py's grant/renew/change).
    if panel_ref is not None:
        panel_ref = replace(panel_ref, telegram_id=user.telegram_id)
    if sub is None or not sub.status.is_usable or panel_ref is None:
        raise HTTPException(404, "no active subscription")
    if not await container.redis.set(f"resetlink:{user.id}", "1", nx=True, ex=600):
        raise HTTPException(429, "link was just reset — try again in a few minutes")
    try:
        revoked = await container.remnawave_client.revoke_subscription(panel_ref)
    except Exception as exc:
        # Release the throttle so a transient panel hiccup doesn't lock the user out of retrying
        # for 10 minutes while their leaked link is still live.
        await container.redis.delete(f"resetlink:{user.id}")
        raise HTTPException(502, "panel temporarily unavailable") from exc
    new_url = revoked.subscription_url or sub.subscription_url
    async with container.uow() as uow:
        fresh = await uow.subscriptions.get(sub.id)
        if fresh is not None:
            fresh.subscription_url = new_url
            fresh.crypto_link = None  # the old happ link is stale after rotation
            await uow.commit()
    # The Windows app authenticates with the link's token — the old one must die right now,
    # not when its cached resolve expires.
    from src.web.routes.app_api import forget_link

    await forget_link(container, sub.subscription_url)
    with contextlib.suppress(Exception):  # best-effort: link is already rotated
        await container.remnawave_client.drop_connections(panel_ref)
    # LAN Play: devices registered with the old link are cut off (after the response).
    from src.infrastructure.services.lan import expire_subscription_nodes

    background.add_task(expire_subscription_nodes, container, sub.id)
    return {
        "ok": True,  # #7: reset-devices contract shape; the url is a useful superset
        "subscription_url": new_url,
        "deep_links": {
            k: dl_url(v, dl_secret(container), public_base(container, request))
            for k, v in build_deep_links(new_url or "", None).items()
        },
    }


@router.get("/traffic")
async def traffic(
    user: User = Depends(cabinet_user), container: AppContainer = Depends(get_container)
) -> dict[str, Any]:
    """Usage-graph data: current used/limit + the last 30 daily cumulative readings.

    The client reverses the series and diffs consecutive days for per-day usage (a drop
    means the monthly traffic reset kicked in).
    """
    async with container.uow() as uow:
        sub = (
            await uow.subscriptions.get(user.current_subscription_id)
            if user.current_subscription_id
            else None
        )
        if sub is None:
            return {"used_bytes": 0, "limit_bytes": 0, "unlimited": True, "series": []}
        if sub.status.is_usable:
            await container.traffic.refresh_used_bytes(sub, telegram_id=user.telegram_id)
            await uow.commit()
        rows = await uow.traffic.series(sub.id, limit=30)
    return {
        "used_bytes": sub.traffic_used_bytes,
        "limit_bytes": sub.traffic_limit_bytes,
        "unlimited": not sub.traffic_limit_bytes,
        "series": [{"day": r.day, "used_bytes": r.used_bytes} for r in reversed(rows)],
    }


@router.get("/config")
async def app_config(container: AppContainer = Depends(get_container)) -> dict[str, Any]:
    """Public theming config (no auth) so the shell can paint before initData checks."""
    from src.infrastructure.services.oauth import PROVIDER_NAMES
    from src.infrastructure.services.user_mail import support_username, windows_app_url

    async with container.uow() as uow:
        miniapp = await uow.miniapp.get_or_create()
        cfg = container.bot_config
        # Which social logins are actually set up — the login page hides the rest instead of
        # showing a button that 400s with "provider not configured".
        oauth_providers = [
            name
            for name in PROVIDER_NAMES
            if str(await cfg.value(uow, f"OAUTH_{name.upper()}_CLIENT_ID") or "")
            and str(await cfg.value(uow, f"OAUTH_{name.upper()}_CLIENT_SECRET") or "")
        ]
        # Public anyway (the site shows it): the web cabinet's «Написать в Telegram».
        support_telegram = await support_username(container, uow)
        windows_app = await windows_app_url(container, uow, relative=True)
        await uow.commit()
    return {
        "template": miniapp.template,
        "title": miniapp.title,
        "greeting": miniapp.greeting,
        "accent_color": miniapp.accent_color,
        "published_at": miniapp.published_at.isoformat() if miniapp.published_at else None,
        "oauth_providers": oauth_providers,
        "support_telegram": support_telegram,
        # «Скачать для Windows» in the web cabinet's «Подключение»; "" — no button.
        "windows_app_url": windows_app,
    }


@router.get("/devices")
async def list_devices(
    user: User = Depends(cabinet_user), container: AppContainer = Depends(get_container)
) -> dict[str, Any]:
    """HWID devices bound to the current subscription's panel user."""
    async with container.uow() as uow:
        sub = (
            await uow.subscriptions.get(user.current_subscription_id)
            if user.current_subscription_id
            else None
        )
    panel_ref = sub.panel_ref if sub is not None else None
    # Attach telegram_id: a uuid/short_id-only ref (2.x-era or imported subscriptions) can't be
    # resolved to a v3 numeric id when the panel username doesn't match this bot's own
    # `sub_<short_id>` convention — the client's last-resort lookup needs telegram_id, which
    # `sub.panel_ref` alone never carries (see PanelUserRef, subscription.py's grant/renew/change).
    if panel_ref is not None:
        panel_ref = replace(panel_ref, telegram_id=user.telegram_id)
    if sub is None or panel_ref is None:
        return {"items": [], "device_limit": None}
    try:
        devices = await container.remnawave_client.get_devices(panel_ref)
    except Exception as exc:
        raise HTTPException(502, "panel temporarily unavailable") from exc
    return {
        "items": [
            {
                "hwid": d.hwid,
                "platform": d.platform,
                "model": d.device_model,
                "created_at": d.created_at,
            }
            for d in devices
        ],
        "device_limit": sub.device_limit,
    }


@router.delete("/devices/{hwid}")
async def delete_device(
    hwid: str,
    user: User = Depends(cabinet_user),
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    async with container.uow() as uow:
        sub = (
            await uow.subscriptions.get(user.current_subscription_id)
            if user.current_subscription_id
            else None
        )
    panel_ref = sub.panel_ref if sub is not None else None
    # Attach telegram_id: a uuid/short_id-only ref (2.x-era or imported subscriptions) can't be
    # resolved to a v3 numeric id when the panel username doesn't match this bot's own
    # `sub_<short_id>` convention — the client's last-resort lookup needs telegram_id, which
    # `sub.panel_ref` alone never carries (see PanelUserRef, subscription.py's grant/renew/change).
    if panel_ref is not None:
        panel_ref = replace(panel_ref, telegram_id=user.telegram_id)
    if sub is None or panel_ref is None:
        raise HTTPException(400, "no active subscription")
    try:
        await container.remnawave_client.delete_device(panel_ref, hwid[:64])
    except Exception as exc:
        raise HTTPException(502, "panel temporarily unavailable") from exc
    return {"ok": True}
