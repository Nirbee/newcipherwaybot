"""Which panel expiries the bot wrote, so a write whose DB transaction was rolled back is
recognised and not paid out twice.

A renewal is panel-first: the new expiry goes to the panel, then the bot's DB commits. If that
commit never happens (deadlock, lost connection, a panel timeout after the panel had already
applied the write), the panel is a period ahead of the bot. A renewal counts from the LATEST of
the two dates — an owner may have extended the customer in the panel directly — so the retry
used to add the period a second time.

Every expiry write is therefore noted first as a step «before -> target». When the panel is
ahead of the bot and its date is a target of ours, the bot never committed that write: the date
before it is the real one. One transaction may write twice (a purchase, then the referral days),
so the steps are followed back until the bot's own date or a date we did not write.

Redis, not the DB: the note has to outlive the rollback. Without Redis everything works as it
did before (best effort, logged).
"""

from __future__ import annotations

import datetime as dt
import json
from typing import TYPE_CHECKING

from src.core.logging import get_logger

if TYPE_CHECKING:
    from redis.asyncio import Redis

log = get_logger(__name__)

_KEY = "panel:expiry_steps:{}"
# Longer than any automatic retry (the reconciler looks 24h back). Afterwards an expiry that was
# never confirmed counts as the customer's: the hourly panel pull takes it over.
_TTL = dt.timedelta(days=3)
# Every retry of a payment may add a step, and the one that did reach the panel can be the first:
# more than the retries of an outage lasting hours.
_MAX_STEPS = 500
_TOLERANCE = dt.timedelta(seconds=1)  # the panel stores milliseconds

_Step = tuple[dt.datetime | None, dt.datetime]


class PanelExpiryLedger:
    def __init__(self, redis: Redis | None = None) -> None:
        self._redis = redis

    async def note(
        self, subscription_id: int, *, before: dt.datetime | None, target: dt.datetime
    ) -> None:
        """Call BEFORE the panel write (it may be applied even when the call times out)."""
        if self._redis is None:
            return
        try:
            steps = [*await self._steps(subscription_id), (before, target)][-_MAX_STEPS:]
            await self._redis.set(
                _KEY.format(subscription_id),
                json.dumps([[b.isoformat() if b else None, t.isoformat()] for b, t in steps]),
                ex=int(_TTL.total_seconds()),
            )
        except Exception as exc:  # the renewal matters more than the note
            log.warning("panel expiry not noted", subscription_id=subscription_id, error=str(exc))

    async def confirmed(
        self, subscription_id: int, *, bot: dt.datetime | None, panel: dt.datetime | None
    ) -> dt.datetime | None:
        """``panel`` without the bot's own writes that were never committed (None: unknown)."""
        if self._redis is None or panel is None or (bot is not None and panel <= bot + _TOLERANCE):
            return panel
        try:
            steps = await self._steps(subscription_id)
        except Exception as exc:
            log.warning(
                "panel expiry steps unread", subscription_id=subscription_id, error=str(exc)
            )
            return panel
        value: dt.datetime | None = panel
        while value is not None and (bot is None or value > bot + _TOLERANCE):
            step = next((s for s in reversed(steps) if abs(s[1] - value) <= _TOLERANCE), None)
            if step is None or (step[0] is not None and step[0] >= value):
                break
            value = step[0]
        if value != panel:
            log.warning(
                "panel expiry was never committed by the bot",
                subscription_id=subscription_id,
                panel=panel.isoformat(),
                confirmed=value.isoformat() if value else None,
            )
        return value

    async def _steps(self, subscription_id: int) -> list[_Step]:
        assert self._redis is not None
        raw = await self._redis.get(_KEY.format(subscription_id))
        return [
            (dt.datetime.fromisoformat(b) if b else None, dt.datetime.fromisoformat(t))
            for b, t in (json.loads(raw) if raw else [])
        ]
