"""Router agent API: what a customer's XKeen/Xray router itself polls.

Deliberately NOT under /api/admin (staff-only JWT) — this is a separate, narrower surface
authenticated by one bearer token per RouterDevice (never a query param, so it can't end up in
a reverse-proxy access log). The token is looked up by its sha256 hash; the plain value only
ever existed in the admin API's create/rotate responses.

Panel-unavailable is NOT the same as "no hosts assigned"/"unpaid": a genuine failure to reach
Remnawave must 503 rather than silently hand back a freedom-only config — the agent keeps
whatever config it already has on a 503, but a 200 with an empty proxy list is taken as the
deliberate truth and applied. Collapsing those two states would mean a panel blip disables VPN
for the whole router fleet at once.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import re
import secrets
from collections.abc import Collection
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from fastapi.responses import PlainTextResponse, StreamingResponse

from src.application.services import game_pulse, router_lan
from src.application.services.router_config import (
    CANDIDATE_PREFIX,
    ProbeScore,
    RoutingTemplate,
    autotune,
    build_outbounds,
    candidate_tag,
    config_etag,
    config_revision,
    direct_active,
    effective_assignment,
    eligible_stamp,
    hosts_within_squads,
    is_stub_subscription,
    location_hosts,
    pin_still_allowed,
    proxies_from_subscription,
    proxy_tag,
    routing_template_from_subscription,
    safe_split_template,
    select_subscription_outbounds,
)
from src.core.enums import RouterDeviceMode, RouterDeviceStatus
from src.core.logging import get_logger
from src.infrastructure.database.models.router_device import RouterDevice
from src.infrastructure.di import AppContainer
from src.web.deps import get_container

log = get_logger(__name__)
router = APIRouter(prefix="/api/agent", tags=["agent"])
# Short install links (/i/<code>) live at the site root so the command stays short enough
# to type from a phone screen into the router's terminal.
short_router = APIRouter(tags=["agent"])

# A hair under the agent's 5-minute poll interval's floor — generous margin for a misbehaving
# script or clock drift, never tight enough to bite a legitimately-timed poll.
_RATE_LIMIT_SECONDS = 50
# /config: v8's light check fetches it the moment /rev says something changed, possibly ~35 s
# after the full cycle's own fetch — a customer's switch must not wait a whole extra minute.
_CONFIG_RATE_LIMIT_SECONDS = 30
_LAST_ERROR_MAX = 512
_TEMPLATE_TTL_SECONDS = 600
_DIAGNOSTICS_MAX = 16_384

_SCRIPTS_DIR = Path(__file__).resolve().parents[3] / "router-agent"


def _read_script(name: str) -> str:
    return (_SCRIPTS_DIR / name).read_text(encoding="utf-8")


def _agent_version() -> str:
    try:
        match = re.search(r'^AGENT_VERSION="([^"]+)"', _read_script("agent.sh"), re.M)
    except OSError:
        return ""
    return match.group(1) if match else ""


# Advertised on every /config reply; an agent seeing a different value fetches /agent.sh and
# replaces itself — so a fix ships to the whole fleet with a deploy, no SSH to any router.
_AGENT_VERSION = _agent_version()


def current_agent_version() -> str:
    return _AGENT_VERSION


# Xray the installer puts on a router: the version the Remnawave nodes run, not whatever is
# newest. A field router on a fresh release failed while an otherwise identical one on the
# nodes' version worked — client and server cores are kept in step deliberately.
ROUTER_XRAY_VERSION = "v26.7.28"


# --- short install codes ------------------------------------------------------------------
# The full install command carries a 43-char token — technicians read it off a phone and retype
# it into PowerShell, and typos broke installs. A short code (6 chars, no look-alike symbols)
# maps to the token in redis for a day: `curl -fsSL <base>/i/K7PX2Q | sh`.
INSTALL_CODE_TTL_SECONDS = 24 * 3600
_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I/L
_CODE_LEN = 6
_CODE_LOOKUPS_PER_WINDOW = 30
_CODE_LOOKUP_WINDOW_SECONDS = 600


async def issue_install_code(container: AppContainer, device_id: int, token: str) -> str | None:
    """New short code for this device's (fresh) token; the previous code stops working.
    None when redis is unavailable — the UI then falls back to the long command."""
    code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(_CODE_LEN))
    try:
        old = await _redis_get(container, f"agent:icdev:{device_id}")
        if old:
            await container.redis.delete(f"agent:ic:{old}")
        await container.redis.set(
            f"agent:ic:{code}", f"{device_id}:{token}", ex=INSTALL_CODE_TTL_SECONDS
        )
        await container.redis.set(f"agent:icdev:{device_id}", code, ex=INSTALL_CODE_TTL_SECONDS)
    except Exception:
        log.warning("agent: install code not stored", device_id=device_id)
        return None
    return code


async def current_install_code(container: AppContainer, device_id: int) -> str | None:
    code = await _redis_get(container, f"agent:icdev:{device_id}")
    if code and await _redis_get(container, f"agent:ic:{code}"):
        return code
    return None


async def drop_install_code(container: AppContainer, device_id: int) -> None:
    try:
        code = await _redis_get(container, f"agent:icdev:{device_id}")
        if code:
            await container.redis.delete(f"agent:ic:{code}")
        await container.redis.delete(f"agent:icdev:{device_id}")
    except Exception:
        log.warning("agent: install code not dropped", device_id=device_id)


def _sh_quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def _install_error(text: str) -> PlainTextResponse:
    # Still a (tiny) shell script: the command pipes it into `sh`, so a plain 404 body would
    # only produce curl's English error — this prints the reason in Russian instead.
    return PlainTextResponse(f"#!/bin/sh\necho {_sh_quote('!!! ' + text)}\nexit 1\n")


@short_router.get("/i/{code}", response_class=PlainTextResponse)
async def short_install(
    code: str, request: Request, container: AppContainer = Depends(get_container)
) -> PlainTextResponse:
    """`curl -fsSL <base>/i/<code> | sh` — a wrapper that downloads the full installer to a file
    and runs it with the device token (stdin detached, so nothing in it can swallow the piped
    script)."""
    ip = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip() or (
        request.client.host if request.client else "?"
    )
    try:
        key = f"agent:ic:rl:{ip}"
        hits = int(await container.redis.incr(key))
        if hits == 1:
            await container.redis.expire(key, _CODE_LOOKUP_WINDOW_SECONDS)
    except Exception:
        hits = 0
    if hits > _CODE_LOOKUPS_PER_WINDOW:
        return _install_error("Слишком много попыток. Подождите 10 минут и повторите.")
    stored = await _redis_get(container, f"agent:ic:{code.strip().upper()}")
    if not stored or ":" not in stored:
        return _install_error(
            "Код установки не найден или устарел (действует 24 часа). Откройте карточку роутера "
            "в админке и возьмите новую команду."
        )
    _device_id, token = stored.split(":", 1)
    async with container.uow() as uow:
        device = await uow.router_devices.by_token_hash(_hash_token(token))
    if device is None or device.status is RouterDeviceStatus.REVOKED:
        return _install_error("Этот роутер удалён или отозван в админке — создайте его заново.")
    base = (container.settings.web.public_url or "").strip().rstrip("/") or str(
        request.base_url
    ).rstrip("/")
    return PlainTextResponse(
        "#!/bin/sh\n"
        "# CipherWay: установка агента на роутер (короткая ссылка)\n"
        f"curl -fsSL {_sh_quote(base + '/api/agent/install.sh')} -o /tmp/cw-install.sh || "
        "{ echo '!!! Не удалось скачать установщик — проверьте интернет на роутере'; exit 1; }\n"
        f"sh /tmp/cw-install.sh {_sh_quote(token)} {_sh_quote(base)} </dev/null\n"
    )


# --- GitHub mirror for XKeen ---------------------------------------------------------------
# Some ISPs freeze connections to GitHub after ~16 KB, so XKeen and Xray never finish
# downloading on the router (seen in the field). The installer points XKeen's own «gh_proxy»
# setting here; the server fetches from GitHub instead. Only the repositories XKeen actually
# installs from are served — this is not an open proxy.
_GH_HOSTS = {"github.com", "raw.githubusercontent.com", "api.github.com", "codeload.github.com"}
_GH_OWNERS = {
    "jameszerox",
    "xtls",
    "metacubex",
    "mikefarah",
    "1andrevich",
    "v2fly",
    "loyalsoldier",
    "runetfreedom",
}
_GH_REQUESTS_PER_WINDOW = 200
_GH_WINDOW_SECONDS = 600


def github_mirror_target(target: str, query: str = "") -> str | None:
    """``https://github.com/<owner>/...`` (as XKeen appends it to the prefix) -> the upstream
    URL, or None when it isn't one of the allowed GitHub hosts/owners."""
    target = target.strip()
    for scheme in ("https://", "https:/"):  # a proxy may have merged the double slash
        if target.startswith(scheme):
            target = target[len(scheme) :]
            break
    else:
        return None
    host, _, path = target.partition("/")
    host = host.lower()
    if host not in _GH_HOSTS or ".." in path:
        return None
    parts = [x for x in path.split("/") if x]
    owner = parts[1] if host == "api.github.com" and parts[:1] == ["repos"] else None
    if host != "api.github.com":
        owner = parts[0] if parts else None
    if not owner or owner.lower() not in _GH_OWNERS:
        return None
    return f"https://{host}/{path}" + (f"?{query}" if query else "")


@short_router.api_route("/gh/{target:path}", methods=["GET", "HEAD"])
async def github_mirror(
    target: str, request: Request, container: AppContainer = Depends(get_container)
) -> Response:
    url = github_mirror_target(target, request.url.query)
    if url is None:
        raise HTTPException(403, "only XKeen's GitHub downloads are mirrored")
    try:
        key = f"agent:gh:rl:{_caller_ip(request)}"
        hits = int(await container.redis.incr(key))
        if hits == 1:
            await container.redis.expire(key, _GH_WINDOW_SECONDS)
    except Exception:
        hits = 0
    if hits > _GH_REQUESTS_PER_WINDOW:
        raise HTTPException(429, "too many requests")

    client = httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(30.0, read=120.0))
    upstream = client.build_request(
        request.method,
        url,
        headers={
            "User-Agent": "cipherway-xkeen-mirror",
            "Accept": request.headers.get("accept", "*/*"),
            # identity: pass bytes through untouched so Content-Length stays truthful
            "Accept-Encoding": "identity",
        },
    )
    try:
        resp = await client.send(upstream, stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        log.warning("gh mirror: upstream failed", url=url, error=str(exc))
        raise HTTPException(502, "GitHub unreachable from the server") from exc
    headers = {
        k: resp.headers[k]
        for k in ("content-type", "content-length", "etag", "last-modified")
        if k in resp.headers
    }
    if request.method == "HEAD" or resp.status_code >= 400:
        await resp.aclose()
        await client.aclose()
        if request.method != "HEAD":
            headers.pop("content-length", None)
        return Response(status_code=resp.status_code, headers=headers)

    async def body() -> Any:
        try:
            async for chunk in resp.aiter_raw(65536):
                yield chunk
        finally:
            await resp.aclose()
            await client.aclose()

    return StreamingResponse(body(), status_code=resp.status_code, headers=headers)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def _rate_limit_ok(
    container: AppContainer, key: str, seconds: int = _RATE_LIMIT_SECONDS
) -> bool:
    try:
        return bool(await container.redis.set(key, "1", nx=True, ex=seconds))
    except Exception:
        return True  # a redis hiccup must not block a legitimate poll


async def _redis_get(container: AppContainer, key: str) -> str | None:
    try:
        value = await container.redis.get(key)
    except Exception:
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return value


async def _redis_set(container: AppContainer, key: str, value: str, ex: int | None) -> None:
    try:
        await container.redis.set(key, value, ex=ex)
    except Exception:
        log.warning("agent: redis write failed", key=key)


async def _subscription_payload(
    container: AppContainer, subscription_id: int, subscription_url: str | None
) -> Any:
    """The customer's Xray-JSON subscription exactly as Happ receives it (servers + split-tunnel
    rules), cached per subscription. A failed refresh falls back to the last good copy so a
    subscription-page blip doesn't flip every router's config back and forth."""
    fresh_key = f"agent:sub:{subscription_id}"
    stale_key = f"agent:sub:{subscription_id}:last"
    cached = await _redis_get(container, fresh_key)
    if cached is not None:
        return json.loads(cached)
    if subscription_url:
        try:
            payload = await container.remnawave_client.fetch_subscription_json(subscription_url)
        except Exception as exc:
            log.warning("agent: subscription json fetch failed", error=str(exc))
        else:
            encoded = json.dumps(payload)
            await _redis_set(container, fresh_key, encoded, _TEMPLATE_TTL_SECONDS)
            if payload:
                await _redis_set(container, stale_key, encoded, None)
            return payload
    stale = await _redis_get(container, stale_key)
    return json.loads(stale) if stale else None


def real_subscription_proxies(proxies: list[Any], panel_hosts: list[Any]) -> list[Any]:
    """Drop the servers of Remnawave's «App not supported» stub. Depending on the panel's
    subscription template the stub carries no server at all or a dummy one named «App not
    supported» — field: after hosts were rebuilt (self steal) the router took that dummy for a
    real server and every connection was reset. A real server of the customer's subscription is
    always one of the panel's hosts, so anything else is dropped (and the panel fallback builds
    the servers instead)."""
    known = {(h.address, h.port) for h in panel_hosts}
    return [
        p
        for p in proxies
        if "not supported" not in p.remark.lower() and (not known or (p.address, p.port) in known)
    ]


async def _eligible_hosts(container: AppContainer) -> set[str]:
    async with container.uow() as uow:
        row = await uow.bot_config.find_one(key="ROUTER_ELIGIBLE_HOSTS")
    return {str(v) for v in ((row.value if row is not None else None) or [])}


ELIGIBLE_STAMP_KEY = "agent:elig:stamp"
_ELIGIBLE_STAMP_TTL_SECONDS = 30


async def revision_stamp(container: AppContainer, eligible: Collection[str]) -> str:
    """The part of every router's revision (config_revision's ``eligible_stamp``) that isn't on
    the device row: the allowlist and — while any router is on the panel template's split
    rules — who is and which template, so switching either reaches the per-minute light check.
    With nobody on it this is the allowlist's fingerprint alone, as before that switch existed."""
    stamp = eligible_stamp(eligible)
    everyone, ids = await panel_split_rollout(container)
    if not everyone and not ids:
        return stamp
    who = "*" if everyone else ",".join(str(i) for i in sorted(ids))
    template = await _redis_get(container, PANEL_TEMPLATE_STAMP_KEY) or "-"
    return hashlib.sha256(f"{stamp}|{who}|{template}".encode()).hexdigest()[:16]


async def _cached_revision_stamp(container: AppContainer) -> str:
    """revision_stamp() for the per-minute /rev check, cached so that check costs no bot_config
    query; saving the allowlist or the panel-split list in the admin, or a changed panel
    template, drops the key (see set_eligible_hosts, set_panel_split, _panel_template_json)."""
    stamp = await _redis_get(container, ELIGIBLE_STAMP_KEY)
    if stamp:
        return stamp
    stamp = await revision_stamp(container, await _eligible_hosts(container))
    await _redis_set(container, ELIGIBLE_STAMP_KEY, stamp, _ELIGIBLE_STAMP_TTL_SECONDS)
    return stamp


def device_is_direct(device: RouterDevice, now: dt.datetime | None = None) -> bool:
    return direct_active(device.direct_forever, device.direct_until, now or dt.datetime.now(dt.UTC))


def device_revision(device: RouterDevice, stamp: str, now: dt.datetime | None = None) -> str:
    """What /rev compares and /config stores: changes when a switch this router must react to
    changes (or a «Напрямую» timer runs out) — see router_config.config_revision."""
    return config_revision(
        mode=device.mode.value,
        pinned=device.pinned_host_uuid if device.mode is RouterDeviceMode.AUTO else None,
        primary=device.primary_host_uuid,
        backup=device.backup_host_uuid,
        direct_on=device_is_direct(device, now),
        eligible_stamp=stamp,
        bypass=router_lan.bypass_stamp(device.lan_bypass),
    )


# Same window the admin list uses: a router that hasn't reported for this long is offline.
DEVICE_STALE_AFTER = dt.timedelta(minutes=15)


def device_is_online(device: RouterDevice) -> bool:
    if device.status is not RouterDeviceStatus.ONLINE or device.last_seen_at is None:
        return False
    return dt.datetime.now(dt.UTC) - device.last_seen_at < DEVICE_STALE_AFTER


async def config_info(container: AppContainer, device_id: int) -> dict[str, Any] | None:
    """What the last /config actually gave this router: which servers, from where, and any
    substitution warning — shown on the router card."""
    raw = await _redis_get(container, f"agent:cfginfo:{device_id}")
    return json.loads(raw) if raw else None


# --- game pulse / event journal (agent v7) ----------------------------------------------------
# Which routers run the game pulse: a bot_config row (a list of device ids, like the eligible-
# hosts allowlist — no migration), off for every router unless switched on in its card.
PULSE_DEVICES_KEY = "ROUTER_PULSE_DEVICES"


async def pulse_device_ids(container: AppContainer) -> set[int]:
    async with container.uow() as uow:
        row = await uow.bot_config.find_one(key=PULSE_DEVICES_KEY)
    ids: set[int] = set()
    for v in (row.value if row is not None else None) or []:
        try:
            ids.add(int(v))
        except (TypeError, ValueError):
            continue
    return ids


# --- staged agent rollout -----------------------------------------------------------------
# Which routers are offered the current agent (v9) — a bot_config row like the pulse list: a list
# of device ids, or "*" for every router. Nothing listed = nobody: the rest are told the version
# they already run (a v8 agent sees «8», a v7 one «7», and stays put), which this server still
# fully serves. A new row per version, so a list made for v8 doesn't hand out v9 by itself.
AGENT_ROLLOUT_KEY = "ROUTER_AGENT_V9_DEVICES"
PREVIOUS_AGENT_VERSION = "8"
# Oldest agent told to stay on its own version (older ones never updated outside a rollout).
_OLDEST_KEPT_AGENT = 7


async def agent_rollout(container: AppContainer) -> tuple[bool, set[int]]:
    """(everyone, device ids)."""
    async with container.uow() as uow:
        row = await uow.bot_config.find_one(key=AGENT_ROLLOUT_KEY)
    return _rollout_list(row.value if row is not None else None)


def _rollout_list(value: Any) -> tuple[bool, set[int]]:
    """A rollout row's value -> (everyone, device ids): "*" (or a list holding it) = all."""
    if value == "*" or (isinstance(value, list) and "*" in value):
        return True, set()
    ids: set[int] = set()
    for v in value if isinstance(value, list) else []:
        try:
            ids.add(int(v))
        except (TypeError, ValueError):
            continue
    return False, ids


def _reported_agent_version(device: RouterDevice) -> int:
    try:
        return int(str((device.diagnostics or {}).get("agent_version") or "0"))
    except ValueError:
        return 0


async def advertised_agent_version(container: AppContainer, device: RouterDevice) -> str:
    """X-Agent-Version for this router. A router already on the current agent is never told an
    older one (the script served is always the current one, so that would only fail and log);
    the others get it only once they're in the rollout list, and until then hear their own
    version — nothing to download, nothing logged."""
    if not _AGENT_VERSION.isdigit():
        return _AGENT_VERSION
    reported = _reported_agent_version(device)
    if reported >= int(_AGENT_VERSION):
        return _AGENT_VERSION
    stay = str(reported) if reported >= _OLDEST_KEPT_AGENT else PREVIOUS_AGENT_VERSION
    try:
        everyone, ids = await agent_rollout(container)
    except Exception:
        log.warning("agent rollout list unavailable", device_id=device.id)
        return stay
    return _AGENT_VERSION if everyone or device.id in ids else stay


# --- full split rules from the panel's subscription template --------------------------------
# A HWID-stub subscription's own routing isn't trusted (see get_config), and the built-in short
# split sent Russian streaming (Кинопоиск, Okko, Wink…) out through a foreign server into its
# geoblock. The panel's XRAY_JSON subscription template carries the full rules Happ gets. Rolled
# out like the agent: a list of device ids, or "*" for every router; nothing listed = nobody.
PANEL_SPLIT_KEY = "ROUTER_PANEL_SPLIT"
_PANEL_TEMPLATE_KEY = "agent:paneltpl"
# Fingerprint of the template last read from the panel — part of revision_stamp(), so an edit in
# the panel reaches every router on it by the light check, not only by its 5-minute cycle.
PANEL_TEMPLATE_STAMP_KEY = "agent:paneltpl:stamp"


async def panel_split_rollout(container: AppContainer) -> tuple[bool, set[int]]:
    """(everyone, device ids) that take the panel template's split rules over the stub's."""
    async with container.uow() as uow:
        row = await uow.bot_config.find_one(key=PANEL_SPLIT_KEY)
    return _rollout_list(row.value if row is not None else None)


async def _panel_template_json(container: AppContainer) -> Any:
    """The panel's XRAY_JSON subscription template, cached like _subscription_payload: one fresh
    copy for the whole fleet (one panel call per _TEMPLATE_TTL_SECONDS) and the last good one
    for when the panel can't be read."""
    stale_key = f"{_PANEL_TEMPLATE_KEY}:last"
    cached = await _redis_get(container, _PANEL_TEMPLATE_KEY)
    if cached is not None:
        return json.loads(cached)
    try:
        payload = await container.remnawave_client.get_xray_template_json()
    except Exception as exc:
        log.warning("agent: panel subscription template fetch failed", error=str(exc))
    else:
        encoded = json.dumps(payload)
        await _redis_set(container, _PANEL_TEMPLATE_KEY, encoded, _TEMPLATE_TTL_SECONDS)
        if payload:
            await _redis_set(container, stale_key, encoded, None)
        stamp = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]
        if stamp != await _redis_get(container, PANEL_TEMPLATE_STAMP_KEY):
            await _redis_set(container, PANEL_TEMPLATE_STAMP_KEY, stamp, None)
            try:
                await container.redis.delete(ELIGIBLE_STAMP_KEY)  # /rev: right away
            except Exception:
                log.warning("agent: redis delete failed", key=ELIGIBLE_STAMP_KEY)
        return payload
    stale = await _redis_get(container, stale_key)
    return json.loads(stale) if stale else None


async def _stub_split(container: AppContainer, device_id: int) -> tuple[RoutingTemplate, str]:
    """Split rules (and their source for the card) for a router whose subscription came back as
    the HWID stub: the panel template's for routers in the rollout, else the built-in ones —
    also when the template can't be read at all or has no rules."""
    try:
        everyone, ids = await panel_split_rollout(container)
    except Exception:
        log.warning("agent config: panel split list unavailable", device_id=device_id)
        everyone, ids = False, set()
    if everyone or device_id in ids:
        payload = await _panel_template_json(container)
        panel = routing_template_from_subscription(payload) if payload else None
        rules = tuple(r for r in (panel.rules if panel else ()) if _direct_split_rule(r))
        if panel is not None and rules:
            # Never the template's DNS — a foreign resolver handed to a router once left every
            # device on its network without internet. The balancer always falls back to direct
            # with no server alive, as on the built-in split.
            return (
                replace(panel, rules=rules, dns=None, fallback_tag="direct"),
                "panel_template",
            )
    return safe_split_template(), "safe"


_SPLIT_MATCHERS = ("domain", "ip", "protocol")


def _direct_split_rule(rule: dict[str, Any]) -> bool:
    """Only what the panel template sends direct by an actual matcher: a whole-network rule,
    a block list or a rule into a proxy has no business steering a router's every client."""
    return rule.get("outboundTag") == "direct" and any(rule.get(k) for k in _SPLIT_MATCHERS)


# The agent's clients'-path probe (cwtest-routed, agent.sh) asks this address-echo service which
# IP the clients exit from. Full split templates send domain:ipify.org direct, which would make
# the probe report «VPN doesn't work for the devices» on a healthy router — so the probe's host
# always goes through the balancer, ahead of the template's own rules.
_ROUTED_PROBE_RULE: dict[str, Any] = {
    "type": "field",
    "domain": ["full:api.ipify.org"],
    "balancerTag": "balancer",
}


# Smart-TV platforms check the viewer's country by IP before an app may start. Field (LG webOS,
# 06.12): with these hosts leaving through a foreign server, every app — Okko, Кион, even YouTube
# — answered «Это приложение или сервис пока не доступны в Вашей стране». Only the platforms'
# own services go direct; the apps' traffic still follows the split (YouTube via VPN).
_TV_PLATFORM_RULE: dict[str, Any] = {
    "type": "field",
    "domain": [
        # LG webOS
        "domain:lgtvsdp.com",
        "domain:lgappstv.com",
        "domain:lgtvcommon.com",
        "domain:lgsmartad.com",
        "domain:lge.com",
        "domain:lgthinq.com",
        # Samsung Tizen (Smart Hub)
        "domain:samsungcloudsolution.com",
        "domain:samsungcloudsolution.net",
        "domain:samsungcloud.tv",
        "domain:samsungcloudcdn.com",
        "domain:samsungosp.com",
        "domain:samsungqbe.com",
        "domain:samsungotn.net",
        "domain:samsungrm.net",
        "domain:samsungacr.com",
        "domain:samsungads.com",
        "domain:samsungapps.com",
        "domain:samsungelectronics.com",
    ],
    "outboundTag": "direct",
}


def probe_through_vpn(template: RoutingTemplate) -> RoutingTemplate:
    """``template`` with the clients'-path probe's host pinned to the balancer, first, then the
    smart-TV platforms' region checks sent direct."""
    return replace(template, rules=(_ROUTED_PROBE_RULE, _TV_PLATFORM_RULE, *template.rules))


# --- «Устройства без VPN» (agent v9) ----------------------------------------------------------
# The agent lists the home's devices only when asked (X-Lan-Scan: 1 on /config): while the
# customer has the block open in the cabinet (LAN_WANT_SECONDS after the last look) or while some
# device is picked (its address must be followed). The list itself is kept in redis for
# LAN_LIST_SECONDS; the database holds only the picked devices (RouterDevice.lan_bypass).
LAN_AGENT_VERSION = 9
LAN_WANT_SECONDS = 3600
LAN_LIST_SECONDS = 3600


def lan_supported(device: RouterDevice) -> bool:
    return _reported_agent_version(device) >= LAN_AGENT_VERSION


async def lock_device(uow: Any, device_id: int) -> RouterDevice | None:
    """The router's row locked until the transaction ends: a heartbeat following addresses and a
    «Сохранить» both rewrite lan_bypass, and neither may undo the other. Must be the first read
    of that row in the transaction. (No-op on SQLite.)"""
    device: RouterDevice | None = await uow.session.get(
        RouterDevice, device_id, with_for_update=True
    )
    return device


async def forget_lan(container: AppContainer, device_id: int) -> None:
    """A revoked or deleted router: its home's device list goes at once, not in an hour."""
    try:
        await container.redis.delete(f"agent:lan:{device_id}", f"agent:lanwant:{device_id}")
    except Exception:
        log.warning("agent: lan list not dropped", device_id=device_id)


async def request_lan_scan(container: AppContainer, device_id: int) -> None:
    await _redis_set(container, f"agent:lanwant:{device_id}", "1", LAN_WANT_SECONDS)


async def lan_block_open(container: AppContainer, device_id: int) -> bool:
    """The customer looked at «Устройства без VPN» within the last hour."""
    return bool(await _redis_get(container, f"agent:lanwant:{device_id}"))


async def lan_scan_wanted(container: AppContainer, device: RouterDevice) -> bool:
    if device.lan_bypass:  # picked devices: their addresses must be followed
        return True
    return await lan_block_open(container, device.id)


async def lan_report(container: AppContainer, device_id: int) -> dict[str, Any] | None:
    """The router's latest device list ({at, source, items, router_ips}) or None."""
    raw = await _redis_get(container, f"agent:lan:{device_id}")
    try:
        value = json.loads(raw) if raw else None
    except ValueError:
        return None
    return value if isinstance(value, dict) and isinstance(value.get("items"), list) else None


def mask_lan(view: dict[str, Any]) -> dict[str, Any]:
    """The same block for a read-only AI key or a demo session: which devices there are and what
    is picked, without the home's device names and full MACs."""
    items = [
        {**i, "name": "***" if i["name"] else "", "mac": f"**:**:**:**:{i['mac'][-5:]}"}
        for i in view["items"]
    ]
    return {**view, "items": items}


def lan_view(device: RouterDevice, report: dict[str, Any] | None) -> dict[str, Any]:
    """The block's content: the router's latest list with the picked devices ticked, plus the
    picked ones the list doesn't show right now (switched off). Names are plain text — the
    pages render them as text, never as HTML."""
    picked = {e["mac"]: e for e in router_lan.entries(device.lan_bypass)}
    items: list[dict[str, Any]] = []
    for i in (report or {}).get("items") or []:
        items.append(
            {
                "mac": i["mac"],
                "name": i["name"] or (picked[i["mac"]]["name"] if i["mac"] in picked else ""),
                "ip": i["ip"],
                "online": bool(i["active"]),
                "random_mac": router_lan.is_random_mac(i["mac"]),
                "selected": i["mac"] in picked,
            }
        )
    listed = {i["mac"] for i in items}
    for mac, e in picked.items():
        if mac not in listed:
            items.append(
                {
                    "mac": mac,
                    "name": e["name"],
                    "ip": e["ip"],
                    "online": False,
                    "random_mac": router_lan.is_random_mac(mac),
                    "selected": True,
                }
            )
    return {
        "supported": lan_supported(device),
        "listed_at": (report or {}).get("at"),
        "items": items,
        # IPv6 in the home network: the rule matches IPv4 only (see the block's hint).
        "ipv6": str((device.diagnostics or {}).get("lan_ipv6") or "") == "on",
    }


async def pulse_targets(container: AppContainer) -> list[dict[str, str]]:
    async with container.uow() as uow:
        raw = await container.bot_config.value(uow, "GAME_PULSE_TARGETS")
    return game_pulse.parse_targets(raw)


async def _pulse_settings(container: AppContainer, device_id: int) -> dict[str, Any]:
    enabled = device_id in await pulse_device_ids(container)
    return game_pulse.agent_settings(enabled, await pulse_targets(container) if enabled else [])


def _pulse_revision(settings: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()[:12]


async def _redis_json_list(container: AppContainer, key: str) -> list[Any]:
    raw = await _redis_get(container, key)
    try:
        value = json.loads(raw) if raw else []
    except ValueError:
        return []
    return value if isinstance(value, list) else []


async def agent_events(container: AppContainer, device_id: int) -> list[dict[str, Any]]:
    """The agent's journal (config applied, watchdog, self-update…), oldest first."""
    return await _redis_json_list(container, f"agent:events:{device_id}")


async def pulse_runs(container: AppContainer, device_id: int) -> list[dict[str, Any]]:
    return await _redis_json_list(container, f"agent:pulse:{device_id}")


async def _store_events_and_pulse(
    container: AppContainer, device_id: int, events: Any, pulse: Any
) -> None:
    now = dt.datetime.now(dt.UTC).timestamp()
    if isinstance(events, list) and events:
        stored = await agent_events(container, device_id)
        merged = game_pulse.merge_events(stored, events, now)
        if merged != stored:  # usually the same 20 lines again: nothing to write
            await _redis_set(
                container,
                f"agent:events:{device_id}",
                json.dumps(merged, ensure_ascii=False),
                game_pulse.EVENTS_TTL_SECONDS,
            )
    # Pulse only from routers it's switched on for, only for the current targets.
    if isinstance(pulse, dict) and device_id in await pulse_device_ids(container):
        targets = {t["id"] for t in await pulse_targets(container)}
        runs = game_pulse.append_pulse(await pulse_runs(container, device_id), pulse, now, targets)
        await _redis_set(
            container,
            f"agent:pulse:{device_id}",
            json.dumps(runs, separators=(",", ":")),
            game_pulse.PULSE_TTL_SECONDS,
        )


async def require_device(
    authorization: str | None = Header(None),
    container: AppContainer = Depends(get_container),
) -> RouterDevice:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "missing bearer token")
    token = authorization.removeprefix("Bearer ").strip()
    if not token:
        raise HTTPException(401, "missing bearer token")
    async with container.uow() as uow:
        device = await uow.router_devices.by_token_hash(_hash_token(token))
    if device is None:
        raise HTTPException(401, "unknown token")
    if device.status is RouterDeviceStatus.REVOKED:
        raise HTTPException(403, "device revoked")
    return device


@router.get("/agent.sh", response_class=PlainTextResponse)
async def agent_script() -> str:
    """Public: the script holds no secrets — the token lives only in the router's agent.conf."""
    return _read_script("agent.sh")


@router.get("/install.sh", response_class=PlainTextResponse)
async def install_script() -> str:
    return _read_script("install.sh")


@router.get("/whoami")
async def whoami(
    device: RouterDevice = Depends(require_device),
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    """Token check for the installer — no rate limit, so it doesn't eat the agent's first
    /config poll; tells the technician which customer this router is being set up for."""
    async with container.uow() as uow:
        sub = await uow.subscriptions.get(device.subscription_id)
        owner = await uow.users.get(sub.user_id) if sub else None
    client = None
    if owner is not None:
        client = (f"@{owner.username}" if owner.username else owner.first_name or owner.email) or (
            str(owner.telegram_id) if owner.telegram_id else None
        )
    return {
        "id": device.id,
        "label": device.label,
        "client": client,
        "xray_version": ROUTER_XRAY_VERSION,
    }


@router.get("/config")
async def get_config(
    response: Response,
    if_none_match: str | None = Header(None, alias="If-None-Match"),
    device: RouterDevice = Depends(require_device),
    container: AppContainer = Depends(get_container),
) -> Any:
    if not await _rate_limit_ok(container, f"agent:cfg:{device.id}", _CONFIG_RATE_LIMIT_SECONDS):
        raise HTTPException(429, "too many requests")

    async with container.uow() as uow:
        sub = await uow.subscriptions.get(device.subscription_id)
        if sub is None:
            raise HTTPException(404, "subscription not found")
        owner = await uow.users.get(sub.user_id)

    panel_ref = sub.panel_ref
    vless_uuid = ""
    hosts: list[Any] = []
    all_hosts: list[Any] = []
    template: RoutingTemplate | None = None
    split_source = "subscription"
    payload: Any = None
    user_squads: tuple[str, ...] = ()
    if panel_ref is not None:
        # Same telegram_id-attachment every other panel_ref caller needs (see client.py's
        # _v3_id): a uuid/short_id-only ref can't resolve on a v3 panel without it.
        panel_ref = replace(panel_ref, telegram_id=owner.telegram_id if owner else None)
        try:
            panel_user = await container.remnawave_client.get_user(panel_ref)
            all_hosts = await container.remnawave_client.get_hosts()
        except Exception as exc:
            log.warning("agent config: panel unavailable", device_id=device.id, error=str(exc))
            raise HTTPException(503, "panel temporarily unavailable") from exc
        vless_uuid = (panel_user.vless_uuid if panel_user else None) or ""
        user_squads = tuple(panel_user.internal_squads) if panel_user else ()
        payload = await _subscription_payload(
            container, sub.id, panel_user.subscription_url if panel_user else None
        )
        if payload and is_stub_subscription(payload):
            # A stub's routing/DNS aren't the customer's template — field: a router took them,
            # its own probes passed, and its clients couldn't open any page. Routers in the
            # panel-split rollout take the full rules from the panel's own template instead.
            template, split_source = await _stub_split(container, device.id)
        else:
            template = routing_template_from_subscription(payload) if payload else None
    # What the card counts: the template's own rules, not the probe rule added below.
    split_rules = len(template.rules) if template else 0
    if template is not None and split_source != "safe":
        # Not on the built-in split: its few rules can't catch the probe's host, and routers
        # outside the rollout keep the very config (and ETag) they had.
        template = probe_through_vpn(template)

    # Servers come from the customer's own subscription (the exact outbounds their Happ uses,
    # and only servers their squads grant). Rebuilding from panel host data is the fallback for
    # when the subscription page can't be read at all.
    # With a HWID device limit on, Remnawave answers a request without a device id (ours — a
    # router must not take one of the customer's device slots) with an «App not supported»
    # stub: routing and DNS intact, but no servers. Then the servers are built from panel data
    # (proven on a live router) and checked against the customer's squads directly.
    sub_proxies = real_subscription_proxies(
        proxies_from_subscription(payload) if payload else [], all_hosts
    )
    subscription_outbounds = None
    eligible = await _eligible_hosts(container)
    now = dt.datetime.now(dt.UTC)
    is_auto = device.mode is RouterDeviceMode.AUTO
    if (
        is_auto
        and device.pinned_host_uuid
        and not pin_still_allowed(device.pinned_host_uuid, all_hosts, eligible, user_squads)
    ):
        # The location left the allowlist (or the customer's plan no longer grants it): the
        # router returns to «Авто» here, in one place, instead of on every read of the pin.
        async with container.uow() as uow:
            fresh_device = await uow.router_devices.get(device.id)
            if fresh_device is not None:
                fresh_device.pinned_host_uuid = None
                await uow.commit()
        log.info("router location unpinned", device_id=device.id)
        device.pinned_host_uuid = None
    # Static on purpose: see location_hosts() — this set must not depend on the current primary.
    locations = location_hosts(all_hosts, eligible, user_squads)
    by_uuid = {h.uuid: h for h in all_hosts}
    hosts = [
        by_uuid[u]
        for u in effective_assignment(
            device.pinned_host_uuid if is_auto else None,
            device.primary_host_uuid,
            device.backup_host_uuid,
            [h.uuid for h in locations],
        )
        if u and u in by_uuid
    ]
    if sub_proxies:
        pick = select_subscription_outbounds(
            sub_proxies, hosts, preferred=[h for h in all_hosts if h.uuid in eligible]
        )
        subscription_outbounds = pick.outbounds
        info: dict[str, Any] = {
            "source": "subscription",
            "servers": pick.servers,
            "warning": pick.warning,
            "tags": pick.tags,
        }
        # The tags really in the config: a server substituted for one outside the customer's
        # squads is scored as itself, not left without a score.
        proxy_hosts = dict(pick.hosts)
    else:
        hosts, squad_warning = hosts_within_squads(
            hosts, user_squads, [h for h in all_hosts if h.uuid in eligible]
        )
        info = {
            "source": "panel",
            "servers": [h.remark for h in hosts],
            "tags": {f"proxy-{h.uuid[:8]}": h.remark for h in hosts},
            "warning": squad_warning,
        }
        proxy_hosts = {proxy_tag(h.uuid): h.uuid for h in hosts}
    info["split_rules"] = split_rules
    info["split_source"] = split_source

    # AUTO routers: a light probe through every location, so the heartbeat can move the router
    # to what works best from its ISP (autotune()) and the cabinet can show a ping per location.
    candidates: list[Any] = locations if is_auto else []
    info["tag_hosts"] = {
        **proxy_hosts,
        **{candidate_tag(h.uuid): h.uuid for h in candidates},
    }
    info["tags"] = {
        **(info.get("tags") or {}),
        **{candidate_tag(h.uuid): h.remark for h in candidates},
    }
    live = subscription_live(sub)
    if not live:
        info = {"source": "none", "servers": [], "warning": "Подписка не активна — VPN выключен."}
    await _redis_set(
        container, f"agent:cfginfo:{device.id}", json.dumps(info, ensure_ascii=False), 86400
    )

    config = build_outbounds(
        hosts,
        vless_uuid=vless_uuid,
        subscription_active=live,
        template=template,
        subscription_outbounds=subscription_outbounds,
        candidates=candidates,
        direct_mode=device_is_direct(device, now),
        bypass_sources=router_lan.bypass_ips(device.lan_bypass),
    )
    etag = config_etag(config)
    rev = device_revision(device, await revision_stamp(container, eligible), now)
    advertised = await advertised_agent_version(container, device)
    # v7 agents re-read /pulse when this changes, so switching the pulse on in the card takes
    # effect on the next poll instead of within the hour. Never allowed to cost the config.
    try:
        pulse_rev = _pulse_revision(await _pulse_settings(container, device.id))
    except Exception:
        log.warning("agent config: pulse revision unavailable", device_id=device.id)
        pulse_rev = ""
    # Agent v9 lists the home's devices only on this «1»; older agents ignore the header.
    lan_scan = "1" if await lan_scan_wanted(container, device) else "0"

    if if_none_match and if_none_match.strip('"') == etag:
        # Writes only when the revision moved: a 304 is the usual answer and must stay free.
        if device.config_rev != rev:
            async with container.uow() as uow:
                fresh = await uow.router_devices.get(device.id)
                if fresh is not None:
                    fresh.config_rev = rev
                    await uow.commit()
        return Response(
            status_code=304,
            headers={
                "X-Agent-Version": advertised,
                "X-Pulse-Rev": pulse_rev,
                "X-Config-Rev": rev,
                "X-Lan-Scan": lan_scan,
            },
        )

    async with container.uow() as uow:
        fresh = await uow.router_devices.get(device.id)
        if fresh is not None:
            fresh.config_etag = etag
            fresh.config_rev = rev
            await uow.commit()

    response.headers["ETag"] = f'"{etag}"'
    response.headers["X-Agent-Version"] = advertised
    response.headers["X-Pulse-Rev"] = pulse_rev
    response.headers["X-Config-Rev"] = rev
    response.headers["X-Lan-Scan"] = lan_scan
    return config


@router.get("/rev", response_class=PlainTextResponse)
async def config_revision_check(
    if_none_match: str | None = Header(None, alias="If-None-Match"),
    device: RouterDevice = Depends(require_device),
    container: AppContainer = Depends(get_container),
) -> Response:
    """Agent v8's once-a-minute question: has anything this router must react to changed? Reads
    the device row (already loaded for auth) and a cached revision_stamp() — no panel call
    and no DB write — so polling this every minute stays cheap. 304 = nothing to do; 200 = the
    agent fetches /config as usual. Older agents never call it and pick changes up from /config
    on their 5-minute cycle."""
    if not await _rate_limit_ok(container, f"agent:rev:{device.id}"):
        raise HTTPException(429, "too many requests")
    rev = device_revision(device, await _cached_revision_stamp(container))
    if if_none_match and if_none_match.strip('"') == rev:
        return Response(status_code=304, headers={"X-Config-Rev": rev})
    return PlainTextResponse(rev, headers={"X-Config-Rev": rev})


@router.get("/pulse")
async def pulse_settings(
    device: RouterDevice = Depends(require_device),
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    """Game pulse settings for this router (agent v7): off -> no targets, nothing measured."""
    if not await _rate_limit_ok(container, f"agent:pulsecfg:{device.id}"):
        raise HTTPException(429, "too many requests")
    return await _pulse_settings(container, device.id)


# --- self-test support ------------------------------------------------------------------

# Random (incompressible) bytes: big enough to cross the ~16 KB point where some Russian ISPs
# freeze connections to foreign hosts, which small probes would never notice.
_PROBE_BLOB = os.urandom(256 * 1024)


def _caller_ip(request: Request) -> str:
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    return forwarded or (request.client.host if request.client else "")


@router.get("/ip", response_class=PlainTextResponse)
async def whats_my_ip(request: Request, _device: RouterDevice = Depends(require_device)) -> str:
    """Where the agent's probe came out: the router's ISP address when sent direct, the VPN
    node's address when sent through a server — the one fact that says whether VPN works."""
    return _caller_ip(request)


@router.get("/probe")
async def probe_blob(_device: RouterDevice = Depends(require_device)) -> Response:
    return Response(
        _PROBE_BLOB,
        media_type="application/octet-stream",
        headers={"Cache-Control": "no-store"},
    )


def subscription_live(sub: Any) -> bool:
    """Paid/trial and not past its end date. The stored status flips a little after the
    panel expires a user (webhook / sweep); in between the panel already rejects the UUID, so
    the end date is checked directly — field: a trial ended, the node cut every connection,
    and the router still got a VPN config and a red «all servers down»."""
    if sub is None or not sub.status.is_usable:
        return False
    expire_at = sub.expire_at
    if expire_at is None:
        return True
    if expire_at.tzinfo is None:
        expire_at = expire_at.replace(tzinfo=dt.UTC)
    return expire_at > dt.datetime.now(dt.UTC)


def vpn_verdict(
    diagnostics: dict[str, Any] | None,
    isp_ip: str | None = None,
    sub_live: bool | None = None,
    *,
    direct_mode: bool = False,
) -> dict[str, Any] | None:
    """Plain-language verdict from the agent's self-test (agent v3+), or None without one.

    ``ok``      — traffic through the balancer exits via a VPN server, big downloads pass;
    ``direct``  — the probe got out, but with the router's own address: every server failed and
                  the balancer fell back to direct (VPN silently off);
    ``slow``    — exits via VPN, but large transfers stall (ISP throttling to that server);
    ``fail``    — nothing passes through the balancer at all;
    ``unknown`` — the balancer passed, but its exit address can't be tied to a server and the
                  router's own address is unknown, so "works" can't be confirmed;
    ``paused``  — the customer switched «Напрямую» on: VPN is off on purpose, nothing is broken.

    ``isp_ip`` (the router's address from its heartbeat) stands in for the direct probe's
    address when that probe itself failed — without either, a balancer that fell back to
    direct would otherwise read as "VPN works".
    """
    if sub_live is False:
        # Not a fault: unpaid means VPN off and plain internet (config routes direct).
        return {
            "state": "expired",
            "text": "Подписка закончилась — VPN выключен, интернет у клиента идёт напрямую",
            "exit_ip": "",
            "direct_ip": "",
            "routed": None,
            "servers": [],
            "candidates": [],
        }
    tests = (diagnostics or {}).get("self_test")
    by_name = {
        str(t.get("name")): t
        for t in (tests if isinstance(tests, list) else [])
        if isinstance(t, dict)
    }
    direct = by_name.get("direct") or {}
    balancer = by_name.get("balancer")
    servers = [t for name, t in by_name.items() if name.startswith("proxy-")]
    candidates = [t for name, t in by_name.items() if name.startswith(CANDIDATE_PREFIX)]
    direct_ip = str(direct.get("ip") or "")
    if direct_mode:
        # Not a fault: «direct» below would read as a broken VPN. The probes keep running, so
        # the per-server results stay useful on the card.
        return {
            "state": "paused",
            "text": "Клиент включил режим «Напрямую» — VPN намеренно выключен",
            "exit_ip": "",
            "direct_ip": direct_ip,
            "routed": None,
            "servers": servers,
            "candidates": candidates,
        }
    if not isinstance(tests, list) or not tests:
        return None
    own_ip = direct_ip or str(isp_ip or "")
    server_ips = {str(t.get("ip")) for t in servers if t.get("ok") and t.get("ip")}
    if balancer is None:
        return {"state": "none", "text": "VPN-серверов в конфиге нет", "servers": servers}
    exit_ip = str(balancer.get("ip") or "")
    if not balancer.get("ok"):
        state, text = "fail", f"VPN не работает: {balancer.get('error') or 'нет ответа'}"
    elif (own_ip and exit_ip == own_ip) or (servers and not server_ips):
        # Same address as the router itself, or no single server passed while the balancer
        # did — either way it can only have gone out through the direct fallback.
        state = "direct"
        if server_ips:
            # Servers pass on their own, yet the balancer went direct: Xray's health check
            # judged them dead — a different fault from servers actually being down.
            text = (
                "VPN не работает: серверы отвечают, но Xray на роутере счёл их недоступными "
                f"и пускает трафик напрямую с адреса провайдера {own_ip or exit_ip}"
            )
        else:
            text = (
                "VPN не работает: все серверы недоступны, трафик идёт напрямую "
                f"с адреса провайдера {own_ip or exit_ip}"
            )
    elif not own_ip and exit_ip not in server_ips:
        state = "unknown"
        text = (
            f"VPN не проверен: выход {exit_ip} не совпадает ни с одним сервером, "
            "а адрес провайдера роутера неизвестен (прямой запрос не прошёл)"
        )
    elif balancer.get("big") and balancer.get("big") != "ok":
        state = "slow"
        text = (
            f"VPN подключается (выход {exit_ip}), но большие загрузки обрываются: {balancer['big']}"
        )
    else:
        state, text = "ok", f"VPN работает, выход через {exit_ip}"

    # Agent v4+: the probe that travels the clients' own path (split rules, DNS). It outranks
    # the server probes — field: those passed while no device on the network opened a page.
    routed = by_name.get("routed")
    try:
        agent_version = int(str((diagnostics or {}).get("agent_version") or "0"))
    except ValueError:
        agent_version = 0
    if agent_version < 4:
        # v3 probes every cwtest-* listener against our own .ru server, which the split rules
        # rightly send direct — its «routed» result reads as a leak. Seen once, during the
        # fleet's self-update to v4; only v4+ probes this path against a foreign address.
        routed = None
    if routed is not None and state in ("ok", "slow", "unknown"):
        routed_ip = str(routed.get("ip") or "")
        if not routed.get("ok"):
            state = "fail"
            text = (
                "Устройства в сети не выходят в интернет через роутер (серверы при этом "
                f"отвечают): {routed.get('error') or 'нет ответа'}"
            )
        elif own_ip and routed_ip == own_ip:
            state = "direct"
            text = (
                "VPN не работает для устройств в сети: их трафик идёт напрямую "
                f"с адреса провайдера {own_ip}"
            )
    return {
        "state": state,
        "text": text,
        "exit_ip": exit_ip,
        "direct_ip": direct_ip,
        "routed": routed,
        "servers": servers,
        "candidates": candidates,
    }


def _probe_scores(
    diagnostics: dict[str, Any] | None, tag_hosts: dict[str, str]
) -> dict[str, ProbeScore]:
    """The agent's per-server probes (assigned «proxy-*» and candidate «cand-*») keyed by host."""
    scores: dict[str, ProbeScore] = {}
    for t in (diagnostics or {}).get("self_test") or []:
        if not isinstance(t, dict):
            continue
        host_uuid = tag_hosts.get(str(t.get("name")))
        if not host_uuid:
            continue
        if host_uuid in scores and str(t.get("name")).startswith(CANDIDATE_PREFIX):
            # The same server's «proxy-*» probe carries the big-download check; agents below v8
            # also probe its «cand-*» twin (the static set includes the assigned servers).
            continue
        try:
            secs = float(t.get("secs") or "") if t.get("ok") else None
        except ValueError:
            secs = None
        big = str(t.get("big") or "")
        scores[host_uuid] = ProbeScore(
            host_uuid=host_uuid,
            ok=bool(t.get("ok")),
            secs=secs,
            big_ok=None if not big else big == "ok",
        )
    return scores


LOCATION_PINGS_TTL_SECONDS = 7 * 86400


async def location_pings(container: AppContainer, device_id: int) -> dict[str, dict[str, Any]]:
    """Per location: {host uuid: {ok, ms, at}} — the last measurement from this router."""
    raw = await _redis_get(container, f"agent:locpings:{device_id}")
    try:
        value = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


async def _store_location_pings(
    container: AppContainer, device_id: int, diagnostics: dict[str, Any] | None
) -> None:
    """Candidate probes run only every few cycles (agent v8), so unlike the self-test in
    ``diagnostics`` the last result per location is kept, with its time, between reports."""
    tag_hosts = (await config_info(container, device_id) or {}).get("tag_hosts") or {}
    tests = (diagnostics or {}).get("self_test")
    if not tag_hosts or not isinstance(tests, list):
        return
    known = set(tag_hosts.values())
    pings = {u: p for u, p in (await location_pings(container, device_id)).items() if u in known}
    at = dt.datetime.now(dt.UTC).isoformat()
    measured = False
    for t in tests:
        host_uuid = tag_hosts.get(str(t.get("name"))) if isinstance(t, dict) else None
        if not host_uuid:
            continue
        measured = True
        ms = None
        if t.get("ok"):
            try:
                secs = float(t.get("secs") or "")
            except (TypeError, ValueError):
                secs = math.nan
            ms = round(secs * 1000) if math.isfinite(secs) else None
        pings[host_uuid] = {"ok": bool(t.get("ok")), "ms": ms, "at": at}
    if measured:
        await _redis_set(
            container,
            f"agent:locpings:{device_id}",
            json.dumps(pings, separators=(",", ":")),
            LOCATION_PINGS_TTL_SECONDS,
        )


_PIN_DOWN_THROTTLE_SECONDS = 86400


async def _notify_pin_down(
    container: AppContainer, device_id: int, telegram_id: int, label: str, host_name: str
) -> None:
    """One heads-up a day: the pinned server failed, the balancer has already moved the home to
    the backup and comes back on its own. The pin itself stays."""
    try:
        first = await container.redis.set(
            f"agent:pin-down:{device_id}", "1", nx=True, ex=_PIN_DOWN_THROTTLE_SECONDS
        )
    except Exception:
        return  # without the throttle, silence beats a message every 5 minutes
    if not first:
        return
    await container.notifier.notify_user(
        telegram_id,
        f"⚠️ Сервер «{host_name}», выбранный для роутера «{label}», сейчас не работает. "
        "Интернет дома не пропал: роутер автоматически перешёл на резервный сервер и вернётся "
        "на выбранный, когда тот заработает. Другую локацию можно выбрать в разделе «Роутер».",
    )


async def autotune_note(container: AppContainer, device_id: int) -> dict[str, Any] | None:
    raw = await _redis_get(container, f"agent:tune:{device_id}")
    return json.loads(raw) if raw else None


async def _autotune_device(
    container: AppContainer, device_id: int, diagnostics: dict[str, Any] | None
) -> None:
    """Smart AUTO assignment from the router's own probes (owner's request): least-connections
    at creation knows nothing about the customer's ISP. See router_config.autotune()."""
    info = await config_info(container, device_id) or {}
    tag_hosts = info.get("tag_hosts") or {}
    scores = _probe_scores(diagnostics, tag_hosts)
    if not scores:
        return
    key = f"agent:tune:{device_id}"
    state = await autotune_note(container, device_id) or {}
    streaks: dict[str, int] = {
        u: (int((state.get("streaks") or {}).get(u, 0)) + 1 if not sc.healthy else 0)
        for u, sc in scores.items()
    }
    async with container.uow() as uow:
        device = await uow.router_devices.get(device_id)
        if device is None or device.mode is not RouterDeviceMode.AUTO:
            return
        # autotune only ever works out primary/backup; a pin is laid over them when the config
        # is built (effective_assignment), so it is not touched here whatever the probes say.
        pinned = device.pinned_host_uuid
        pin_down: tuple[int, str] | None = None
        if pinned and streaks.get(pinned, 0) >= 2:
            sub = await uow.subscriptions.get(device.subscription_id)
            owner = await uow.users.get(sub.user_id) if sub else None
            if owner is not None and owner.telegram_id:
                pin_down = (owner.telegram_id, device.label)
        decision = autotune(
            device.primary_host_uuid,
            device.backup_host_uuid,
            scores,
            streaks,
            tuned=bool(state.get("tuned")),
        )
        note = state.get("note")
        at = state.get("at")
        if decision is not None:
            names = info.get("tags") or {}

            def label(host_uuid: str | None) -> str:
                if not host_uuid:
                    return "нет"
                for tag, u in tag_hosts.items():
                    if u == host_uuid and tag in names:
                        sc = scores.get(host_uuid)
                        speed = f" ({sc.secs:.2f} с)" if sc and sc.secs is not None else ""
                        return f"{names[tag]}{speed}"
                return host_uuid[:8]

            changed = (decision.primary, decision.backup) != (
                device.primary_host_uuid,
                device.backup_host_uuid,
            )
            if changed:
                device.primary_host_uuid = decision.primary
                device.backup_host_uuid = decision.backup
                await uow.commit()
            note = (
                f"{decision.reason}. Основной: {label(decision.primary)}, "
                f"резервный: {label(decision.backup)}" + ("" if changed else " — без изменений")
            )
            at = dt.datetime.now(dt.UTC).isoformat()
            if changed:
                log.info("router autotune", device_id=device_id, reason=decision.reason)
    await _redis_set(
        container,
        key,
        json.dumps(
            {
                "tuned": bool(state.get("tuned")) or decision is not None,
                "streaks": streaks,
                "note": note,
                "at": at,
            },
            ensure_ascii=False,
        ),
        30 * 86400,
    )
    if pin_down is not None and pinned:
        name = (info.get("tags") or {}).get(proxy_tag(pinned)) or "выбранная локация"
        await _notify_pin_down(container, device_id, pin_down[0], pin_down[1], str(name))


async def _alert_on_vpn_change(
    container: AppContainer, device: RouterDevice, verdict: dict[str, Any] | None
) -> None:
    """One message to the «alerts» topic when a router's VPN breaks (confirmed by two reports
    in a row, so a restart's first seconds don't page anyone) and one when it recovers."""
    # «paused»: the customer's own «Напрямую» — not an outage, and any earlier streak is left as
    # it was so a router that really is broken still alerts when VPN comes back on.
    if verdict is None or verdict["state"] in ("none", "unknown", "expired", "paused"):
        return
    key = f"agent:vpn:{device.id}"
    prev_raw = await _redis_get(container, key)
    prev = json.loads(prev_raw) if prev_raw else {"state": None, "bad": 0, "alerted": False}
    bad = verdict["state"] != "ok"
    streak = int(prev.get("bad") or 0) + 1 if bad else 0
    alerted = bool(prev.get("alerted"))
    text = None
    if bad and streak >= 2 and not alerted:
        text = f"🔴 Роутер «{device.label}»: {verdict['text']}"
        alerted = True
    elif not bad and alerted:
        text = f"🟢 Роутер «{device.label}»: {verdict['text']}"
        alerted = False
    await _redis_set(
        container,
        key,
        json.dumps({"state": verdict["state"], "bad": streak, "alerted": alerted}),
        7 * 86400,
    )
    if text:
        from src.infrastructure.services.reports import send_topic_report

        try:
            await send_topic_report(container, "alerts", text)
        except Exception:
            log.warning("agent: vpn alert not delivered", device_id=device.id)


@router.post("/heartbeat", status_code=204)
async def heartbeat(
    # Loose by design — the installer/agent script (stage 6/7) isn't finalized yet, and this
    # endpoint's only job is to store whatever the agent reports, not validate a fleet-wide
    # schema no device exists yet to have gotten wrong.
    body: dict[str, Any],
    device: RouterDevice = Depends(require_device),
    container: AppContainer = Depends(get_container),
) -> None:
    if not await _rate_limit_ok(container, f"agent:hb:{device.id}"):
        raise HTTPException(429, "too many requests")
    # Agent v9: the home's devices, sent only when /config asked for them.
    lan_raw = body.get("lan_devices")
    lan_open = lan_raw is not None and await lan_block_open(container, device.id)
    lan: dict[str, Any] | None = None
    async with container.uow() as uow:
        fresh = (
            await lock_device(uow, device.id)
            if lan_raw is not None
            else await uow.router_devices.get(device.id)
        )
        if fresh is None:
            return
        fresh.last_seen_at = dt.datetime.now(dt.UTC)
        xray_running = body.get("xray_running")
        fresh.status = (
            RouterDeviceStatus.OFFLINE if xray_running is False else RouterDeviceStatus.ONLINE
        )
        if body.get("xray_version") is not None:
            fresh.xray_version = str(body["xray_version"])[:32]
        if body.get("active_outbound") is not None:
            fresh.active_outbound = str(body["active_outbound"])[:64]
        if body.get("external_ip") is not None:
            fresh.external_ip = str(body["external_ip"])[:45]
        last_error = body.get("last_error")
        fresh.last_error = str(last_error)[:_LAST_ERROR_MAX] if last_error else None
        diagnostics = body.get("diagnostics")
        stored = isinstance(diagnostics, dict) and len(json.dumps(diagnostics)) <= _DIAGNOSTICS_MAX
        if stored:
            fresh.diagnostics = diagnostics
        if lan_open or (lan_raw is not None and fresh.lan_bypass):
            lan = router_lan.parse_report(lan_raw)
        if lan is not None and fresh.lan_bypass:
            # The selection — and with it the config revision, i.e. an Xray restart — only
            # changes when a picked device's address really moved.
            refreshed = router_lan.refresh_bypass(fresh.lan_bypass, lan)
            if refreshed != fresh.lan_bypass:
                fresh.lan_bypass = refreshed
        await uow.commit()
        live = subscription_live(await uow.subscriptions.get(fresh.subscription_id))
    if lan is not None and lan_open:
        await _store_lan_report(container, device.id, lan)
    if stored:
        direct_on = device_is_direct(fresh)
        await _alert_on_vpn_change(
            container,
            fresh,
            vpn_verdict(diagnostics, fresh.external_ip, live, direct_mode=direct_on),
        )
        if not direct_on:
            await _autotune_device(container, device.id, diagnostics)
        await _store_location_pings(container, device.id, diagnostics)
    # Agent v7: event journal + game pulse (top level; inside diagnostics also accepted).
    # Older agents send neither — nothing changes for them.
    extra = diagnostics if isinstance(diagnostics, dict) else {}
    await _store_events_and_pulse(
        container,
        device.id,
        body.get("events", extra.get("events")),
        body.get("pulse", extra.get("pulse")),
    )


async def _store_lan_report(
    container: AppContainer, device_id: int, report: dict[str, Any]
) -> None:
    """Keeps the list for the cabinet: redis, an hour, and only while the customer looks at it —
    with devices picked the router reports every 5 minutes, but the list of the whole home isn't
    kept for that."""
    stored = {"at": dt.datetime.now(dt.UTC).isoformat(), **report}
    await _redis_set(
        container,
        f"agent:lan:{device_id}",
        json.dumps(stored, ensure_ascii=False, separators=(",", ":")),
        LAN_LIST_SECONDS,
    )


@router.post("/install-report", status_code=204)
async def install_report(
    body: dict[str, Any],
    device: RouterDevice = Depends(require_device),
    container: AppContainer = Depends(get_container),
) -> None:
    """Preflight/install result from the installer script (stage 7) — stored as-is so an admin
    can see what a technician's install actually did without visiting the router."""
    async with container.uow() as uow:
        fresh = await uow.router_devices.get(device.id)
        if fresh is None:
            return
        fresh.install_report = body
        if fresh.status is RouterDeviceStatus.PENDING:
            fresh.status = RouterDeviceStatus.ONLINE
        fresh.last_seen_at = dt.datetime.now(dt.UTC)
        await uow.commit()
