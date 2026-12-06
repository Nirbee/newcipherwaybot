"""Concrete Remnawave HTTP client (httpx) implementing the RemnawaveClient protocol.

Retries transient failures with jittered backoff; raises hard on auth errors. Endpoint paths
and JSON field names are centralized in ``_PATHS`` / ``_PATHS_V3`` / the mappers below —
align them to your panel version if the smoke test reports a mismatch (docs/context/01).

Dual-contract: Remnawave 3.0 replaced the user uuid with a numeric id, renamed ip-control
to connections and dropped the by-telegram-id route. The client probes the panel version
once (``/api/system/metadata``) and routes every user-scoped call through the matching
contract, so the rest of the app never learns which panel generation it talks to.
"""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import json
import random
import uuid
from typing import Any

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import x25519

from src.application.dto.panel import (
    PanelDevice,
    PanelHost,
    PanelNode,
    PanelRef,
    PanelSquad,
    PanelUser,
    PanelUserRef,
    PanelVersion,
    ProvisionSpec,
)
from src.core.constants import (
    MIN_REMNAWAVE_VERSION,
    PANEL_RETRY_ATTEMPTS,
    PANEL_RETRY_BASE_DELAY,
    PANEL_USERNAME_MAX,
    PANEL_USERNAME_PREFIX,
)
from src.core.exceptions import (
    RemnawaveAuthError,
    RemnawaveError,
    RemnawaveNotFoundError,
    RemnawaveTransientError,
)
from src.core.logging import get_logger
from src.infrastructure.remnawave.connection import ConnectionProfile

log = get_logger(__name__)

_PATHS = {
    "health": "/api/system/health",
    "metadata": "/api/system/metadata",
    "stats": "/api/system/stats",
    "users": "/api/users",
    "user": "/api/users/{uuid}",
    "user_by_tg": "/api/users/by-telegram-id/{telegram_id}",
    "user_by_short_uuid": "/api/users/by-short-uuid/{short_uuid}",
    "user_actions": "/api/users/{uuid}/actions/{action}",
    "internal_squads": "/api/internal-squads",
    "nodes": "/api/nodes",
    "hosts": "/api/hosts",
    "subpage_configs": "/api/subscription-page-configs",
    "subpage_config": "/api/subscription-page-configs/{uuid}",
    "sub_templates": "/api/subscription-templates",
    "sub_template": "/api/subscription-templates/{uuid}",
}

# The panel's built-in subscription-page config («Default», not deletable): what the page
# shows every user whose external squad doesn't pin another config.
_DEFAULT_SUBPAGE_CONFIG_UUID = "00000000-0000-0000-0000-000000000000"

# Remnawave >=3.0: users are addressed by their numeric id; ip-control became connections.
_PATHS_V3 = {
    "user": "/api/users/{id}",
    "user_actions": "/api/users/{id}/actions/{action}",
    "resolve": "/api/users/resolve",
    "users_stream": "/api/users/stream",
    "hwid_devices": "/api/hwid/devices/{id}",
    "connections_by_node": "/api/connections/by-node/{key}",
    "connections_drop": "/api/connections/drop",
}


def _unwrap(data: Any) -> Any:
    """Remnawave wraps payloads in ``{"response": ...}``; tolerate both shapes."""
    if isinstance(data, dict) and "response" in data:
        return data["response"]
    return data


def _view_position(item: dict[str, Any]) -> int:
    try:
        return int(item.get("viewPosition") or 0)
    except (TypeError, ValueError):
        return 0


def _as_ref(ref: PanelRef) -> PanelUserRef:
    """Normalize the accepted union: a bare uuid is a plain 2.x address."""
    if isinstance(ref, PanelUserRef):
        return ref
    return PanelUserRef(uuid=ref)


def _parse_dt(value: Any) -> dt.datetime | None:
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _used_bytes(data: dict[str, Any]) -> int:
    """Read used traffic. Modern panels ship ``userTraffic`` as an OBJECT with
    ``usedTrafficBytes`` inside (numbers may arrive as JSON strings); older ones send it
    as a plain number; the oldest spell it ``trafficUsedBytes``/``usedTrafficBytes``
    at the top level. Missing the object keys here zeroed the counter on fresh panels —
    and the screen refresh then pinned the DB value at 0 over the webhook-written one."""
    value: Any = data.get("userTraffic")
    if isinstance(value, dict):
        value = (
            value.get("usedTrafficBytes")
            or value.get("total")
            or value.get("used")
            or value.get("usedBytes")
        )
    if not value:
        value = data.get("trafficUsedBytes") or data.get("usedTrafficBytes") or 0
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _numeric_id(value: Any) -> int | None:
    """The 3.0 numeric user id; tolerate numbers shipped as JSON strings."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _squad_uuids(raw: Any) -> tuple[str, ...]:
    """activeInternalSquads: 2.x ships uuid strings, 3.0 ships {uuid, name} objects."""
    out: list[str] = []
    for item in raw or []:
        value = item.get("uuid") if isinstance(item, dict) else item
        if value:
            out.append(str(value))
    return tuple(out)


def _connection_meta(data: dict[str, Any]) -> dict[str, Any]:
    """When the user was online, first connected and through which node. Panels keep these in
    the ``userTraffic`` object (``onlineAt``, ``firstConnectedAt``, ``lastConnectedNodeUuid``);
    older builds had them top-level, some name the node inline (``lastConnectedNode`` with
    ``nodeName``/``countryCode``). Every field is optional — absent means «unknown»."""
    traffic = data.get("userTraffic")
    src = traffic if isinstance(traffic, dict) else {}

    def pick(key: str) -> Any:
        return src.get(key) if src.get(key) is not None else data.get(key)

    node = pick("lastConnectedNode")
    node = node if isinstance(node, dict) else {}
    node_uuid = pick("lastConnectedNodeUuid") or node.get("uuid") or node.get("nodeUuid")
    return {
        "online_at": _parse_dt(pick("onlineAt")),
        "first_connected_at": _parse_dt(pick("firstConnectedAt")),
        "last_node_uuid": str(node_uuid) if node_uuid else None,
        "last_node_name": (str(node["nodeName"]) if node.get("nodeName") else None),
        "last_node_country": (str(node["countryCode"]) if node.get("countryCode") else None),
    }


def _to_panel_user(data: dict[str, Any]) -> PanelUser:
    # Field names verified against a live panel (see docs/context/01): shortUuid,
    # externalSquadUuid, userTraffic — with legacy fallbacks kept for older versions.
    # 3.0 payloads carry a numeric `id` and NO uuid; one of the two must be present.
    raw_uuid = data.get("uuid")
    panel_id = _numeric_id(data.get("id"))
    if raw_uuid is None and panel_id is None:
        raise ValueError("panel user payload carries neither uuid nor numeric id")
    return PanelUser(
        uuid=uuid.UUID(str(raw_uuid)) if raw_uuid is not None else None,
        short_id=str(data.get("shortUuid") or data.get("shortId") or ""),
        username=str(data.get("username") or ""),
        is_enabled=str(data.get("status", "ACTIVE")).upper() == "ACTIVE",
        expire_at=_parse_dt(data.get("expireAt") or data.get("expire_at")),
        traffic_limit_bytes=int(data.get("trafficLimitBytes") or 0),
        traffic_used_bytes=_used_bytes(data),
        device_limit=data.get("hwidDeviceLimit"),
        subscription_url=data.get("subscriptionUrl") or data.get("subscription_url"),
        telegram_id=data.get("telegramId"),
        internal_squads=_squad_uuids(data.get("activeInternalSquads")),
        external_squad=data.get("externalSquadUuid") or data.get("activeExternalSquad"),
        tag=data.get("tag"),
        panel_id=panel_id,
        vless_uuid=data.get("vlessUuid"),
        status=str(data.get("status") or "").upper() or None,
        description=data.get("description"),
        created_at=_parse_dt(data.get("createdAt")),
        **_connection_meta(data),
    )


def _v3_expire_at(expire_at: dt.datetime) -> str:
    """3.0 rejects a PATCH with expireAt in the past (400). The closest legal intent
    for an admin-driven "expire it now" is near-now: clamp to +2 minutes so the panel
    accepts the write and expires the user almost immediately."""
    now = dt.datetime.now(dt.UTC)
    if expire_at.astimezone(dt.UTC) <= now:
        return (now + dt.timedelta(minutes=2)).isoformat()
    return expire_at.astimezone(dt.UTC).isoformat()


def _spec_payload(spec: ProvisionSpec) -> dict[str, Any]:
    # Create/update INPUT field names. Read-side names are panel-verified; the write side
    # still needs confirmation on a test panel (do not test writes on production).
    payload: dict[str, Any] = {
        "username": spec.username,
        "expireAt": spec.expire_at.astimezone(dt.UTC).isoformat(),
        "trafficLimitBytes": spec.traffic_limit_bytes,
    }
    # Send squad membership ONLY when we actually have one. An empty list REPLACES the
    # panel set with none (kicking the user off every server) — fatal on update/resync for
    # migrated subs whose local squad list is empty while the adopted panel user has real
    # squads. Empty ⇒ omit ⇒ "leave alone" (same rule as device_limit/external_squad below).
    if spec.internal_squads:
        payload["activeInternalSquads"] = list(spec.internal_squads)
    if spec.telegram_id is not None:
        payload["telegramId"] = spec.telegram_id
    # device_limit / external_squad follow the same omit ⇒ "leave alone" rule as squads,
    # EXCEPT on a plan CHANGE: the reset_* flags let the new plan actively clear a stale
    # cap/exit that the old plan set (unlimited devices ⇒ 0, no exit ⇒ null). Without them a
    # None/falsy value is omitted and the panel keeps the old value (create/renew rely on that).
    if spec.device_limit is not None:
        payload["hwidDeviceLimit"] = spec.device_limit
    elif spec.reset_device_limit:
        payload["hwidDeviceLimit"] = 0  # Remnawave: 0 == unlimited devices
    if spec.external_squad:
        payload["externalSquadUuid"] = spec.external_squad
    elif spec.reset_external_squad:
        payload["externalSquadUuid"] = None
    if spec.description:
        payload["description"] = spec.description
    if spec.tag:
        payload["tag"] = spec.tag
    # Caller-supplied passthrough fields (e.g. vlessUuid/shortUuid/status on import).
    payload.update(spec.extra)
    if spec.only is not None:
        payload = {k: v for k, v in payload.items() if k in spec.only}
    return payload


def _derive_reality_public_key(private_key_b64: Any) -> str | None:
    """Reality's client outbound needs the PUBLIC key; the panel only ever stores the
    inbound's PRIVATE key (correctly — the server must keep it secret, and no Remnawave
    version exposes a derived public key via the API). X25519's public key is a deterministic
    function of the private key, so it's derived locally instead of being fetched."""
    if not private_key_b64 or not isinstance(private_key_b64, str):
        return None
    try:
        padded = private_key_b64 + "=" * (-len(private_key_b64) % 4)
        raw = base64.urlsafe_b64decode(padded)
        private_key = x25519.X25519PrivateKey.from_private_bytes(raw)
        public_bytes = private_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
        )
        return base64.urlsafe_b64encode(public_bytes).rstrip(b"=").decode("ascii")
    except (ValueError, TypeError):
        return None


def _to_panel_host(
    host: dict[str, Any], inbound: dict[str, Any], squad_uuids: tuple[str, ...]
) -> PanelHost:
    """``host`` is one /api/hosts record; ``inbound`` is the matching record from an internal
    squad's ``inbounds`` list (see ``RemnawaveHttpClient.get_hosts``) — same shape as
    /api/config-profiles' flattened ``inbounds``, keyed by ``host["inbound"]["configProfileInboundUuid"]``.
    """
    raw = inbound.get("rawInbound") or {}
    stream = raw.get("streamSettings") or {}
    reality = stream.get("realitySettings") or {}
    xhttp = stream.get("xhttpSettings") or {}
    grpc = stream.get("grpcSettings") or {}
    short_ids = [s for s in (reality.get("shortIds") or []) if isinstance(s, str)]
    server_names = [s for s in (reality.get("serverNames") or []) if isinstance(s, str)]
    return PanelHost(
        uuid=str(host.get("uuid") or ""),
        remark=str(host.get("remark") or ""),
        address=str(host.get("address") or ""),
        port=int(host.get("port") or 0),
        protocol=str(inbound.get("type") or raw.get("protocol") or ""),
        network=str(inbound.get("network") or stream.get("network") or ""),
        security=str(inbound.get("security") or stream.get("security") or ""),
        sni=host.get("sni") or (server_names[0] if server_names else None),
        fingerprint=host.get("fingerprint") or None,
        public_key=_derive_reality_public_key(reality.get("privateKey")),
        short_id=short_ids[0] if short_ids else "",
        path=host.get("path") or xhttp.get("path") or None,
        xhttp_mode=xhttp.get("mode") or None,
        service_name=grpc.get("serviceName") or None,
        is_disabled=bool(host.get("isDisabled")),
        squad_uuids=squad_uuids,
        tag=str(host["tag"]) if host.get("tag") else None,
    )


class RemnawaveHttpClient:
    """Async httpx client. Construct via :meth:`from_profile` (or DI)."""

    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http
        # API generation: 2 or 3, probed lazily from the panel version. None = not yet known.
        self._mode: int | None = None
        self._mode_lock = asyncio.Lock()
        # short_id -> numeric 3.0 user id, filled by resolve calls for pre-3.0 subscriptions.
        self._id_cache: dict[str, int] = {}

    @classmethod
    def from_profile(
        cls, profile: ConnectionProfile, *, timeout: float = 15.0
    ) -> RemnawaveHttpClient:
        client = httpx.AsyncClient(
            base_url=profile.base_url,
            headers=profile.headers,
            cookies=profile.cookies,
            verify=profile.verify,
            timeout=timeout,
        )
        return cls(client)

    async def aclose(self) -> None:
        await self._http.aclose()

    # --- low-level request with retry -------------------------------------
    async def _request(
        self, method: str, path: str, *, log_path: str | None = None, **kwargs: Any
    ) -> Any:
        # ``log_path``: what to write to the logs instead of ``path`` when the path itself
        # carries a credential (the 2.x by-short-uuid lookup embeds the subscription token).
        last_exc: Exception | None = None
        shown = log_path or path
        for attempt in range(1, PANEL_RETRY_ATTEMPTS + 1):
            try:
                resp = await self._http.request(method, path, **kwargs)
            except httpx.TransportError as exc:  # timeouts, connection errors
                last_exc = RemnawaveTransientError(str(exc))
            else:
                if resp.status_code in (401, 403):
                    log.warning(
                        "panel rejected credentials",
                        method=method,
                        path=shown,
                        status=resp.status_code,
                        body=resp.text[:300],
                    )
                    raise RemnawaveAuthError(f"panel rejected credentials ({resp.status_code})")
                if resp.status_code >= 500:
                    # Also logged+captured (not just a bare status) — a 500 while WRITING
                    # (create/update user) usually means the panel's own handler rejected our
                    # payload shape and the body carries the real reason, e.g. a stack trace or
                    # validation message naming the offending field.
                    log.warning(
                        "panel request failed",
                        method=method,
                        path=shown,
                        status=resp.status_code,
                        body=resp.text[:500],
                        attempt=attempt,
                    )
                    last_exc = RemnawaveTransientError(
                        f"panel {resp.status_code}: {resp.text[:200]}"
                    )
                elif resp.status_code >= 400:
                    # Logged here (not just raised) because callers wrap this into a generic
                    # "panel returned an error" message for the admin UI — the raw status/body
                    # (the actual field-name/route mismatch, if any) would otherwise be lost.
                    log.warning(
                        "panel request rejected",
                        method=method,
                        path=shown,
                        status=resp.status_code,
                        body=resp.text[:300],
                    )
                    error = RemnawaveNotFoundError if resp.status_code == 404 else RemnawaveError
                    raise error(f"panel {resp.status_code}: {resp.text[:200]}")
                else:
                    return _unwrap(resp.json()) if resp.content else None
            # backoff before retrying a transient failure
            if attempt < PANEL_RETRY_ATTEMPTS:
                delay = PANEL_RETRY_BASE_DELAY * (2 ** (attempt - 1))
                await asyncio.sleep(delay + random.uniform(0, delay / 2))
        raise last_exc or RemnawaveTransientError("panel request failed")

    # --- protocol methods -------------------------------------------------
    async def get_version(self) -> PanelVersion:
        # /api/system/metadata reports the version on every 2.8+ AND 3.x backend, while
        # /health stopped carrying it (3.0 health is runtime metrics only). Probe metadata
        # first; fall back to health for panels that predate the metadata route.
        raw = ""
        try:
            data = await self._request("GET", _PATHS["metadata"])
            if isinstance(data, dict):
                raw = str(data.get("version") or "")
        except RemnawaveAuthError:
            raise  # bad credentials — never mask this as "no version"
        except RemnawaveError:
            pass
        if not raw:
            data = await self._request("GET", _PATHS["health"])
            if isinstance(data, dict):
                raw = str(data.get("version") or data.get("appVersion") or "")
        parts = [int(p) for p in raw.split(".")[:3] if p.isdigit()]
        known = bool(parts)  # did we actually read a version string?
        while len(parts) < 3:
            parts.append(0)
        major, minor, patch = parts[0], parts[1], parts[2]
        caps: set[str] = set()
        # Capability-probe, not a pin: only assume the legacy behaviour when the panel
        # *told us* it's old. Newer backends (v2) don't expose a version here — an
        # unreadable version must NOT be treated as pre-2.8 (that added happ_encrypt,
        # which 2.x rejects). Unknown → assume modern.
        if known and (major, minor, patch) < MIN_REMNAWAVE_VERSION:
            caps.add("happ_encrypt")  # removed in 2.8.0
        if major >= 3:
            # 3.0 replaced the REST contract: numeric user ids instead of uuids,
            # ip-control renamed to connections, by-telegram-id dropped, etc.
            caps.add("v3_api")
        if known:
            self._mode = 3 if major >= 3 else 2
        return PanelVersion(
            raw=raw or "0.0.0", major=major, minor=minor, patch=patch, capabilities=frozenset(caps)
        )

    async def _is_v3(self) -> bool:
        """Resolve the API generation once; every user-scoped call routes through this.

        A probe that ERRORS leaves the mode unknown (the actual call will fail and be
        retried later) — only a SUCCESSFUL probe with no readable version pins 2.x, since
        every 3.0 backend does report its version via /metadata while some live 2.x
        panels expose none at all.
        """
        if self._mode is None:
            async with self._mode_lock:
                if self._mode is None:
                    await self.get_version()
                    if self._mode is None:
                        self._mode = 2
        return self._mode >= 3

    def _v2_uuid(self, ref: PanelRef) -> uuid.UUID:
        panel_uuid = _as_ref(ref).uuid
        if panel_uuid is None:
            raise RemnawaveError("panel user reference carries no 2.x uuid")
        return panel_uuid

    async def _v3_id(self, ref: PanelRef) -> int:
        """Numeric 3.0 user id for a ref; re-resolves it for uuid-only subscriptions.

        A sub provisioned on 2.x knows only its uuid — which a 3.0 panel no longer
        accepts anywhere. POST /users/resolve maps username (bot-created users are
        ``sub_<short_id>``) or the panel shortUuid (imported subs stored it as their
        short_id) back to the numeric id; the answer is cached per client instance
        and persisted by the webhook backfill / resync paths upstream.
        """
        r = _as_ref(ref)
        if r.panel_id is not None:
            return r.panel_id
        if r.short_id:
            cached = self._id_cache.get(r.short_id)
            if cached is not None:
                return cached
            username = f"{PANEL_USERNAME_PREFIX}{r.short_id}"[:PANEL_USERNAME_MAX]
            for body in ({"username": username}, {"shortUuid": r.short_id}):
                try:
                    data = await self._request("POST", _PATHS_V3["resolve"], json=body)
                except (RemnawaveAuthError, RemnawaveTransientError):
                    raise  # panel unreachable / creds bad — not "user unknown"
                except RemnawaveError:
                    continue  # not found under this key — try the next one
                panel_id = _numeric_id(data.get("id")) if isinstance(data, dict) else None
                if panel_id is not None:
                    self._id_cache[r.short_id] = panel_id
                    return panel_id
        # Last resort: username `sub_<short_id>` / shortUuid guessing assumes the panel user
        # was named the way THIS bot names it. A sub provisioned before short_id existed, one
        # whose panel user was renamed, or one carried over across a panel upgrade can fail
        # both guesses while still very much existing on the panel — but the panel still tags
        # it with our telegramId, so fall back to the same lookup get_user_by_telegram_id uses.
        if r.telegram_id is not None:
            try:
                data = await self._request(
                    "GET",
                    _PATHS_V3["users_stream"],
                    params={"telegramId": str(r.telegram_id), "size": 25},
                )
            except (RemnawaveAuthError, RemnawaveTransientError):
                raise
            except RemnawaveError:
                data = None
            rows = data.get("users") if isinstance(data, dict) else data
            for row in rows or []:
                panel_id = _numeric_id(row.get("id")) if isinstance(row, dict) else None
                if panel_id is not None:
                    if r.short_id:
                        self._id_cache[r.short_id] = panel_id
                    return panel_id
        log.warning(
            "panel v3: could not resolve numeric user id",
            short_id=r.short_id,
            panel_id=r.panel_id,
            uuid=str(r.uuid) if r.uuid else None,
            telegram_id=r.telegram_id,
        )
        raise RemnawaveNotFoundError(
            "panel v3: cannot resolve the numeric user id from this reference"
        )

    async def _write_user(self, method: str, payload: dict[str, Any]) -> Any:
        """POST/PATCH /api/users, degrading past stale squad references.

        Remnawave 500s with ``errorCode: "A039"`` (a DB foreign-key violation, not validated
        before it hits the DB) when ``activeInternalSquads`` or ``externalSquadUuid`` name a
        squad that no longer exists on THIS panel — the common case being a subscription
        imported from another bot/panel, whose locally-stored squad uuids are foreign to
        whatever panel we're actually talking to now. Confirmed against an independent
        Remnawave bot integration (BEDOLAGA-DEV/remnawave-bedolaga-telegram-bot) hitting the
        same code for the same reason. Retry with the squad field(s) dropped, one at a time,
        so the rest of the write (expiry/traffic/device limit/etc.) still lands — same
        "omit ⇒ leave the panel's existing value alone" rule _spec_payload already applies
        when we have no opinion on a field.
        """
        fk_fields = [f for f in ("activeInternalSquads", "externalSquadUuid") if f in payload]
        try:
            return await self._request(method, _PATHS["users"], json=payload)
        except RemnawaveError as exc:
            if not fk_fields or "A039" not in str(exc):
                raise
            last_exc: RemnawaveError = exc
            remaining = dict(payload)
            for field in fk_fields:
                dropped = remaining.pop(field)
                log.warning(
                    "panel rejected a squad reference (FK violation, A039) — retrying without it",
                    field=field,
                    value=dropped,
                )
                try:
                    return await self._request(method, _PATHS["users"], json=remaining)
                except RemnawaveError as retry_exc:
                    if "A039" not in str(retry_exc):
                        raise
                    last_exc = retry_exc
            raise last_exc from None

    async def create_user(self, spec: ProvisionSpec) -> PanelUser:
        data = await self._write_user("POST", _spec_payload(spec))
        return _to_panel_user(dict(data))

    async def update_user(self, ref: PanelRef, spec: ProvisionSpec) -> PanelUser:
        if await self._is_v3():
            # 3.0 PATCHes the collection with the numeric id in the body — and refuses
            # an expireAt in the past, so "expire immediately" is clamped to near-now.
            payload = _spec_payload(spec) | {"id": await self._v3_id(ref)}
            if spec.only is None or "expireAt" in spec.only:
                payload["expireAt"] = _v3_expire_at(spec.expire_at)
            data = await self._write_user("PATCH", payload)
            return _to_panel_user(dict(data))
        # Backend v2 updates a user via PATCH /api/users with the uuid IN THE BODY —
        # PATCH /api/users/{uuid} 404s. (Verified against a live 2.x panel.)
        payload = _spec_payload(spec) | {"uuid": str(self._v2_uuid(ref))}
        data = await self._write_user("PATCH", payload)
        return _to_panel_user(dict(data))

    async def get_user(self, ref: PanelRef) -> PanelUser | None:
        try:
            return await self.get_user_strict(ref)
        except RemnawaveError:
            return None

    async def get_user_strict(self, ref: PanelRef) -> PanelUser | None:
        """Like :meth:`get_user`, but only an explicit «no such user» (404, unresolvable id)
        is None — a panel that is down or rejects the credentials raises, so a caller that must
        not guess (the service-account guard, the orphan clean-up) can tell the two apart."""
        try:
            if await self._is_v3():
                path = _PATHS_V3["user"].format(id=await self._v3_id(ref))
            else:
                path = _PATHS["user"].format(uuid=self._v2_uuid(ref))
            data = await self._request("GET", path)
        except RemnawaveNotFoundError:
            return None
        return _to_panel_user(dict(data)) if data else None

    async def list_users(self) -> list[PanelUser]:
        """Every user on the panel. 3.x: cursor (keyset) pagination on /api/users/stream
        (``cursor`` = previous ``nextCursor``, ``size`` <= 1000, ``hasMore``); 2.x: offset
        pagination on /api/users (``start``/``size``, ``total``) — per the panel's contract."""
        out: list[PanelUser] = []
        seen: set[str] = set()
        received = total = 0  # raw rows seen / the panel's own count, when it reports one

        def take(raw: Any) -> int:
            nonlocal received, total
            rows = raw.get("users") if isinstance(raw, dict) else raw
            rows = [r for r in (rows or []) if isinstance(r, dict)]
            received += len(rows)
            if isinstance(raw, dict) and raw.get("total") is not None:
                total = max(total, _numeric_id(raw.get("total")) or 0)
            for row in rows:
                try:
                    user = _to_panel_user(row)
                except ValueError:
                    continue
                key = str(user.panel_id or user.uuid)
                if key in seen:
                    continue
                seen.add(key)
                out.append(user)
            return len(rows)

        complete = False
        if await self._is_v3():
            cursor: str | None = None
            for _ in range(200):  # hard stop: 200 pages x 500 users
                params: dict[str, Any] = {"size": 500}
                if cursor:
                    params["cursor"] = cursor
                data = await self._request("GET", _PATHS_V3["users_stream"], params=params)
                got = take(data)
                if not isinstance(data, dict) or not data.get("hasMore"):
                    complete = True
                    break
                cursor = data.get("nextCursor")
                if not cursor or not got:
                    break  # «more» promised but no way to get it: incomplete
        else:
            start = 0
            for _ in range(200):
                data = await self._request(
                    "GET", _PATHS["users"], params={"start": start, "size": 500}
                )
                got = take(data)
                start += 500
                if not got or start >= total:
                    complete = not total or received >= total
                    break
        # A partial list must never pass for the whole panel: callers decide «not on the
        # panel» from it (the orphan clean-up, the panel-sync preview).
        if not complete or (total and received < total):
            raise RemnawaveTransientError(
                f"panel returned an incomplete user list ({received} of {total or '?'})"
            )
        return out

    async def get_user_by_telegram_id(self, telegram_id: int) -> PanelUser | None:
        try:
            if await self._is_v3():
                # by-telegram-id is gone in 3.0; the stream route filters by telegramId.
                data = await self._request(
                    "GET",
                    _PATHS_V3["users_stream"],
                    params={"telegramId": str(telegram_id), "size": 25},
                )
                data = data.get("users") if isinstance(data, dict) else data
            else:
                data = await self._request(
                    "GET", _PATHS["user_by_tg"].format(telegram_id=telegram_id)
                )
        except RemnawaveError:
            return None
        if not data:
            return None
        if isinstance(data, list):
            return _to_panel_user(dict(data[0])) if data else None
        return _to_panel_user(dict(data))

    async def get_user_by_short_uuid(self, short_uuid: str) -> PanelUser | None:
        """The panel user whose subscription link ends with ``short_uuid`` (the token the
        Windows app knows). 3.x: POST /users/resolve by shortUuid ONLY (never the username
        guess — that would accept our internal short_id as a credential) → GET by id; 2.x:
        GET /users/by-short-uuid. Unknown → None; auth/transient errors propagate so the
        caller can tell "panel down" from "no such link"."""
        try:
            if await self._is_v3():
                data = await self._request(
                    "POST", _PATHS_V3["resolve"], json={"shortUuid": short_uuid}
                )
                panel_id = _numeric_id(data.get("id")) if isinstance(data, dict) else None
                if panel_id is None:
                    return None
                data = await self._request("GET", _PATHS_V3["user"].format(id=panel_id))
            else:
                data = await self._request(
                    "GET",
                    _PATHS["user_by_short_uuid"].format(short_uuid=short_uuid),
                    log_path=_PATHS["user_by_short_uuid"],  # never log the token itself
                )
        except (RemnawaveAuthError, RemnawaveTransientError):
            raise
        except RemnawaveError:
            return None
        if not isinstance(data, dict) or not data:
            return None
        try:
            return _to_panel_user(dict(data))
        except ValueError:
            return None

    async def _action(self, ref: PanelRef, action: str) -> Any:
        if await self._is_v3():
            path = _PATHS_V3["user_actions"].format(id=await self._v3_id(ref), action=action)
        else:
            path = _PATHS["user_actions"].format(uuid=self._v2_uuid(ref), action=action)
        return await self._request("POST", path)

    async def enable_user(self, ref: PanelRef) -> None:
        await self._action(ref, "enable")

    async def disable_user(self, ref: PanelRef) -> None:
        await self._action(ref, "disable")

    async def delete_user(self, ref: PanelRef) -> None:
        if await self._is_v3():
            path = _PATHS_V3["user"].format(id=await self._v3_id(ref))
        else:
            path = _PATHS["user"].format(uuid=self._v2_uuid(ref))
        await self._request("DELETE", path)

    async def reset_traffic(self, ref: PanelRef) -> None:
        await self._action(ref, "reset-traffic")

    async def revoke_subscription(self, ref: PanelRef) -> PanelUser:
        data = await self._action(ref, "revoke")
        return _to_panel_user(dict(data))

    async def drop_connections(self, ref: PanelRef) -> None:
        if await self._is_v3():
            # Dedicated connections API in 3.0 (the per-user action was removed).
            try:
                await self._request(
                    "POST",
                    _PATHS_V3["connections_drop"],
                    json={
                        "dropBy": {"by": "userIds", "userIds": [await self._v3_id(ref)]},
                        "targetNodes": {"target": "allNodes"},
                    },
                )
            except RemnawaveError as exc:
                # A panel with zero connected nodes 404s here ("Connected nodes not
                # found", seen live on 3.0.0). Nothing to drop IS the desired end
                # state — swallowing keeps link-reset/device-guard flows quiet.
                if "connected nodes not found" not in str(exc).lower():
                    raise
            return
        await self._action(ref, "drop-connections")

    async def get_devices(self, ref: PanelRef) -> list[PanelDevice]:
        """HWID devices of one panel user (uuid path on 2.x, numeric id on 3.0)."""
        if await self._is_v3():
            data = await self._request(
                "GET", _PATHS_V3["hwid_devices"].format(id=await self._v3_id(ref))
            )
        else:
            data = await self._request("GET", f"/api/hwid/devices/{self._v2_uuid(ref)}")
        raw = data.get("devices") if isinstance(data, dict) else data
        devices: list[PanelDevice] = []
        for item in raw or []:
            if not isinstance(item, dict) or not item.get("hwid"):
                continue
            devices.append(
                PanelDevice(
                    hwid=str(item["hwid"]),
                    platform=item.get("platform"),
                    device_model=item.get("deviceModel") or item.get("model"),
                    created_at=item.get("createdAt"),
                )
            )
        return devices

    async def list_hwid_devices(self) -> list[PanelDevice]:
        """Every HWID device of every user in one paged listing (GET /api/hwid/devices,
        ``start``/``size`` <= 1000, ``total``) — the admin «Клиенты» list counts devices per
        user from this instead of asking the panel once per customer. Each device names its
        owner: ``userId`` on 3.x, ``userUuid`` on 2.x."""
        out: list[PanelDevice] = []
        start = 0
        for _ in range(100):  # hard stop: 100 pages x 1000 devices
            data = await self._request(
                "GET", "/api/hwid/devices", params={"start": start, "size": 1000}
            )
            raw = data.get("devices") if isinstance(data, dict) else data
            rows = [r for r in (raw or []) if isinstance(r, dict)]
            for item in rows:
                if not item.get("hwid"):
                    continue
                raw_owner = item.get("user")
                owner: dict[str, Any] = raw_owner if isinstance(raw_owner, dict) else {}
                user_id = _numeric_id(item.get("userId", owner.get("id")))
                user_uuid = item.get("userUuid") or owner.get("uuid")
                key = (
                    f"id:{user_id}"
                    if user_id is not None
                    else f"uuid:{user_uuid}"
                    if user_uuid
                    else None
                )
                out.append(
                    PanelDevice(
                        hwid=str(item["hwid"]),
                        platform=item.get("platform"),
                        device_model=item.get("deviceModel") or item.get("model"),
                        created_at=item.get("createdAt"),
                        user_key=key,
                    )
                )
            total = int(data.get("total") or 0) if isinstance(data, dict) else 0
            start += len(rows)
            if not rows or start >= total:
                break
        return out

    async def delete_device(self, ref: PanelRef, hwid: str) -> None:
        """Unbind one HWID (POST /api/hwid/devices/delete — panel-verified route)."""
        if await self._is_v3():
            body: dict[str, Any] = {"userId": await self._v3_id(ref), "hwid": hwid}
        else:
            body = {"userUuid": str(self._v2_uuid(ref)), "hwid": hwid}
        await self._request("POST", "/api/hwid/devices/delete", json=body)

    async def start_users_ips_job(self, node_uuid: str) -> str:
        """Kick the panel's online-IP collection for a node.

        2.x calls this ip-control; 3.0 renamed the module to connections. Same
        job-then-poll flow on both.
        """
        if await self._is_v3():
            path = _PATHS_V3["connections_by_node"].format(key=node_uuid)
        else:
            path = f"/api/ip-control/fetch-users-ips/{node_uuid}"
        data = await self._request("POST", path)
        return str((data or {}).get("jobId") or "")

    async def get_users_ips_result(self, job_id: str) -> list[tuple[str, list[str]]] | None:
        """None while the job is running; [(userId, [ips])] when completed."""
        if await self._is_v3():
            path = _PATHS_V3["connections_by_node"].format(key=job_id)
        else:
            path = f"/api/ip-control/fetch-users-ips/result/{job_id}"
        data = await self._request("GET", path)
        data = data or {}
        if not data.get("isCompleted"):
            return None
        if data.get("isFailed"):
            return []
        users = (data.get("result") or {}).get("users") or []
        out: list[tuple[str, list[str]]] = []
        for u in users:
            ips = [str(i.get("ip")) for i in (u.get("ips") or []) if i.get("ip")]
            if u.get("userId"):
                out.append((str(u["userId"]), ips))
        return out

    async def get_internal_squads(self) -> list[PanelSquad]:
        data = await self._request("GET", _PATHS["internal_squads"])
        items = data.get("internalSquads", data) if isinstance(data, dict) else data
        return [
            PanelSquad(
                uuid=uuid.UUID(str(s["uuid"])),
                name=str(s.get("name") or ""),
                # 2.x: top-level membersCount; 3.0 nests it under info.
                members_count=int(
                    s.get("membersCount") or (s.get("info") or {}).get("membersCount") or 0
                ),
            )
            for s in (items or [])
        ]

    async def get_nodes(self) -> list[PanelNode]:
        data = await self._request("GET", _PATHS["nodes"])
        items = data if isinstance(data, list) else data.get("nodes", []) if data else []
        return [
            PanelNode(
                uuid=uuid.UUID(str(n["uuid"])),
                name=str(n.get("name") or ""),
                is_online=bool(n.get("isConnected") or n.get("isOnline")),
                country_code=(n.get("countryCode") or None),
                address=(n.get("address") or None),
                users_online=int(n.get("usersOnline") or 0),
                traffic_used_bytes=int(n.get("trafficUsedBytes") or 0),
                is_disabled=bool(n.get("isDisabled")),
            )
            for n in items
        ]

    async def fetch_subscription_json(self, subscription_url: str) -> Any:
        """The Xray-JSON rendering of a subscription, exactly as Happ receives it (the
        ``/json`` client-type suffix — the plain URL answers unrecognized clients with a stub
        "App not supported" link). Absolute URL on the public subscription host, not the panel
        API base, hence a one-off client rather than ``self._http``."""
        url = subscription_url.rstrip("/") + "/json"
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as http:
            resp = await http.get(url, headers={"User-Agent": "Happ/3.7.0"})
        if resp.status_code != 200:
            raise RemnawaveError(f"subscription json fetch failed ({resp.status_code})")
        return resp.json()

    async def get_subscription_page_config(self) -> dict[str, Any] | None:
        """The ``config`` body of the subscription-page config the panel shows its users
        (apps per platform with install/add-subscription steps), or None when the panel has none.

        The list route carries ``config: null``, so pick the config there — the built-in
        «Default» (zero uuid) if present, else the first by ``viewPosition`` — and fetch it by
        uuid. A panel without the list route still gets a direct try at the default uuid.
        """
        target = _DEFAULT_SUBPAGE_CONFIG_UUID
        try:
            data = await self._request("GET", _PATHS["subpage_configs"])
        except RemnawaveAuthError:
            raise
        except RemnawaveError:
            data = None
        items = data.get("configs") if isinstance(data, dict) else data
        if isinstance(items, list):
            found = [c for c in items if isinstance(c, dict) and c.get("uuid")]
            if not found:
                return None
            chosen = next(
                (c for c in found if str(c["uuid"]) == _DEFAULT_SUBPAGE_CONFIG_UUID),
                min(found, key=_view_position),
            )
            if isinstance(chosen.get("config"), dict):
                return dict(chosen["config"])
            target = str(chosen["uuid"])
        data = await self._request("GET", _PATHS["subpage_config"].format(uuid=target))
        config = data.get("config") if isinstance(data, dict) else None
        return config if isinstance(config, dict) else None

    async def get_xray_template_json(self) -> dict[str, Any] | None:
        """``templateJson`` of the panel's XRAY_JSON subscription template — the routing (split
        rules) Happ's Xray-JSON subscription is built from — or None when the panel has none.
        Several such templates: the first by ``viewPosition``. The list route carries
        ``templateJson: null``, so the body comes from the by-uuid route."""
        data = await self._request("GET", _PATHS["sub_templates"])
        items = data.get("templates") if isinstance(data, dict) else data
        found = [
            t
            for t in (items if isinstance(items, list) else [])
            if isinstance(t, dict)
            and t.get("uuid")
            and str(t.get("templateType") or "").upper() == "XRAY_JSON"
        ]
        if not found:
            return None
        chosen = min(found, key=_view_position)
        data = await self._request("GET", _PATHS["sub_template"].format(uuid=chosen["uuid"]))
        body = data.get("templateJson") if isinstance(data, dict) else None
        if isinstance(body, str):  # tolerate a panel that ships it as a JSON string
            try:
                body = json.loads(body)
            except ValueError:
                return None
        return body if isinstance(body, dict) else None

    async def get_hosts(self) -> list[PanelHost]:
        """Router-control-plane use only. Requires a Remnawave >=3.0 panel: the Reality/
        transport parameters live on a separate config-profile inbound resource there — a
        shape never observed live on a 2.x panel, so rather than guess at an unverified
        format this intentionally returns nothing on 2.x.

        A host only carries a reference to its inbound (``inbound.configProfileInboundUuid``)
        and a squad EXCLUDE-list (``excludedInternalSquads``) — squad MEMBERSHIP is defined
        from the other side, on each internal squad's own ``inbounds`` list (which embeds the
        full inbound record, the same shape /api/config-profiles' flattened ``inbounds`` use).
        So: fetch squads first to build an inbound-uuid -> (inbound, {squad uuids}) index,
        then resolve every host against it.
        """
        if not await self._is_v3():
            log.warning("get_hosts: not supported on Remnawave 2.x panels")
            return []

        squads_data = await self._request("GET", _PATHS["internal_squads"])
        squad_items = (
            squads_data.get("internalSquads", squads_data)
            if isinstance(squads_data, dict)
            else squads_data
        )
        inbound_index: dict[str, dict[str, Any]] = {}
        inbound_squads: dict[str, set[str]] = {}
        for sq in squad_items or []:
            squad_uuid = str(sq.get("uuid") or "")
            for ib in sq.get("inbounds") or []:
                ib_uuid = str(ib.get("uuid") or "")
                if not ib_uuid:
                    continue
                inbound_index.setdefault(ib_uuid, ib)
                inbound_squads.setdefault(ib_uuid, set()).add(squad_uuid)

        hosts_data = await self._request("GET", _PATHS["hosts"])
        host_items = (
            hosts_data.get("hosts", hosts_data) if isinstance(hosts_data, dict) else hosts_data
        )

        out: list[PanelHost] = []
        for h in host_items or []:
            ib_uuid = str((h.get("inbound") or {}).get("configProfileInboundUuid") or "")
            inbound = inbound_index.get(ib_uuid)
            if inbound is None:
                log.warning(
                    "host references an inbound not found in any squad",
                    host_uuid=h.get("uuid"),
                    inbound_uuid=ib_uuid,
                )
                continue
            excluded = {str(x) for x in (h.get("excludedInternalSquads") or [])}
            squads = tuple(sorted(inbound_squads.get(ib_uuid, set()) - excluded))
            out.append(_to_panel_host(h, inbound, squads))
        return out
