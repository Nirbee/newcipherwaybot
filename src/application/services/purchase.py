"""PurchaseService — turns a PurchaseRequest into a Transaction and fulfils it.

``start`` creates a PENDING transaction with frozen snapshots and (for free purchases) fulfils
immediately. ``fulfill`` provisions the subscription. Payment-driven fulfilment goes through
:class:`~src.application.services.payment.PaymentService` which owns the idempotent CAS.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from src.application.common.events import EventBus
from src.application.dto.pricing import PriceQuote, PurchaseRequest
from src.application.events import SubscriptionPurchased
from src.application.services.holiday import not_used_yet, offers_from_snapshot
from src.application.services.pricing import PricingService
from src.application.services.subscription import SubscriptionService, _plan_snapshot
from src.core.constants import BYTES_PER_GB
from src.core.enums import (
    Currency,
    HolidayRewardType,
    PurchaseType,
    SubscriptionStatus,
    TransactionStatus,
    TransactionType,
)
from src.core.exceptions import InsufficientBalance, InvalidStateTransition, PurchaseError
from src.infrastructure.database.models.plan import Plan
from src.infrastructure.database.models.subscription import Subscription
from src.infrastructure.database.models.transaction import Transaction

if TYPE_CHECKING:
    from src.application.services.bot_config import BotConfigService
    from src.infrastructure.database.models.user import User
    from src.infrastructure.database.uow import UnitOfWork

# Shown with the «баланс пополнен» message of such a payment.
DISCOUNT_SPENT_NOTE = (
    "ℹ️ Разовая скидка из этого счёта уже использована в другой покупке, поэтому вся сумма "
    "зачислена на баланс. Ей можно оплатить подписку."
)

# The hidden service plan constructor purchases hang off (snapshot + subscriptions.plan_id FK).
# Inactive so it never shows up in the buyable catalogue; created lazily like the trial plan.
CONSTRUCTOR_PLAN_CODE = "constructor"
CONSTRUCTOR_PLAN_NAME = "Конструктор"


class PurchaseService:
    def __init__(
        self,
        pricing: PricingService,
        subscriptions: SubscriptionService,
        event_bus: EventBus,
        config: BotConfigService | None = None,
    ) -> None:
        self._pricing = pricing
        self._subscriptions = subscriptions
        self._events = event_bus
        self._config = config

    async def start(self, uow: UnitOfWork, req: PurchaseRequest) -> tuple[Transaction, PriceQuote]:
        """Create the PENDING transaction. Free purchases are completed inline."""
        plan = await uow.plans.get(req.plan_id)
        if plan is None:
            raise PurchaseError(f"plan {req.plan_id} not found")
        quote = await self._pricing.quote(uow, req)
        if quote.is_free:
            # No payment will check the discount later, and the quote was made without the lock:
            # the same 100 % offer in parallel requests gave a free period for each of them.
            user = await uow.users.lock_for_update(req.user_id)
            if user is None or user.purchase_discount_pct < quote.one_shot_pct:
                raise PurchaseError("скидка уже использована — откройте покупку заново")

        snapshot = _plan_snapshot(plan)
        if req.traffic_limit_bytes is not None:
            snapshot["traffic_limit_bytes"] = req.traffic_limit_bytes
        if req.device_limit is not None:
            snapshot["device_limit"] = req.device_limit
        if req.constructor_period_id is not None:
            gb = (req.traffic_limit_bytes or 0) // BYTES_PER_GB
            snapshot["name"] = f"{plan.name} · {gb} ГБ" if gb else f"{plan.name} · ∞"
        if req.purchase_type is PurchaseType.TRAFFIC_TOPUP and req.traffic_pack_id is not None:
            pack = await uow.traffic_packs.get(req.traffic_pack_id)
            if pack is not None:
                snapshot["name"] = f"+{pack.gb} ГБ трафика"

        txn = Transaction(
            user_id=req.user_id,
            type=TransactionType.SUBSCRIPTION_PAYMENT,
            status=TransactionStatus.PENDING,
            amount_minor=quote.final.amount_minor,
            currency=req.currency,
            purchase_type=req.purchase_type,
            plan_snapshot=snapshot,
            pricing=self.pricing_snapshot(req, quote),
        )
        await uow.transactions.add(txn)

        if quote.is_free:
            moved = await uow.transactions.transition_status(
                txn.payment_id, TransactionStatus.COMPLETED, (TransactionStatus.PENDING,)
            )
            if moved:
                await self.fulfill(uow, txn)
        return txn, quote

    async def ensure_constructor_plan(self, uow: UnitOfWork) -> Plan:
        """Get-or-create the hidden service plan constructor purchases are booked under."""
        plan = await uow.plans.find_one(
            public_code=CONSTRUCTOR_PLAN_CODE
        ) or await uow.plans.find_one(name=CONSTRUCTOR_PLAN_NAME)
        if plan is None:
            plan = Plan(
                public_code=CONSTRUCTOR_PLAN_CODE,
                name=CONSTRUCTOR_PLAN_NAME,
                is_active=False,  # not in the catalogue — bought through the constructor flow
            )
            await uow.plans.add(plan)
        return plan

    async def build_constructor_request(
        self,
        uow: UnitOfWork,
        *,
        user_id: int,
        period_id: int,
        pack_id: int,
        currency: Currency = Currency.RUB,
        device_limit: int | None = None,
    ) -> PurchaseRequest:
        """Turn a period+pack selection into a PurchaseRequest (shared by bot + mini-app).

        Validates the rows, freezes the traffic limit from the pack (0 GB -> unlimited) and
        resolves NEW/RENEW against the hidden constructor plan.
        """
        plan = await self.ensure_constructor_plan(uow)
        period = await uow.constructor_periods.get(period_id)
        pack = await uow.traffic_packs.get(pack_id)
        if period is None or not period.is_active:
            raise PurchaseError("выбранный период недоступен")
        if pack is None or not pack.is_active:
            raise PurchaseError("выбранный пакет трафика недоступен")
        ptype, sub_id = await self.resolve_purchase_type(uow, user_id, plan.id)
        return PurchaseRequest(
            user_id=user_id,
            plan_id=plan.id,
            duration_days=period.days,
            currency=currency,
            purchase_type=ptype,
            subscription_id=sub_id,
            constructor_period_id=period.id,
            traffic_pack_id=pack.id,
            traffic_limit_bytes=pack.gb * BYTES_PER_GB,  # 0 -> unlimited
            device_limit=device_limit,
        )

    async def resolve_purchase_type(
        self, uow: UnitOfWork, user_id: int, plan_id: int, *, subscription_id: int | None = None
    ) -> tuple[PurchaseType, int | None]:
        """Decide NEW / RENEW / CHANGE for a plan purchase (shared by bot + mini-app).

        A brand-new panel account is minted ONLY when the user has no existing panel-backed
        subscription to extend. If they already have one — even EXPIRED/DISABLED, or a
        **migrated** sub with no local plan (``plan_id`` NULL) — the purchase RENEWs/CHANGEs
        the SAME Remnawave account instead of orphaning it with a duplicate. This was the
        "оплатил → создался новый аккаунт, подписка не продлилась" bug: on migrated installs
        every sub has ``plan_id = NULL``, so the old ``plan_id == plan_id``/``is not None``
        checks fell straight through to NEW for all 273 imported users. Same-or-absent plan ->
        RENEW (extend, keep uuid); a different KNOWN plan -> CHANGE (switch, prorated credit).

        ``subscription_id`` resolves against THAT subscription of the user instead of the
        current one (the Windows app pays for the subscription its token proves). If it isn't
        the user's or can't be extended any more, the current subscription decides as usual.
        """

        def extendable(sub: Subscription | None) -> bool:
            return (
                sub is not None
                and sub.panel_ref is not None  # a real panel user we can extend/revive
                and sub.status is not SubscriptionStatus.DELETED
            )

        sub = None
        if subscription_id is not None:
            pinned = await uow.subscriptions.get(subscription_id)
            if extendable(pinned) and pinned is not None and pinned.user_id == user_id:
                sub = pinned
        if sub is None:
            user = await uow.users.get(user_id)
            sub = (
                await uow.subscriptions.get(user.current_subscription_id)
                if user is not None and user.current_subscription_id
                else None
            )
        if sub is not None and extendable(sub):
            if sub.plan_id is not None and sub.plan_id != plan_id:
                return PurchaseType.CHANGE, sub.id
            return PurchaseType.RENEW, sub.id  # same plan OR plan-less (migrated) -> extend
        return PurchaseType.NEW, None

    async def checkout_from_balance(
        self, uow: UnitOfWork, req: PurchaseRequest
    ) -> tuple[Transaction, PriceQuote]:
        """Buy from the wallet balance in one transaction (shared by bot + mini-app).

        Does NOT commit — the caller owns the boundary, so a panel failure in ``fulfill`` rolls
        the whole purchase (including the balance debit) back. Raises ``InsufficientBalance`` /
        ``InvalidStateTransition`` / ``RemnawaveError`` for the caller to map to its response.
        """
        # Serialize concurrent taps on the same wallet (aiogram runs updates in parallel): without
        # the lock two near-simultaneous buys both resolve NEW and both grant a panel user,
        # orphaning the first (#6). Under the lock the 2nd re-resolves to RENEW against the 1st.
        if await uow.users.lock_for_update(req.user_id) is None:
            raise PurchaseError(f"user {req.user_id} not found")
        # A plan buy re-resolves NEW/RENEW/CHANGE under the lock so the 2nd tap renews the 1st
        # tap's sub instead of orphaning it. Traffic top-ups keep their type (resolve only knows
        # NEW/RENEW/CHANGE); the lock still serializes them.
        if req.purchase_type is not PurchaseType.TRAFFIC_TOPUP:
            ptype, sub_id = await self.resolve_purchase_type(
                uow,
                req.user_id,
                req.plan_id,
                subscription_id=req.subscription_id if req.pin_subscription else None,
            )
            req = replace(req, purchase_type=ptype, subscription_id=sub_id)
        txn, quote = await self.start(uow, req)
        if quote.is_free:
            return txn, quote  # start() already completed + fulfilled the free purchase
        user = await uow.users.get(req.user_id)
        if user is None:
            raise PurchaseError(f"user {req.user_id} not found")
        if not await uow.users.debit_balance_guarded(user, quote.final.amount_minor):
            raise InsufficientBalance("insufficient balance")
        moved = await uow.transactions.transition_status(
            txn.payment_id, TransactionStatus.COMPLETED, (TransactionStatus.PENDING,)
        )
        if not moved:
            raise InvalidStateTransition("transaction already processed")
        await self.fulfill(uow, txn)
        return txn, quote

    async def fulfill(self, uow: UnitOfWork, txn: Transaction) -> Subscription:
        """Provision the subscription for a completed transaction and emit the event."""
        user = await uow.users.get(txn.user_id)
        if user is None:
            raise PurchaseError(f"user {txn.user_id} not found")
        snapshot = txn.plan_snapshot or {}
        plan = await uow.plans.get(int(snapshot["plan_id"]))
        if plan is None:
            raise PurchaseError("plan referenced by transaction snapshot no longer exists")

        pricing = txn.pricing
        # Re-resolve NEW/RENEW/CHANGE under a user row-lock at *fulfilment* time. A hosted
        # payment (or Stars) can settle long after the invoice was created, by which point the
        # buyer may already have a subscription; a frozen NEW would mint a duplicate panel
        # account and orphan the paid one. checkout_from_balance already re-resolves under a
        # lock — this closes the same hole on the webhook/Stars fulfilment path.
        purchase_type = txn.purchase_type or PurchaseType.NEW
        subscription_id = pricing.get("subscription_id")
        pinned = pricing.get("pinned_subscription_id")  # paid for ONE subscription (the app)
        # Lock the user row for EVERY fulfilment, topups included: two webhooks for two paid
        # traffic packs settle on separate workers, and the topup branch does an unlocked
        # read-modify-write of traffic_limit_bytes (+= pack) — without the lock both read the
        # same limit and one paid pack is lost. The lock serializes them.
        await uow.users.lock_for_update(txn.user_id)
        if purchase_type is not PurchaseType.TRAFFIC_TOPUP:
            purchase_type, subscription_id = await self.resolve_purchase_type(
                uow, txn.user_id, plan.id, subscription_id=int(pinned) if pinned else None
            )
        req = PurchaseRequest(
            user_id=txn.user_id,
            plan_id=plan.id,
            duration_days=int(pricing["duration_days"]),
            currency=txn.currency,
            internal_squads=tuple(pricing.get("internal_squads", [])),
            external_squad=pricing.get("external_squad"),
            purchase_type=purchase_type,
            subscription_id=subscription_id,
            constructor_period_id=pricing.get("constructor_period_id"),
            traffic_pack_id=pricing.get("traffic_pack_id"),
            traffic_limit_bytes=pricing.get("traffic_limit_bytes"),
            device_limit=pricing.get("device_limit"),
        )
        # Money actually came in (not a 100%-off promo purchase): a renewed trial is paid now.
        paid = txn.amount_minor > 0
        gift_days = await self.settle_promos(uow, user, txn, req.purchase_type)
        subscription = await self._provision(
            uow, user=user, plan=plan, req=req, paid=paid, gift_days=gift_days
        )
        await self.consume_sale(uow, txn)
        await uow.flush()  # populate subscription.id
        # Link the payment to the subscription it provisioned — the plan-change credit
        # (PricingService._change_credit) needs this to value the unused remainder.
        txn.pricing = {**(txn.pricing or {}), "subscription_id": subscription.id}

        await self._events.publish(
            SubscriptionPurchased(
                user_id=user.id,
                subscription_id=subscription.id,
                transaction_id=txn.id,
                purchase_type=req.purchase_type,
            )
        )
        return subscription

    async def credit_if_discount_spent(self, uow: UnitOfWork, txn: Transaction) -> bool:
        """A paid invoice priced with a one-shot discount that another purchase has spent since:
        turn it into a wallet top-up (the caller credits the money). Otherwise one 50 % offer
        frozen in several open invoices would sell a period at half price for each of them;
        refusing the payment instead would lose money the customer has already sent."""
        pricing = txn.pricing or {}
        if not pricing.get("one_shot_pct") or txn.currency is not Currency.RUB:
            return False
        if self._config is not None and not await self._config.value(uow, "BALANCE_ENABLED"):
            return False  # the customer could not spend a balance: deliver what was paid for
        # The lock: two invoices settling at once must see each other.
        user = await uow.users.lock_for_update(txn.user_id)
        if user is None or not await self.discount_spent(uow, user, txn):
            return False
        txn.type = TransactionType.DEPOSIT
        txn.pricing = {
            **{k: v for k, v in pricing.items() if k != "pinned_subscription_id"},
            "subscription_id": None,  # a refund must not switch off a subscription it didn't buy
            "discount_spent": True,
            "ordered": txn.purchase_type.value if txn.purchase_type else None,
        }
        txn.purchase_type = None
        return True

    @staticmethod
    async def discount_spent(uow: UnitOfWork, user: User, txn: Transaction) -> bool:
        """Was the one-shot discount in ``txn``'s price already used by another purchase?"""
        if not (txn.pricing or {}).get("one_shot_pct"):
            return False
        if user.purchase_discount_pct <= 0:
            return True
        # The customer has a discount again (a new offer): the old one was still spent if a
        # purchase that used it completed after this invoice was made.
        used = await uow.session.scalars(
            select(Transaction.pricing).where(
                Transaction.user_id == txn.user_id,
                Transaction.id != txn.id,
                Transaction.type == TransactionType.SUBSCRIPTION_PAYMENT,
                Transaction.status.in_((TransactionStatus.COMPLETED, TransactionStatus.REFUNDED)),
                Transaction.completed_at >= txn.created_at,
            )
        )
        return any((pricing or {}).get("one_shot_pct") for pricing in used)

    async def settle_promos(
        self, uow: UnitOfWork, user: User, txn: Transaction, purchase_type: PurchaseType
    ) -> int:
        """Hand out the promo-calendar gifts frozen on this completed purchase and spend the
        customer's one-shot discount if the price included it.
        Returns the days to add to the paid period. Call under the user's row lock — a days /
        balance gift is once per customer. Touches only the customer's own rows: a counter
        shared by all buyers deadlocked with the referral reward, so the admin screen counts
        ``holidays_granted`` instead (holiday.paid_count)."""
        pricing = txn.pricing or {}
        offers = offers_from_snapshot(pricing)
        # Not part of this price (a holiday discount replaced it, or it was granted after the
        # invoice was made) -> it is still the customer's. Invoices older than this field: any
        # purchase without a holiday discount spends it.
        holiday_price = any(o.reward_type is HolidayRewardType.DISCOUNT for o in offers)
        if pricing.get("one_shot_pct", not holiday_price):
            self._subscriptions.apply_purchase_discount_reset(user, purchase_type)
        if not offers:
            return 0
        granted = await not_used_yet(uow, user.id, offers, exclude_transaction_id=txn.id)
        txn.pricing = {**pricing, "holidays_granted": [o.snapshot() for o in granted]}
        gift_days = 0
        for offer in granted:
            if offer.reward_type is HolidayRewardType.DAYS:
                gift_days += offer.value
            elif offer.reward_type is HolidayRewardType.BALANCE:
                await uow.users.increment_balance(user, offer.value)
        return gift_days

    async def consume_sale(self, uow: UnitOfWork, txn: Transaction) -> None:
        """Count the purchase against its sale's quota. Call after the panel write: the row is
        shared by all buyers, so its lock must not be held through a slow panel call."""
        sale_id = (txn.pricing or {}).get("sale_campaign_id")
        if sale_id:
            await uow.sales.consume(int(sale_id), dt.datetime.now(dt.UTC))

    async def _provision(
        self,
        uow: UnitOfWork,
        *,
        user: Any,
        plan: Any,
        req: PurchaseRequest,
        paid: bool = True,
        gift_days: int = 0,
    ) -> Subscription:
        """Route fulfilment by purchase type so a paid RENEW/CHANGE never mints a duplicate.
        ``gift_days`` (promo calendar) go on top of the paid period."""
        if req.purchase_type is PurchaseType.NEW:
            gifted = replace(req, duration_days=req.duration_days + gift_days)
            return await self._subscriptions.grant(uow, user=user, plan=plan, req=gifted)
        if req.purchase_type is PurchaseType.RENEW:
            if req.subscription_id is None:
                raise PurchaseError("RENEW requires subscription_id")
            sub = await uow.subscriptions.get(req.subscription_id)
            if sub is None or sub.user_id != user.id:
                raise PurchaseError(f"subscription {req.subscription_id} not found for renew")
            # Constructor renew may carry a different traffic pack — apply it before the
            # panel push (renew() builds the spec from the subscription's fields).
            if req.traffic_limit_bytes is not None:
                sub.traffic_limit_bytes = req.traffic_limit_bytes
            if req.device_limit is not None:
                sub.device_limit = req.device_limit
            # A migrated/plan-less sub (plan_id NULL) adopts the purchased plan on renew, so it
            # becomes a proper plan sub and future same-plan buys resolve cleanly to RENEW.
            return await self._subscriptions.renew(
                uow,
                sub,
                days=req.duration_days + gift_days,
                telegram_id=user.telegram_id,
                adopt_plan=plan if sub.plan_id is None else None,
                paid=paid,  # a paid renewal of a trial (a router one, say) ends the trial
            )
        if req.purchase_type is PurchaseType.CHANGE:
            if req.subscription_id is None:
                raise PurchaseError("CHANGE requires subscription_id")
            sub = await uow.subscriptions.get(req.subscription_id)
            if sub is None or sub.user_id != user.id:
                raise PurchaseError(f"subscription {req.subscription_id} not found for change")
            carryover = True
            if self._config is not None:
                carryover = bool(await self._config.value(uow, "TRIAL_CARRYOVER_DAYS"))
            # Proration: the paid remainder of the current period carries over as bonus days on
            # the new plan (computed here, at fulfilment, so it reflects the up-to-date remaining).
            bonus_days = await self._pricing.change_bonus_days(uow, req)
            return await self._subscriptions.change(
                uow,
                sub,
                user=user,
                plan=plan,
                req=req,
                carryover_trial=carryover,
                bonus_days=bonus_days + gift_days,
            )
        if req.purchase_type is PurchaseType.TRAFFIC_TOPUP:
            if req.subscription_id is None or req.traffic_pack_id is None:
                raise PurchaseError("traffic top-up requires subscription_id and traffic_pack_id")
            sub = await uow.subscriptions.get(req.subscription_id)
            pack = await uow.traffic_packs.get(req.traffic_pack_id)
            if sub is None or sub.user_id != user.id or pack is None:
                raise PurchaseError("subscription or traffic pack not found")
            if sub.traffic_limit_bytes <= 0:
                raise PurchaseError("subscription is already unlimited")
            sub.traffic_limit_bytes += pack.gb * BYTES_PER_GB
            return await self._subscriptions.push_limits(uow, sub, telegram_id=user.telegram_id)
        raise PurchaseError(f"purchase_type {req.purchase_type.value} is not supported yet")

    @staticmethod
    def pricing_snapshot(req: PurchaseRequest, quote: PriceQuote) -> dict[str, Any]:
        snapshot: dict[str, Any] = {
            "plan_id": req.plan_id,
            "duration_days": req.duration_days,
            "internal_squads": list(req.internal_squads),
            "external_squad": req.external_squad,
            "subscription_id": req.subscription_id,
            "base_minor": quote.base.amount_minor,
            "discount_pct": quote.discount_pct,
            "final_minor": quote.final.amount_minor,
            "components": quote.components,
            "constructor_period_id": req.constructor_period_id,
            "traffic_pack_id": req.traffic_pack_id,
            "traffic_limit_bytes": req.traffic_limit_bytes,
            "device_limit": req.device_limit,
            "sale_campaign_id": quote.sale_campaign_id,
            "one_shot_pct": quote.one_shot_pct,
        }
        if quote.holidays:
            snapshot["holidays"] = [o.snapshot() for o in quote.holidays]
        if req.pin_subscription and req.subscription_id is not None:
            snapshot["pinned_subscription_id"] = req.subscription_id
        return snapshot
