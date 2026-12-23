"""SubscriptionService — provisions and mutates subscriptions (panel-first, ADR-0005)."""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from src.application.dto.panel import PanelRef, ProvisionSpec
from src.application.dto.pricing import PurchaseRequest
from src.application.services.ids import generate_short_id
from src.application.services.panel_ledger import PanelExpiryLedger
from src.application.services.remnawave import RemnawaveService
from src.core.enums import PurchaseType, SubscriptionStatus
from src.core.exceptions import PurchaseError
from src.core.logging import get_logger
from src.infrastructure.database.models.plan import Plan
from src.infrastructure.database.models.subscription import Subscription
from src.infrastructure.database.models.user import User

if TYPE_CHECKING:
    from src.infrastructure.database.uow import UnitOfWork

_GIB = 1024**3


def _plan_snapshot(plan: Plan) -> dict[str, Any]:
    """Freeze the plan shape at purchase time (gotcha #8)."""
    return {
        "plan_id": plan.id,
        "name": plan.name,
        "type": plan.type.value,
        "traffic_limit_bytes": plan.traffic_limit_bytes,
        "device_limit": plan.device_limit,
        "traffic_limit_strategy": plan.traffic_limit_strategy,
        "internal_squads": list(plan.internal_squads),
        "external_squad": plan.external_squad,
    }


log = get_logger(__name__)


class SubscriptionService:
    def __init__(
        self, remnawave: RemnawaveService, ledger: PanelExpiryLedger | None = None
    ) -> None:
        self._remnawave = remnawave
        self._ledger = ledger or PanelExpiryLedger()

    async def _fallback_squads(self, uow: UnitOfWork, *, is_trial: bool) -> tuple[str, ...]:
        """Squads to provision with when neither the request nor the plan names one.

        Without this an unconfigured plan/trial (e.g. the lazily-created ``Trial`` plan, whose
        internal_squads is empty) provisions a squad-less panel user, and Remnawave answers its
        subscription with the default demo hosts ("No hosts found / Check Internal Squads tab").
        Sells every available synced squad; trials narrow to the trial-eligible ones when the
        owner has flagged any (this is the first place ``is_trial_eligible`` is actually read).
        """
        rows = [s for s in await uow.server_squads.list() if s.is_available]
        if is_trial:
            rows = [s for s in rows if s.is_trial_eligible] or rows
        return tuple(str(s.squad_uuid) for s in rows)

    async def grant(
        self,
        uow: UnitOfWork,
        *,
        user: User,
        plan: Plan,
        req: PurchaseRequest,
        is_trial: bool = False,
        mark_paid: bool = True,
        description: str | None = None,
        tag: str | None = None,
    ) -> Subscription:
        """Create a brand-new subscription: panel user first, then persist locally.

        ``mark_paid`` records that the user became a paying customer. A free promo grant passes
        False — a gift is neither a trial nor a purchase, so it must not flip has_had_paid (which
        gates NEW/EXISTING-only promos and feeds paid-conversion analytics).
        ``description`` / ``tag`` go to the panel user as is (a hand-added client's name / mark)."""
        now = dt.datetime.now(dt.UTC)
        # Constructor purchases override the (service) plan's limits with the picked pack.
        traffic_bytes = (
            req.traffic_limit_bytes
            if req.traffic_limit_bytes is not None
            else plan.traffic_limit_bytes or 0
        )
        device_limit = req.device_limit if req.device_limit is not None else plan.device_limit
        snapshot = _plan_snapshot(plan)
        snapshot["traffic_limit_bytes"] = traffic_bytes or None
        snapshot["device_limit"] = device_limit
        subscription = await self._provision(
            uow,
            user=user,
            plan_id=plan.id,
            snapshot=snapshot,
            expire_at=now + dt.timedelta(days=req.duration_days),
            traffic_limit_bytes=traffic_bytes,
            device_limit=device_limit,
            internal_squads=req.internal_squads or tuple(plan.internal_squads),
            external_squad=req.external_squad or plan.external_squad,
            is_trial=is_trial,
            description=description,
            tag=tag,
        )
        if is_trial:
            user.is_trial_available = False
        elif mark_paid:
            user.has_had_paid_subscription = True
        return subscription

    async def grant_manual(
        self,
        uow: UnitOfWork,
        *,
        user: User,
        expire_at: dt.datetime,
        traffic_limit_bytes: int,
        device_limit: int | None,
        internal_squads: tuple[str, ...] = (),
        description: str | None = None,
        tag: str | None = None,
    ) -> Subscription:
        """A subscription an admin hands out by hand, with no tariff behind it (cash customers,
        relatives): its own expiry and limits; squads as an unconfigured purchase gets them.
        Same panel-first path as :meth:`grant`; it is a gift, so the user is not marked paid."""
        return await self._provision(
            uow,
            user=user,
            plan_id=None,
            snapshot={
                "name": "Выдана вручную",
                "source": "manual",
                "traffic_limit_bytes": traffic_limit_bytes or None,
                "device_limit": device_limit,
            },
            expire_at=expire_at,
            traffic_limit_bytes=traffic_limit_bytes,
            device_limit=device_limit,
            internal_squads=internal_squads,
            external_squad=None,
            is_trial=False,
            description=description,
            tag=tag,
        )

    async def _provision(
        self,
        uow: UnitOfWork,
        *,
        user: User,
        plan_id: int | None,
        snapshot: dict[str, Any],
        expire_at: dt.datetime,
        traffic_limit_bytes: int,
        device_limit: int | None,
        internal_squads: tuple[str, ...],
        external_squad: str | None,
        is_trial: bool,
        description: str | None,
        tag: str | None,
    ) -> Subscription:
        short_id = generate_short_id()
        squads = internal_squads
        if not squads:  # unconfigured plan/trial → don't ship a squad-less (dead) panel user
            squads = await self._fallback_squads(uow, is_trial=is_trial)
        spec = self._remnawave.build_spec(
            short_id=short_id,
            telegram_id=user.telegram_id,
            expire_at=expire_at,
            traffic_limit_bytes=traffic_limit_bytes,
            device_limit=device_limit,
            internal_squads=squads,
            external_squad=external_squad,
            description=description,
            tag=tag,
        )
        # Panel-first: create the panel user OUTSIDE any assumption of a local commit.
        panel_user = await self._remnawave.provision(spec)

        subscription = Subscription(
            user_id=user.id,
            remnawave_uuid=panel_user.uuid,
            remnawave_id=panel_user.panel_id,
            short_id=short_id,
            panel_username=spec.username,
            plan_id=plan_id,
            plan_snapshot=snapshot,
            status=SubscriptionStatus.TRIAL if is_trial else SubscriptionStatus.ACTIVE,
            is_trial=is_trial,
            traffic_limit_bytes=traffic_limit_bytes,
            device_limit=device_limit,
            internal_squads=list(spec.internal_squads),
            external_squad=spec.external_squad,
            start_at=dt.datetime.now(dt.UTC),
            expire_at=expire_at,
            subscription_url=panel_user.subscription_url,
        )
        try:
            await uow.subscriptions.add(subscription)
        except Exception:
            await self._remnawave.discard(panel_user.ref)  # the panel user would be orphaned
            raise
        user.current_subscription_id = subscription.id
        return subscription

    async def renew(
        self,
        uow: UnitOfWork,
        subscription: Subscription,
        *,
        days: int,
        telegram_id: int | None = None,
        adopt_plan: Plan | None = None,
        paid: bool = False,
    ) -> Subscription:
        """Extend an existing subscription and push the new expiry to the panel.

        ``telegram_id`` is passed in explicitly (not read from ``subscription.user``) to avoid
        an async lazy-load on the relationship. ``adopt_plan`` tags a plan-less (migrated) sub
        with the purchased plan so it stops looking like a "no plan" row — limits are left as
        they are (extension keeps the user's current setup; a plan switch is a CHANGE).

        ``paid``: the customer paid for this extension (a purchase / autopay). A paid sub is no
        longer a trial — field bug: router trials paid for kept ``is_trial`` and showed as
        «Пробная» / «Пробный период до …», with no change bonus. Gifts (admin «продлить»,
        promo codes, referral days) pass False: extending a trial for free keeps it a trial.
        """
        panel_ref = subscription.panel_ref
        if panel_ref is None:
            raise PurchaseError("cannot renew a subscription with no panel user")
        await self._lock(uow, subscription)
        if telegram_id is not None:
            panel_ref = replace(panel_ref, telegram_id=telegram_id)
        if adopt_plan is not None and subscription.plan_id is None:
            subscription.plan_id = adopt_plan.id
            subscription.plan_snapshot = _plan_snapshot(adopt_plan)
        # The base is the latest of: now, the bot's expiry, the panel's expiry — someone
        # extended in the panel directly (MultiScript) must not lose those days when paying in
        # the bot. A grace window's panel expiry is artificial, so it doesn't count.
        now = dt.datetime.now(dt.UTC)
        panel_expire = (
            None
            if subscription.grace_until is not None
            else await self._confirmed_panel_expiry(subscription, panel_ref)
        )
        base = max(d for d in (now, subscription.expire_at, panel_expire) if d is not None)
        subscription.expire_at = base + dt.timedelta(days=days)
        subscription.status = SubscriptionStatus.ACTIVE
        subscription.grace_until = None  # paying lifts the grace window; full limits are restored
        if paid:
            subscription.is_trial = False
        spec = self._remnawave.build_spec(
            short_id=subscription.short_id,
            telegram_id=telegram_id,
            expire_at=subscription.expire_at,
            traffic_limit_bytes=subscription.traffic_limit_bytes,
            device_limit=subscription.device_limit,
            internal_squads=tuple(subscription.internal_squads or ()),
            external_squad=subscription.external_squad,
        )
        await self._ledger.note(subscription.id, before=panel_expire, target=subscription.expire_at)
        # the panel's expiry is already in the base — no second lookup
        await self._remnawave.apply(panel_ref, spec, allow_shorten=True)
        return subscription

    async def set_expiry(
        self,
        uow: UnitOfWork,
        subscription: Subscription,
        *,
        expire_at: dt.datetime,
        telegram_id: int | None = None,
    ) -> Subscription:
        """Set the subscription's expiry to an ABSOLUTE date (may extend OR shorten) and push it.

        Unlike :meth:`renew` (which only adds days), this lets an admin move the expiry to any
        target date — e.g. from a calendar. A date in the past marks the subscription expired.
        """
        panel_ref = subscription.panel_ref
        if panel_ref is None:
            raise PurchaseError("cannot change a subscription with no panel user")
        if telegram_id is not None:
            panel_ref = replace(panel_ref, telegram_id=telegram_id)
        subscription.expire_at = expire_at
        subscription.status = (
            SubscriptionStatus.ACTIVE
            if expire_at > dt.datetime.now(dt.UTC)
            else SubscriptionStatus.EXPIRED
        )
        if subscription.status is SubscriptionStatus.ACTIVE:
            subscription.grace_until = None  # moving the expiry forward lifts the grace window
        spec = self._remnawave.build_spec(
            short_id=subscription.short_id,
            telegram_id=telegram_id,
            expire_at=subscription.expire_at,
            traffic_limit_bytes=subscription.traffic_limit_bytes,
            device_limit=subscription.device_limit,
            internal_squads=tuple(subscription.internal_squads or ()),
            external_squad=subscription.external_squad,
        )
        # «до даты» from the admin: may move the expiry earlier on purpose
        await self._remnawave.apply(panel_ref, spec, allow_shorten=True)
        return subscription

    async def change(
        self,
        uow: UnitOfWork,
        subscription: Subscription,
        *,
        user: User,
        plan: Plan,
        req: PurchaseRequest,
        carryover_trial: bool = False,
        bonus_days: int = 0,
    ) -> Subscription:
        """Switch the subscription to another plan: same panel user, new period.

        The new expiry is the purchased duration PLUS the value carried over from the old period,
        so the user never loses time on a switch: ``bonus_days`` is a PAID remainder converted to
        days of the new plan (PricingService.change_bonus_days), and a TRIAL remainder is carried
        over whole when ``carryover_trial`` is set. Panel-first like every other write.
        """
        panel_ref = subscription.panel_ref
        if panel_ref is None:
            raise PurchaseError("cannot change a subscription with no panel user")
        if user.telegram_id is not None:
            panel_ref = replace(panel_ref, telegram_id=user.telegram_id)
        await self._lock(uow, subscription)
        # before the new period replaces the bot's date below: compared with that one, the
        # customer's own committed renewals would look like writes the bot never confirmed
        panel_expire = await self._confirmed_panel_expiry(subscription, panel_ref)
        bonus = bonus_days
        if carryover_trial and subscription.is_trial and subscription.expire_at is not None:
            remaining = (subscription.expire_at - dt.datetime.now(dt.UTC)).total_seconds()
            bonus += max(0, math.ceil(remaining / 86400))  # don't lose a partial trial day
        subscription.plan_id = plan.id
        subscription.plan_snapshot = _plan_snapshot(plan)
        subscription.is_trial = False
        subscription.status = SubscriptionStatus.ACTIVE
        subscription.grace_until = None
        subscription.traffic_limit_bytes = (
            req.traffic_limit_bytes
            if req.traffic_limit_bytes is not None
            else (plan.traffic_limit_bytes or 0)
        )
        subscription.device_limit = (
            req.device_limit if req.device_limit is not None else plan.device_limit
        )
        if req.internal_squads:
            subscription.internal_squads = list(req.internal_squads)
        elif plan.internal_squads:
            subscription.internal_squads = list(plan.internal_squads)
        # Carry the new plan's external squad too — otherwise a plan change moving the user to a
        # different exit silently keeps the old one (build_spec reads the sub, not the plan).
        if req.external_squad is not None:
            subscription.external_squad = req.external_squad
        elif plan.external_squad is not None:
            subscription.external_squad = plan.external_squad
        subscription.expire_at = dt.datetime.now(dt.UTC) + dt.timedelta(
            days=req.duration_days + bonus
        )
        spec = self._remnawave.build_spec(
            short_id=subscription.short_id,
            telegram_id=user.telegram_id,
            expire_at=subscription.expire_at,
            traffic_limit_bytes=subscription.traffic_limit_bytes,
            device_limit=subscription.device_limit,
            internal_squads=tuple(subscription.internal_squads or ()),
            external_squad=subscription.external_squad,
        )
        # On a plan CHANGE the new plan's device cap / exit are authoritative: if it grants
        # unlimited devices or has no external squad, the old panel value must be CLEARED, not
        # left in place. create/renew keep the omit-semantics — only CHANGE opts into the clear.
        spec = replace(spec, reset_device_limit=True, reset_external_squad=True)
        await self._push_keeping_panel_expiry(subscription, panel_ref, spec, panel_expire)
        return subscription

    async def push_limits(
        self, uow: UnitOfWork, subscription: Subscription, *, telegram_id: int | None = None
    ) -> Subscription:
        """Push the subscription's current limits to the panel without touching expiry."""
        panel_ref = subscription.panel_ref
        if panel_ref is None:
            raise PurchaseError("subscription has no panel user")
        if telegram_id is not None:
            panel_ref = replace(panel_ref, telegram_id=telegram_id)
        await self._lock(uow, subscription)
        panel_expire = await self._confirmed_panel_expiry(subscription, panel_ref)
        spec = self._remnawave.build_spec(
            short_id=subscription.short_id,
            telegram_id=telegram_id,
            expire_at=subscription.expire_at or dt.datetime.now(dt.UTC),
            traffic_limit_bytes=subscription.traffic_limit_bytes,
            device_limit=subscription.device_limit,
            internal_squads=tuple(subscription.internal_squads or ()),
            external_squad=subscription.external_squad,
        )
        await self._push_keeping_panel_expiry(subscription, panel_ref, spec, panel_expire)
        return subscription

    @staticmethod
    async def _lock(uow: UnitOfWork, subscription: Subscription) -> None:
        """The customer's row lock, then the subscription as it is NOW. A payment settling next
        to us has already written its expiry to the panel but not committed it: without waiting
        for it, its paid days would look like a rolled-back write and be taken away."""
        await uow.flush()  # keep the caller's own changes: refresh() reloads every column
        await uow.users.lock_for_update(subscription.user_id)
        await uow.session.refresh(subscription)

    async def _push_keeping_panel_expiry(
        self,
        subscription: Subscription,
        panel_ref: PanelRef,
        spec: ProvisionSpec,
        current: dt.datetime | None,
    ) -> None:
        """Push ``spec`` without moving the panel's expiry (``current``) back; when the panel's
        is later (extended there directly), the bot's row takes it over too."""
        if current is not None and current > spec.expire_at:
            log.info(
                "panel expiry kept",
                subscription_id=subscription.id,
                bot=spec.expire_at.isoformat(),
                panel=current.isoformat(),
            )
            spec = replace(spec, expire_at=current)
            subscription.expire_at = current
        await self._ledger.note(subscription.id, before=current, target=spec.expire_at)
        await self._remnawave.apply(panel_ref, spec, allow_shorten=True)

    async def _confirmed_panel_expiry(
        self, subscription: Subscription, panel_ref: PanelRef
    ) -> dt.datetime | None:
        return await self.confirmed_expiry(
            subscription, await self._remnawave.panel_expiry(panel_ref)
        )

    async def confirmed_expiry(
        self, subscription: Subscription, panel_expiry: dt.datetime | None
    ) -> dt.datetime | None:
        """The panel's expiry without a renewal of ours whose DB transaction was rolled back
        (see :mod:`panel_ledger`)."""
        return await self._ledger.confirmed(
            subscription.id, bot=subscription.expire_at, panel=panel_expiry
        )

    async def enter_grace(
        self,
        uow: UnitOfWork,
        subscription: Subscription,
        *,
        days: int,
        traffic_gb: int,
        telegram_id: int | None = None,
    ) -> Subscription:
        """Put a just-expired PAID sub into the grace window (panel-first).

        On the panel: short expiry (now + ``days``), a small traffic cap and a used-counter reset
        so the allowance is actually usable, and enabled (expiry may have disabled it). The row's
        authoritative paid limits are deliberately NOT changed — a later renew restores full
        traffic/expiry for free. ``grace_until`` marks the window; ``grace_started_at`` gates the
        cooldown.
        """
        panel_ref = subscription.panel_ref
        if panel_ref is None:
            raise PurchaseError("cannot grace a subscription with no panel user")
        if telegram_id is not None:
            panel_ref = replace(panel_ref, telegram_id=telegram_id)
        now = dt.datetime.now(dt.UTC)
        grace_until = now + dt.timedelta(days=days)
        spec = self._remnawave.build_spec(
            short_id=subscription.short_id,
            telegram_id=telegram_id,
            expire_at=grace_until,
            traffic_limit_bytes=max(0, traffic_gb) * _GIB,  # 0 -> unlimited
            device_limit=subscription.device_limit,
            internal_squads=tuple(subscription.internal_squads or ()),
            external_squad=subscription.external_squad,
        )
        # the grace window's expiry is short on purpose
        await self._remnawave.apply(panel_ref, spec, allow_shorten=True)
        await self._remnawave.reset_traffic(panel_ref)
        await self._remnawave.enable(panel_ref)
        subscription.status = SubscriptionStatus.LIMITED
        subscription.grace_until = grace_until
        subscription.grace_started_at = now
        return subscription

    async def end_grace(self, uow: UnitOfWork, subscription: Subscription) -> Subscription:
        """Close a lapsed grace window: disable on the panel and mark EXPIRED locally.

        ``grace_started_at`` is kept so the cooldown still applies to any future expiry.
        """
        subscription.grace_until = None
        subscription.status = SubscriptionStatus.EXPIRED
        panel_ref = subscription.panel_ref
        if panel_ref is not None:
            await self._remnawave.disable(panel_ref)
        return subscription

    @staticmethod
    def apply_purchase_discount_reset(user: User, purchase_type: PurchaseType) -> None:
        """One-shot ``purchase_discount`` is consumed on ANY paid purchase (gotcha #14) —
        including a traffic top-up, whose price is also reduced by it (#9)."""
        if purchase_type in (
            PurchaseType.NEW,
            PurchaseType.RENEW,
            PurchaseType.CHANGE,
            PurchaseType.TRAFFIC_TOPUP,
        ):
            user.purchase_discount_pct = 0
