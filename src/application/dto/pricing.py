"""Pricing / purchase request DTOs."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from src.core.enums import Currency, HolidayRewardType, PurchaseType
from src.core.money import Money

if TYPE_CHECKING:
    from src.application.services.holiday import HolidayOffer


@dataclass(frozen=True, slots=True)
class PurchaseRequest:
    """A user's intent to buy/renew/change a subscription."""

    user_id: int
    plan_id: int
    duration_days: int
    currency: Currency
    internal_squads: tuple[str, ...] = ()
    external_squad: str | None = None
    purchase_type: PurchaseType = PurchaseType.NEW
    promocode: str | None = None
    subscription_id: int | None = None  # for RENEW / CHANGE
    # Act on exactly ``subscription_id`` (not the account's current subscription) — kept on the
    # transaction so fulfilment re-resolves RENEW/CHANGE against the SAME subscription. The
    # Windows app pays for the one subscription its link token proves.
    pin_subscription: bool = False
    # Constructor mode (SALES_MODE=constructor): the price comes from these rows instead
    # of plan_durations/plan_prices; plan_id points at the hidden service plan.
    constructor_period_id: int | None = None
    traffic_pack_id: int | None = None
    # Provisioning overrides (constructor packs); None -> take the value from the plan.
    traffic_limit_bytes: int | None = None
    device_limit: int | None = None


@dataclass(frozen=True, slots=True)
class PriceQuote:
    """The computed price for a :class:`PurchaseRequest`."""

    base: Money
    discount_pct: int
    final: Money
    components: dict[str, int] = field(default_factory=dict)  # component -> minor units
    sale_campaign_id: int | None = None  # limited-quota sale applied (consumed at fulfilment)
    # Promo-calendar offers this purchase gets (frozen on the transaction, given at fulfilment).
    # the customer's one-shot discount (promo code, win-back) counted in ``discount_pct``
    one_shot_pct: int = 0
    holidays: tuple[HolidayOffer, ...] = ()

    @property
    def gift_days(self) -> int:
        """Days the promo calendar adds on top of the paid period."""
        return sum(o.value for o in self.holidays if o.reward_type is HolidayRewardType.DAYS)

    @property
    def gift_balance_minor(self) -> int:
        return sum(o.value for o in self.holidays if o.reward_type is HolidayRewardType.BALANCE)

    @property
    def is_free(self) -> bool:
        """A 100%-discount / zero price routes through the free path (skips the gateway)."""
        return self.final.is_zero
