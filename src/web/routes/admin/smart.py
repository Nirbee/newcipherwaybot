"""Admin: smart renewal reminder, win-back funnel + RF holiday promo calendar (screen 08)."""

from __future__ import annotations

import datetime as dt
import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator

from src.application.services.holiday import (
    DEFAULT_TEXTS,
    MAX_DURATION_DAYS,
    MAX_REWARD,
    message_text,
    msk_date,
    paid_count,
    window_start,
)
from src.core.constants import MAX_DISCOUNT_PERCENT
from src.core.enums import Currency, HolidayRewardType, PlanCategory
from src.infrastructure.database.models.holiday import Holiday
from src.infrastructure.database.models.winback_step import WinbackStep
from src.infrastructure.di import AppContainer
from src.web.deps import get_container
from src.web.routes.admin._common import OkOut, audit
from src.web.routes.admin.deps import AdminIdentity, require_admin

router = APIRouter()

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_DAYS_RE = re.compile(r"^\d{1,2}(,\s*\d{1,2})*$")

# Seeded on first read: RF holiday calendar (admins toggle/edit afterwards).
_DEFAULT_HOLIDAYS: tuple[tuple[int, int, str], ...] = (
    (1, 1, "Новый год"),
    (1, 7, "Рождество"),
    (2, 23, "23 февраля"),
    (3, 8, "8 марта"),
    (5, 1, "1 мая"),
    (5, 9, "День Победы"),
    (6, 12, "День России"),
    (9, 1, "1 сентября"),
    (11, 4, "День народного единства"),
    (11, 27, "Чёрная пятница"),
    (12, 31, "Новогодняя ночь"),
)


@router.get("/smart-reminder")
async def get_reminder(container: AppContainer = Depends(get_container)) -> dict[str, Any]:
    async with container.uow() as uow:
        r = await uow.smart_reminder.get_or_create()
        await uow.commit()
    return {
        "enabled": r.enabled,
        "days_before": r.days_before,
        "send_time": r.send_time,
        "text": r.text,
        "button_enabled": r.button_enabled,
    }


class ReminderPatch(BaseModel):
    enabled: bool | None = None
    days_before: str | None = Field(None, max_length=32)
    send_time: str | None = Field(None, max_length=5)
    text: str | None = Field(None, min_length=1, max_length=4096)
    button_enabled: bool | None = None

    @field_validator("send_time")
    @classmethod
    def _time(cls, v: str | None) -> str | None:
        if v is not None and not _TIME_RE.match(v):
            raise ValueError("send_time must be HH:MM")
        return v

    @field_validator("days_before")
    @classmethod
    def _days(cls, v: str | None) -> str | None:
        if v is not None and not _DAYS_RE.match(v.strip()):
            raise ValueError('days_before must be a CSV of day numbers, e.g. "3,1"')
        return v


@router.patch("/smart-reminder")
async def patch_reminder(
    body: ReminderPatch,
    identity: AdminIdentity = Depends(require_admin),
    container: AppContainer = Depends(get_container),
) -> OkOut:
    data = body.model_dump(exclude_unset=True)
    if not data:
        raise HTTPException(400, "no changes")
    async with container.uow() as uow:
        r = await uow.smart_reminder.get_or_create()
        for k, v in data.items():
            setattr(r, k, v)
        await audit(uow, identity, "smart_reminder.patch", None, **data)
        await uow.commit()
    return OkOut()


def _winback_row(s: WinbackStep) -> dict[str, Any]:
    return {
        "id": s.id,
        "offset_days": s.offset_days,
        "text": s.text,
        "discount_pct": s.discount_pct,
        "send_time": s.send_time,
        "enabled": s.enabled,
    }


@router.get("/winback")
async def list_winback(container: AppContainer = Depends(get_container)) -> dict[str, Any]:
    async with container.uow() as uow:
        rows = await uow.winback_steps.ordered()
        return {"items": [_winback_row(s) for s in rows]}


class WinbackCreate(BaseModel):
    offset_days: int = Field(ge=1, le=365)
    text: str = Field(min_length=1, max_length=4096)
    discount_pct: int = Field(0, ge=0, le=MAX_DISCOUNT_PERCENT)
    send_time: str = "12:00"
    enabled: bool = True

    @field_validator("send_time")
    @classmethod
    def _time(cls, v: str) -> str:
        if not _TIME_RE.match(v):
            raise ValueError("send_time must be HH:MM")
        return v


@router.post("/winback")
async def create_winback(
    body: WinbackCreate,
    identity: AdminIdentity = Depends(require_admin),
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    async with container.uow() as uow:
        if await uow.winback_steps.find_one(offset_days=body.offset_days) is not None:
            raise HTTPException(409, f"step for day {body.offset_days} already exists")
        step = await uow.winback_steps.add(WinbackStep(**body.model_dump()))
        await audit(uow, identity, "winback.create", f"winback:{step.id}", **body.model_dump())
        await uow.commit()
        return _winback_row(step)


class WinbackPatch(BaseModel):
    offset_days: int | None = Field(None, ge=1, le=365)
    text: str | None = Field(None, min_length=1, max_length=4096)
    discount_pct: int | None = Field(None, ge=0, le=MAX_DISCOUNT_PERCENT)
    send_time: str | None = Field(None, max_length=5)
    enabled: bool | None = None

    @field_validator("send_time")
    @classmethod
    def _time(cls, v: str | None) -> str | None:
        if v is not None and not _TIME_RE.match(v):
            raise ValueError("send_time must be HH:MM")
        return v


@router.patch("/winback/{step_id}")
async def patch_winback(
    step_id: int,
    body: WinbackPatch,
    identity: AdminIdentity = Depends(require_admin),
    container: AppContainer = Depends(get_container),
) -> OkOut:
    data = body.model_dump(exclude_unset=True)
    if not data:
        raise HTTPException(400, "no changes")
    async with container.uow() as uow:
        step = await uow.winback_steps.get(step_id)
        if step is None:
            raise HTTPException(404, "winback step not found")
        offset = data.get("offset_days")
        if offset is not None and offset != step.offset_days:
            dup = await uow.winback_steps.find_one(offset_days=offset)
            if dup is not None:
                raise HTTPException(409, f"step for day {offset} already exists")
        for k, v in data.items():
            setattr(step, k, v)
        await audit(uow, identity, "winback.patch", f"winback:{step.id}", **data)
        await uow.commit()
    return OkOut()


@router.delete("/winback/{step_id}")
async def delete_winback(
    step_id: int,
    identity: AdminIdentity = Depends(require_admin),
    container: AppContainer = Depends(get_container),
) -> OkOut:
    async with container.uow() as uow:
        step = await uow.winback_steps.get(step_id)
        if step is None:
            raise HTTPException(404, "winback step not found")
        await uow.winback_steps.delete(step)
        await audit(uow, identity, "winback.delete", f"winback:{step_id}")
        await uow.commit()
    return OkOut()


def _holiday_row(h: Holiday, paid: dict[tuple[int, int], int]) -> dict[str, Any]:
    today = msk_date()
    live_since = window_start(h, today)
    # the window the texts are about: the one that is on, else the next one
    start = live_since
    for year in range(today.year, today.year + 9):  # 9 years always hold a 29 February
        if start is not None:
            break
        try:
            candidate = dt.date(year, h.month, h.day)
        except ValueError:
            continue
        start = candidate if candidate >= today else None
    return {
        "id": h.id,
        "date": f"{h.day:02d}.{h.month:02d}",
        "name": h.name,
        "enabled": h.enabled,
        "reward_type": h.reward_type.value,
        "value": h.value,
        "send_time": h.send_time,
        "duration_days": h.duration_days,
        "text": h.text,
        "default_text": DEFAULT_TEXTS[h.reward_type],
        "preview": message_text(h, start or today),
        "live": h.enabled and h.value > 0 and live_since is not None,
        "results": {
            year: {"sent": (h.results.get(year) or {}).get("sent", 0), "conv": conv}
            for year in sorted({*h.results, *(str(y) for i, y in paid if i == h.id)})
            for conv in (paid.get((h.id, int(year)), 0),)
        },
    }


@router.get("/holidays")
async def list_holidays(container: AppContainer = Depends(get_container)) -> dict[str, Any]:
    async with container.uow() as uow:
        rows = list(await uow.holidays.ordered())
        if not rows:
            for month, day, name in _DEFAULT_HOLIDAYS:
                await uow.holidays.add(Holiday(month=month, day=day, name=name))
            await uow.commit()
            rows = list(await uow.holidays.ordered())
        paid = await paid_count(uow)
    return {"items": [_holiday_row(h, paid) for h in rows]}


class HolidayPatch(BaseModel):
    enabled: bool | None = None
    reward_type: HolidayRewardType | None = None
    value: int | None = Field(None, ge=0)
    send_time: str | None = Field(None, max_length=5)
    duration_days: int | None = Field(None, ge=1, le=MAX_DURATION_DAYS)
    text: str | None = Field(None, max_length=1000)  # empty / null -> the default text

    @field_validator("send_time")
    @classmethod
    def _time(cls, v: str | None) -> str | None:
        if v is not None and not _TIME_RE.match(v):
            raise ValueError("send_time must be HH:MM")
        return v


@router.patch("/holidays/{holiday_id}")
async def patch_holiday(
    holiday_id: int,
    body: HolidayPatch,
    identity: AdminIdentity = Depends(require_admin),
    container: AppContainer = Depends(get_container),
) -> OkOut:
    data = {
        k: v for k, v in body.model_dump(exclude_unset=True).items() if v is not None or k == "text"
    }
    if "text" in data:
        data["text"] = (data["text"] or "").strip() or None
    async with container.uow() as uow:
        h = await uow.holidays.get(holiday_id)
        if h is None:
            raise HTTPException(404, "holiday not found")
        for k, v in data.items():
            setattr(h, k, v)
        limit = MAX_REWARD[h.reward_type]
        if h.value > limit:
            shown = f"{limit // 100} ₽" if h.reward_type is HolidayRewardType.BALANCE else limit
            raise HTTPException(400, f"слишком большой подарок — максимум {shown}")
        if h.enabled and h.value <= 0:
            raise HTTPException(400, "сначала укажите размер подарка, потом включайте акцию")
        if h.enabled and h.reward_type is HolidayRewardType.BALANCE:
            # a gift as big as the purchase = free VPN for every new account
            prices = [
                price.price_minor
                for plan in await uow.plans.list_with_durations()
                if plan.is_active and plan.category is not PlanCategory.PREMIUM
                for duration in plan.durations
                for price in duration.prices
                if price.currency is Currency.RUB and price.price_minor > 0
            ]
            if prices and h.value >= min(prices):
                raise HTTPException(
                    400,
                    "подарок на баланс должен быть меньше самой дешёвой покупки — "
                    f"{min(prices) / 100:g} ₽",
                )
        await audit(
            uow,
            identity,
            "holiday.patch",
            f"holiday:{h.name}",
            **{k: (v.value if isinstance(v, HolidayRewardType) else v) for k, v in data.items()},
        )
        await uow.commit()
    return OkOut()
