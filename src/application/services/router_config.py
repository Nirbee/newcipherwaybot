"""Router config generator — pure function, no HTTP/DB, easy to test in isolation.

Builds the Xray outbounds/observatory/routing a router's agent applies, from an already-
resolved small set of candidate hosts. Deciding WHICH hosts a given router gets to choose
between (RouterDevice.primary_host_uuid / backup_host_uuid — a least-connections sweep in AUTO
mode, an admin pin in FORCE mode) is the caller's job, not this module's: this only turns an
already-decided candidate set into a working config. Keeping that decision out of here is what
keeps this a pure, trivially-testable function.
"""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from typing import Any

from src.application.dto.panel import PanelHost
from src.application.services.router_lan import bypass_rule

_VISION_FLOW = "xtls-rprx-vision"
# Reality+vision only applies to the tcp transport — Xray >=25.x renamed it "raw"; both
# spellings have been observed live on the same panel (see RemnawaveClient.get_hosts()).
_TCP_LIKE_NETWORKS = {"tcp", "raw"}

_DIRECT: dict[str, Any] = {"tag": "direct", "protocol": "freedom"}
_BLOCK: dict[str, Any] = {"tag": "block", "protocol": "blackhole"}
_BALANCER_TAG = "balancer"
_NON_PROXY_PROTOCOLS = {"freedom", "blackhole", "dns", "loopback"}
# Loopback SOCKS inbounds for the agent's self-test: one per proxy outbound (is THIS server
# reachable and passing traffic?) plus one through the balancer (where does real traffic exit?).
# Routed first, so no split-tunnel rule can send a probe direct.
TEST_BALANCER_PORT = 10869
TEST_PORT_BASE = 10870
# A probe that gets NO routing rule of its own, so it travels exactly the path a LAN device's
# traffic does (split rules, domain strategy, DNS). The per-server/balancer probes skip all of
# that — a router once reported «VPN works» while its clients couldn't open a single page.
TEST_ROUTED_PORT = 10868
_TEST_TAG_PREFIX = "cwtest-"

# Split rules used when the subscription only returns Remnawave's «App not supported» stub
# (HWID limit on, our request has no device id): the stub's routing/DNS are not the customer's
# real template and must not steer a router. Local networks and Russian TLDs go direct,
# everything else through the VPN; no DNS override, no domain strategy (fewest moving parts).
SAFE_SPLIT_RULES: tuple[dict[str, Any], ...] = (
    {
        "type": "field",
        "ip": [
            "10.0.0.0/8",
            "172.16.0.0/12",
            "192.168.0.0/16",
            "127.0.0.0/8",
            "169.254.0.0/16",
            "100.64.0.0/10",
            "fc00::/7",
            "fe80::/10",
        ],
        "outboundTag": "direct",
    },
    {
        "type": "field",
        "domain": ["domain:ru", "domain:su", "domain:xn--p1ai"],
        "outboundTag": "direct",
    },
)


def is_stub_subscription(payload: Any) -> bool:
    """Remnawave's placeholder answer («App not supported» / HWID) instead of a real
    subscription."""
    configs = payload if isinstance(payload, list) else [payload]
    return any(
        isinstance(c, dict) and "not supported" in str(c.get("remarks") or "").lower()
        for c in configs
    )


def safe_split_template() -> RoutingTemplate:
    return RoutingTemplate(rules=SAFE_SPLIT_RULES, fallback_tag="direct")


@dataclass(frozen=True, slots=True)
class RoutingTemplate:
    """Split-tunnel rules lifted from the Xray-JSON subscription Happ receives, already
    retargeted at this router config's own tags (``direct``/``block``/``balancer``)."""

    rules: tuple[dict[str, Any], ...]
    fallback_tag: str | None = None
    domain_strategy: str | None = None
    domain_matcher: str | None = None
    dns: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "rules": list(self.rules),
            "fallback_tag": self.fallback_tag,
            "domain_strategy": self.domain_strategy,
            "domain_matcher": self.domain_matcher,
            "dns": self.dns,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RoutingTemplate:
        return cls(
            rules=tuple(data.get("rules") or ()),
            fallback_tag=data.get("fallback_tag"),
            domain_strategy=data.get("domain_strategy"),
            domain_matcher=data.get("domain_matcher"),
            dns=data.get("dns"),
        )


def routing_template_from_subscription(payload: Any) -> RoutingTemplate | None:
    """``payload`` is a Remnawave Xray-JSON subscription (a list of full client configs, or a
    single one). Rules sending traffic to a proxy outbound or balancer are retargeted at the
    router's balancer; rules to freedom/blackhole outbounds keep going direct/block. Rules
    keyed on ``inboundTag`` are dropped (client-app inbounds don't exist on a router), as are
    rules to outbounds this config has no counterpart for (e.g. a ``dns-out``)."""
    configs = payload if isinstance(payload, list) else [payload]
    config = next((c for c in configs if isinstance(c, dict) and c.get("routing")), None)
    if config is None or not isinstance(config["routing"], dict):
        return None
    routing: dict[str, Any] = config["routing"]

    tag_map: dict[str, str] = {"direct": "direct", "block": "block"}
    proxy_tags: set[str] = set()
    for ob in config.get("outbounds") or []:
        if not isinstance(ob, dict) or not ob.get("tag"):
            continue
        protocol = ob.get("protocol")
        if protocol == "freedom":
            tag_map[ob["tag"]] = "direct"
        elif protocol == "blackhole":
            tag_map[ob["tag"]] = "block"
        elif protocol not in _NON_PROXY_PROTOCOLS:
            proxy_tags.add(ob["tag"])

    balancers = [b for b in routing.get("balancers") or [] if isinstance(b, dict)]
    fallback = next((b.get("fallbackTag") for b in balancers if b.get("fallbackTag")), None)

    rules: list[dict[str, Any]] = []
    for rule in routing.get("rules") or []:
        if not isinstance(rule, dict) or rule.get("inboundTag"):
            continue
        out_tag = rule.get("outboundTag")
        base = {k: v for k, v in rule.items() if k not in ("outboundTag", "balancerTag")}
        if rule.get("balancerTag") or out_tag in proxy_tags or str(out_tag).startswith("proxy"):
            rules.append({**base, "balancerTag": _BALANCER_TAG})
        elif out_tag in tag_map:
            rules.append({**base, "outboundTag": tag_map[out_tag]})

    dns = config.get("dns") if isinstance(config.get("dns"), dict) else None
    return RoutingTemplate(
        rules=tuple(rules),
        fallback_tag=tag_map.get(fallback) if fallback else None,
        domain_strategy=routing.get("domainStrategy"),
        domain_matcher=routing.get("domainMatcher"),
        dns=dns,
    )


def build_outbounds(
    hosts: Sequence[PanelHost],
    *,
    vless_uuid: str,
    subscription_active: bool,
    template: RoutingTemplate | None = None,
    subscription_outbounds: Sequence[dict[str, Any]] | None = None,
    candidates: Sequence[PanelHost] = (),
    direct_mode: bool = False,
    bypass_sources: Sequence[str] = (),
) -> dict[str, Any]:
    """``hosts`` must already be the small candidate set picked for ONE router (its primary +
    optional backup) — never a whole squad.

    An unpaid subscription and "no eligible candidate hosts at all" (e.g. the admin's
    eligible-hosts allowlist is empty) both collapse to the same output: freedom-only, no proxy
    outbounds — so the customer keeps a working (if unprotected) connection instead of losing
    internet outright. Telling those two cases apart for alerting is the caller's job.

    ``template`` carries the admin's split-tunnel rules (RU services direct); without one,
    everything goes through the balancer.

    ``subscription_outbounds`` (see :func:`select_subscription_outbounds`) are the proxy
    outbounds exactly as the customer's Happ receives them — preferred over rebuilding them
    from panel host data, which can drift from what the node actually accepts.

    ``direct_mode`` is the customer's «Напрямую» switch: every client connection leaves direct,
    while the proxy outbounds, observatory and self-test ports stay exactly as they are — the
    agent keeps measuring, and turning VPN back on needs no other change.

    ``bypass_sources`` are the LAN addresses of the customer's «Устройства без VPN» (see
    router_lan): one rule sends everything from them direct, right after the self-test rules
    and before every rule of the split template (its block lists included). Not needed when
    everything goes direct anyway («Напрямую», no subscription), so it isn't added then.
    """
    proxies: list[dict[str, Any]] = []
    if subscription_active:
        if subscription_outbounds is not None:
            proxies = [copy.deepcopy(o) for o in subscription_outbounds]
        else:
            for host in hosts:
                if host.is_disabled or host.protocol != "vless":
                    continue
                outbound = _proxy_outbound(host, vless_uuid)
                if outbound is not None:
                    proxies.append(outbound)
    proxy_tags = [str(o["tag"]) for o in proxies if str(o.get("tag", "")).startswith("proxy-")]

    # AUTO routers also get a light probe through every allowlisted server («cand-*», the
    # static location set — see location_hosts()): never in the balancer or its health check,
    # only measured by the agent, so the server can move the router to whatever works best
    # from the customer's ISP (see autotune()) and show the customer a ping per location.
    cand_outbounds: list[dict[str, Any]] = []
    if subscription_active and proxy_tags:
        for host in candidates:
            if host.is_disabled or host.protocol != "vless":
                continue
            outbound = _proxy_outbound(host, vless_uuid)
            if outbound is not None:
                outbound["tag"] = candidate_tag(host.uuid)
                cand_outbounds.append(outbound)
    cand_tags = [str(o["tag"]) for o in cand_outbounds]

    config: dict[str, Any] = {"outbounds": [*proxies, *cand_outbounds, _DIRECT, _BLOCK]}
    if proxy_tags:
        # Server picked the (1-2) candidates; the router's own observatory/balancer only
        # needs to pick the better of THOSE by live ping — cheap even with just one candidate.
        # burstObservatory, not the plain one: the plain observatory marks a server dead on ONE
        # failed probe (5 s timeout) and keeps it dead until the next probe 5 minutes later —
        # a single hiccup on both servers sent every connection direct (VPN off) for minutes,
        # while both servers passed the agent's own self-test (field, router «TEST»). Here a
        # server is dead only when ALL of its last 3 pings failed (Xray: Alive = All != Fail),
        # each pinged ~once a minute with a 10 s timeout.
        config["burstObservatory"] = {
            "subjectSelector": ["proxy-"],
            "pingConfig": {
                "destination": "https://www.gstatic.com/generate_204",
                "interval": "1m",
                "sampling": 3,
                "timeout": "10s",
            },
        }
        balancer: dict[str, Any] = {
            "tag": _BALANCER_TAG,
            "selector": ["proxy-"],
            "strategy": _priority_strategy(proxy_tags),
        }
        routing: dict[str, Any] = {"balancers": [balancer]}
        rules: list[dict[str, Any]] = []
        if direct_mode:
            # Nothing of the split-tunnel template applies: no block lists, no VPN DNS.
            rules.append({"type": "field", "network": "tcp,udp", "outboundTag": "direct"})
        elif bypass_sources:
            rules.append(bypass_rule(bypass_sources))
        if not direct_mode and template is not None:
            rules.extend(template.rules)
            if template.fallback_tag:
                balancer["fallbackTag"] = template.fallback_tag
            if template.domain_strategy:
                routing["domainStrategy"] = template.domain_strategy
            if template.domain_matcher:
                routing["domainMatcher"] = template.domain_matcher
            if template.dns:
                config["dns"] = template.dns
        if not direct_mode:
            rules.append({"type": "field", "network": "tcp,udp", "balancerTag": _BALANCER_TAG})
        inbounds, test_rules = _self_test_plumbing([*proxy_tags, *cand_tags])
        config["inbounds"] = inbounds
        routing["rules"] = test_rules + rules
        config["routing"] = routing
    else:
        # «VPN off» (unpaid / no server) must still SAY where traffic goes. Without a routing
        # section of ours, XKeen's own 05_routing.json stays in force and sends everything to
        # its template proxy — field: a trial ran out and the router lost internet entirely,
        # its agent included, so the renewal could never reach it.
        config["routing"] = {
            "rules": [{"type": "field", "network": "tcp,udp", "outboundTag": "direct"}]
        }
    return config


# Weight that makes a backup lose to a live primary in practice. Xray's leastLoad ranks live
# servers by RTT deviation × sqrt(weight) (app/router/strategy_leastload.go): sqrt(1e10) = 1e5,
# so the backup is only picked while the primary is out of the health check — or jitters a
# hundred thousand times worse. Deviation is in nanoseconds, so it's never exactly 0.
_BACKUP_WEIGHT = 1e10


def _priority_strategy(proxy_tags: Sequence[str]) -> dict[str, Any]:
    """Primary first, backup only when the primary is down (owner's request: «основной» must
    mean it — leastPing kept sending traffic to whichever server pinged faster). The first tag
    is the primary; each further one weighs more. With none alive the balancer's fallbackTag
    (direct) still keeps the customer online."""
    costs = [
        {"regexp": False, "match": tag, "value": _BACKUP_WEIGHT * i}
        for i, tag in enumerate(proxy_tags)
        if i > 0
    ]
    settings: dict[str, Any] = {"expected": 1}
    if costs:
        settings["costs"] = costs
    return {"type": "leastLoad", "settings": settings}


def _self_test_plumbing(
    proxy_tags: Sequence[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    def socks(tag: str, port: int) -> dict[str, Any]:
        return {
            "tag": tag,
            "listen": "127.0.0.1",
            "port": port,
            "protocol": "socks",
            "settings": {"auth": "noauth", "udp": False},
        }

    inbounds = [
        socks(f"{_TEST_TAG_PREFIX}routed", TEST_ROUTED_PORT),  # no rule: the clients' path
        socks(f"{_TEST_TAG_PREFIX}balancer", TEST_BALANCER_PORT),
    ]
    rules: list[dict[str, Any]] = [
        {
            "type": "field",
            "inboundTag": [f"{_TEST_TAG_PREFIX}balancer"],
            "balancerTag": _BALANCER_TAG,
        }
    ]
    for i, tag in enumerate(proxy_tags):
        inbounds.append(socks(f"{_TEST_TAG_PREFIX}{tag}", TEST_PORT_BASE + i))
        rules.append(
            {"type": "field", "inboundTag": [f"{_TEST_TAG_PREFIX}{tag}"], "outboundTag": tag}
        )
    return inbounds, rules


# --- proxies straight from the customer's Xray-JSON subscription --------------------------


@dataclass(frozen=True, slots=True)
class SubscriptionProxy:
    """One server as the customer's Happ receives it: the proxy outbound plus any outbounds
    its ``sockopt.dialerProxy`` chain needs (e.g. a fragment dialer)."""

    remark: str
    address: str
    port: int
    outbound: dict[str, Any]
    chain: tuple[dict[str, Any], ...] = ()


def _endpoint(outbound: dict[str, Any]) -> tuple[str, int] | None:
    settings = outbound.get("settings") or {}
    for key in ("vnext", "servers"):
        items = settings.get(key)
        if isinstance(items, list) and items and isinstance(items[0], dict):
            first = items[0]
            if first.get("address"):
                return str(first["address"]), int(first.get("port") or 0)
    if settings.get("address"):  # Xray 25+ flat vless/vmess settings
        return str(settings["address"]), int(settings.get("port") or 0)
    return None


def _dialer(outbound: dict[str, Any]) -> str | None:
    sockopt = (outbound.get("streamSettings") or {}).get("sockopt") or {}
    value = sockopt.get("dialerProxy")
    return str(value) if value else None


def proxies_from_subscription(payload: Any) -> list[SubscriptionProxy]:
    """Every server in a Remnawave Xray-JSON subscription (a list of per-server client configs,
    or one config). Only servers the customer's squads actually grant appear there — which is
    exactly the set a router can use with this customer's UUID."""
    configs = payload if isinstance(payload, list) else [payload]
    out: list[SubscriptionProxy] = []
    seen: set[tuple[str, int]] = set()
    for config in configs:
        if not isinstance(config, dict):
            continue
        outbounds = [o for o in config.get("outbounds") or [] if isinstance(o, dict)]
        by_tag = {str(o["tag"]): o for o in outbounds if o.get("tag")}
        dialers = {d for d in (_dialer(o) for o in outbounds) if d}
        for ob in outbounds:
            if ob.get("protocol") in _NON_PROXY_PROTOCOLS or str(ob.get("tag")) in dialers:
                continue
            endpoint = _endpoint(ob)
            if endpoint is None or endpoint in seen:
                continue
            chain: list[dict[str, Any]] = []
            nxt = _dialer(ob)
            while nxt and nxt in by_tag and len(chain) < 3:
                chain.append(by_tag[nxt])
                nxt = _dialer(by_tag[nxt])
            seen.add(endpoint)
            out.append(
                SubscriptionProxy(
                    remark=str(config.get("remarks") or ob.get("tag") or ""),
                    address=endpoint[0],
                    port=endpoint[1],
                    outbound=ob,
                    chain=tuple(chain),
                )
            )
    return out


@dataclass(frozen=True, slots=True)
class SubscriptionPick:
    outbounds: list[dict[str, Any]]
    servers: list[str]  # human names, in priority order
    warning: str | None
    tags: dict[str, str]  # outbound tag -> human name (labels the agent's per-server probes)
    # outbound tag -> panel host uuid, for the servers that are known panel hosts (a substitute
    # included) — what the agent's probes are scored against.
    hosts: dict[str, str] = field(default_factory=dict)


def _tagged(sp: SubscriptionProxy, tag: str) -> list[dict[str, Any]]:
    """The proxy outbound under ``tag`` plus its renamed dialer chain (never ``proxy-*``, so
    the observatory/balancer selector doesn't mistake a fragment dialer for a server)."""
    ob = copy.deepcopy(sp.outbound)
    ob["tag"] = tag
    extra: list[dict[str, Any]] = []
    prev = ob
    for i, link in enumerate(sp.chain):
        renamed = copy.deepcopy(link)
        renamed["tag"] = f"cwdial-{tag.removeprefix('proxy-')}-{i}"
        sockopt = prev.setdefault("streamSettings", {}).setdefault("sockopt", {})
        sockopt["dialerProxy"] = renamed["tag"]
        extra.append(renamed)
        prev = renamed
    # A dialer this config doesn't carry would make xray refuse the whole file.
    last_sockopt = (prev.get("streamSettings") or {}).get("sockopt") or {}
    if last_sockopt.get("dialerProxy") and not str(last_sockopt["dialerProxy"]).startswith(
        "cwdial-"
    ):
        last_sockopt.pop("dialerProxy", None)
    return [ob, *extra]


def _fallback_tag(address: str, port: int) -> str:
    return "proxy-" + hashlib.sha256(f"{address}:{port}".encode()).hexdigest()[:8]


def select_subscription_outbounds(
    available: Sequence[SubscriptionProxy],
    assigned: Sequence[PanelHost],
    *,
    preferred: Sequence[PanelHost] = (),
    limit: int = 2,
) -> SubscriptionPick:
    """Map the router's assigned servers (primary, backup) onto the customer's subscription.

    A server the customer's subscription doesn't include can't work — the node rejects this
    UUID there, the balancer's probes fail and every connection falls back to ``direct`` (the
    field failure: a router online, VPN "on", traffic leaving with the ISP's address). Such a
    server is replaced by one the subscription does have, preferring the admin's router
    allowlist (``preferred``), and the substitution is reported instead of staying silent."""
    by_endpoint = {(p.address, p.port): p for p in available}
    chosen: list[tuple[str, SubscriptionProxy]] = []
    tag_hosts: dict[str, str] = {}
    missing: list[str] = []
    for host in assigned:
        sp = by_endpoint.get((host.address, host.port))
        if sp is None:
            missing.append(host.remark or host.address)
        elif all(sp is not c for _, c in chosen):
            chosen.append((f"proxy-{host.uuid[:8]}", sp))
            tag_hosts[f"proxy-{host.uuid[:8]}"] = host.uuid

    want = min(limit, len(assigned)) if assigned else limit
    if len(chosen) < want:
        pref = {(h.address, h.port): h for h in preferred}
        ordered = [p for p in available if (p.address, p.port) in pref] + [
            p for p in available if (p.address, p.port) not in pref
        ]
        for sp in ordered:
            if len(chosen) >= want:
                break
            if any(sp is c for _, c in chosen):
                continue
            known = pref.get((sp.address, sp.port))
            tag = (
                f"proxy-{known.uuid[:8]}"
                if known is not None
                else _fallback_tag(sp.address, sp.port)
            )
            chosen.append((tag, sp))
            if known is not None:
                tag_hosts[tag] = known.uuid

    outbounds: list[dict[str, Any]] = []
    for tag, sp in chosen:
        outbounds.extend(_tagged(sp, tag))
    warning = None
    if missing:
        used = ", ".join(sp.remark for _, sp in chosen) or "нет"
        warning = (
            f"Сервер(ы) {', '.join(missing)} не входят в подписку клиента (сквады тарифа) — "
            f"через них роутер не работал бы. Использую серверы из подписки: {used}."
        )
    elif not assigned and chosen:
        warning = "Серверы роутеру не назначены — использую серверы из подписки клиента."
    return SubscriptionPick(
        outbounds,
        [sp.remark for _, sp in chosen],
        warning,
        {tag: sp.remark for tag, sp in chosen},
        tag_hosts,
    )


def _proxy_outbound(host: PanelHost, vless_uuid: str) -> dict[str, Any] | None:
    if host.security == "reality" and not host.public_key:
        # Can't build a working Reality outbound without a public key — derivation failed
        # (bad/missing private key data), so skip rather than ship a broken outbound.
        return None

    user: dict[str, Any] = {"id": vless_uuid, "encryption": "none"}
    if host.network in _TCP_LIKE_NETWORKS and host.security == "reality":
        user["flow"] = _VISION_FLOW

    stream: dict[str, Any] = {"network": host.network, "security": host.security}
    if host.security == "reality":
        stream["realitySettings"] = {
            "show": False,
            "fingerprint": host.fingerprint or "chrome",
            "serverName": host.sni or "",
            "publicKey": host.public_key,
            # "" is a valid, panel-verified value (any/no short id required) — never replaced.
            "shortId": host.short_id,
        }
    elif host.security == "tls":
        stream["tlsSettings"] = {
            "serverName": host.sni or "",
            "fingerprint": host.fingerprint or "chrome",
        }

    if host.network == "xhttp":
        xhttp: dict[str, Any] = {"path": host.path or "/", "mode": host.xhttp_mode or "auto"}
        if host.sni:
            xhttp["host"] = host.sni
        stream["xhttpSettings"] = xhttp
    elif host.network == "grpc":
        stream["grpcSettings"] = {"serviceName": host.service_name or "", "multiMode": False}
    elif host.network == "ws":
        ws: dict[str, Any] = {"path": host.path or "/"}
        if host.sni:
            ws["headers"] = {"Host": host.sni}
        stream["wsSettings"] = ws

    return {
        "tag": f"proxy-{host.uuid[:8]}",
        "protocol": "vless",
        "settings": {"vnext": [{"address": host.address, "port": host.port, "users": [user]}]},
        "streamSettings": stream,
    }


def config_etag(config: dict[str, Any]) -> str:
    """Stable hash of a generated config regardless of dict insertion order, so the agent's
    If-None-Match can skip re-sending an unchanged config."""
    canonical = json.dumps(config, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# --- the customer's switches: «Напрямую» and the location pin ------------------------------


def direct_active(forever: bool, until: dt.datetime | None, now: dt.datetime) -> bool:
    """Is «Напрямую» on right now? Compared at config time, so a timer needs no sweep."""
    if forever:
        return True
    if until is None:
        return False
    if until.tzinfo is None:
        until = until.replace(tzinfo=dt.UTC)
    return until > now


def effective_assignment(
    pinned: str | None,
    primary: str | None,
    backup: str | None,
    fallback: Sequence[str] = (),
) -> tuple[str | None, str | None]:
    """The (primary, backup) a config is built from. A pin takes the primary slot; the backup
    stays automatic — whichever of autotune's two is not the pin, else any other location —
    and is never the pinned server itself."""
    if not pinned:
        return primary, backup
    others = [u for u in (primary, backup, *fallback) if u and u != pinned]
    return pinned, (others[0] if others else None)


def config_revision(
    *,
    mode: str,
    pinned: str | None,
    primary: str | None,
    backup: str | None,
    direct_on: bool,
    eligible_stamp: str,
    bypass: str = "",
) -> str:
    """Cheap fingerprint of everything the customer or admin can flip about a config, computed
    from the device row alone — the per-minute agent check must never cost a panel call. Panel
    side changes (hosts, subscription) are still picked up by the 5-minute full fetch.
    ``bypass`` (router_lan.bypass_stamp: the picked devices' addresses, sorted) joins only when
    set, so a router without «Устройства без VPN» keeps the revision it always had."""
    parts = [mode, pinned or "-", primary or "-", backup or "-", str(direct_on), eligible_stamp]
    if bypass:
        parts.append(f"lan:{bypass}")
    raw = "|".join(parts)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def eligible_stamp(eligible: Collection[str]) -> str:
    return hashlib.sha256(",".join(sorted(eligible)).encode()).hexdigest()[:16]


def location_id(host_uuid: str) -> str:
    """The opaque id a customer sees for a location — a panel host uuid stays server-side."""
    return hashlib.sha256(f"router-location:{host_uuid}".encode()).hexdigest()[:12]


# MultiScript's «⚡ Автовыбор» is a subscription template over the other hosts, not a server a
# router could dial on its own — never a location.
_AUTO_ENTRY_TAG = "MS_AUTO_ENTRY"


def is_router_location(host: PanelHost) -> bool:
    return (
        host.protocol == "vless"
        and host.tag != _AUTO_ENTRY_TAG
        and "автовыбор" not in host.remark.lower()
        and "⚡" not in host.remark
    )


def squads_grant(host: PanelHost, user_squads: Collection[str]) -> bool:
    """Unknown squad data on either side = allowed (can't judge), as in hosts_within_squads."""
    return not user_squads or not host.squad_uuids or bool(set(user_squads) & set(host.squad_uuids))


def location_hosts(
    all_hosts: Sequence[PanelHost],
    eligible: Collection[str],
    user_squads: Collection[str],
    *,
    include_disabled: bool = False,
) -> list[PanelHost]:
    """The locations of one customer: allowlisted router-capable hosts their squads grant, at
    most MAX_LOCATIONS, ordered by host uuid. Also the router's static probe set — deliberately
    independent of which server is currently primary and of the panel's own ordering: a set
    that changes between cycles changes the etag, and every etag change restarts Xray and drops
    the home's internet (a host dragged around in the panel would otherwise do it fleet-wide).
    Display order is the caller's business."""
    return sorted(
        (
            h
            for h in all_hosts
            if h.uuid in eligible
            and is_router_location(h)
            and (include_disabled or not h.is_disabled)
            and squads_grant(h, user_squads)
        ),
        key=lambda h: h.uuid,
    )[:MAX_LOCATIONS]


def pin_still_allowed(
    pinned: str,
    all_hosts: Sequence[PanelHost],
    eligible: Collection[str],
    user_squads: Collection[str],
) -> bool:
    """Whether a location pin survives this config: gone from the allowlist, the panel or the
    customer's squads → it goes (back to «Авто»). A host merely switched off in the panel keeps
    its pin — that's maintenance, and the balancer rides it out on the backup. Without panel
    data at all (``all_hosts`` empty) only the allowlist can be judged."""
    if pinned not in eligible:
        return False
    if not all_hosts:
        return True
    host = next((h for h in all_hosts if h.uuid == pinned), None)
    return host is not None and is_router_location(host) and squads_grant(host, user_squads)


def hosts_within_squads(
    assigned: Sequence[PanelHost],
    user_squads: Sequence[str],
    candidates: Sequence[PanelHost] = (),
) -> tuple[list[PanelHost], str | None]:
    """Keep only assigned servers the customer's internal squads grant (a node rejects the UUID
    on any other inbound), topping up from ``candidates`` (the admin's router allowlist) that
    the squads do grant. Unknown squad data on either side = no filtering (can't judge)."""
    granted = set(user_squads)

    def allowed(h: PanelHost) -> bool:
        return not granted or not h.squad_uuids or bool(granted & set(h.squad_uuids))

    kept = [h for h in assigned if allowed(h)]
    missing = [h.remark or h.address for h in assigned if not allowed(h)]
    if not missing:
        return kept, None
    for h in candidates:
        if len(kept) >= len(assigned):
            break
        if h.is_disabled or h.protocol != "vless" or not allowed(h):
            continue
        if all(h.uuid != k.uuid for k in kept):
            kept.append(h)
    used = ", ".join(h.remark for h in kept) or "нет подходящих"
    return kept, (
        f"Сервер(ы) {', '.join(missing)} не входят в сквады подписки клиента — нода не пустила бы "
        f"его ключ. Использую: {used}."
    )


# --- smart AUTO assignment ------------------------------------------------------------------

CANDIDATE_PREFIX = "cand-"
# A weak router runs one extra outbound + test port per location.
MAX_LOCATIONS = 8


def candidate_tag(host_uuid: str) -> str:
    return f"{CANDIDATE_PREFIX}{host_uuid[:8]}"


def proxy_tag(host_uuid: str) -> str:
    return f"proxy-{host_uuid[:8]}"


@dataclass(frozen=True, slots=True)
class ProbeScore:
    host_uuid: str
    ok: bool
    secs: float | None
    big_ok: bool | None  # None = not measured (candidates get only the light probe)

    @property
    def healthy(self) -> bool:
        return self.ok and self.big_ok is not False


@dataclass(frozen=True, slots=True)
class AutotuneDecision:
    primary: str | None
    backup: str | None
    reason: str


def autotune(
    primary: str | None,
    backup: str | None,
    scores: dict[str, ProbeScore],
    fail_streaks: dict[str, int],
    *,
    tuned: bool,
) -> AutotuneDecision | None:
    """Server choice for an AUTO router from its own probes (one report's ``scores`` by host
    uuid, ``fail_streaks`` = consecutive unhealthy reports per host incl. this one).

    - first report with results (``tuned`` False): fastest healthy server becomes the primary,
      the next one the backup — least-connections at creation knew nothing about this ISP;
    - afterwards only on failure: a primary (or backup) unhealthy 2 reports in a row is
      replaced by the fastest healthy alternative. A working primary is never swapped for a
      slightly faster one — no flapping on latency noise, no restarts for nothing.
    Returns None when nothing should change."""

    def healthy_by_speed(exclude: set[str | None]) -> list[str]:
        ranked = [
            s
            for s in scores.values()
            if s.healthy and fail_streaks.get(s.host_uuid, 0) == 0 and s.host_uuid not in exclude
        ]
        ranked.sort(key=lambda s: (s.secs if s.secs is not None else 99.0, s.host_uuid))
        return [s.host_uuid for s in ranked]

    if not tuned:
        best = healthy_by_speed(set())
        if not best:
            return None
        new_primary = best[0]
        new_backup = best[1] if len(best) > 1 else (backup if backup != new_primary else None)
        if (new_primary, new_backup) == (primary, backup):
            return AutotuneDecision(
                primary, backup, "первая проверка с роутера: назначенные серверы и так лучшие"
            )
        return AutotuneDecision(
            new_primary,
            new_backup,
            "первая проверка с роутера: выбраны самые быстрые рабочие серверы",
        )

    if primary is not None and fail_streaks.get(primary, 0) >= 2:
        best = healthy_by_speed({primary})
        if not best:
            return None
        # a healthy backup is the natural successor; else the fastest healthy one
        new_primary = backup if backup in best else best[0]
        rest = [u for u in best if u != new_primary]
        if not rest:
            if new_primary == backup:
                # Only the backup measured healthy (locations are probed every few cycles):
                # promoting it now would leave the router with no backup at all — and once that
                # one fails too, the balancer falls back to direct, VPN silently off. The
                # balancer already rides on the backup; decide on a report with locations in it.
                return None
            # The backup is down too: keep it as the backup rather than none, it is replaced
            # (by the branch below) as soon as a healthy alternative is measured.
            return AutotuneDecision(
                new_primary, backup, "основной и резервный серверы не прошли 2 проверки подряд"
            )
        return AutotuneDecision(new_primary, rest[0], "основной сервер не прошёл 2 проверки подряд")

    if backup is not None and fail_streaks.get(backup, 0) >= 2:
        best = healthy_by_speed({primary, backup})
        if not best:
            return None
        return AutotuneDecision(primary, best[0], "резервный сервер не прошёл 2 проверки подряд")

    if primary is not None and (backup is None or backup == primary):
        best = healthy_by_speed({primary})
        if best:
            return AutotuneDecision(primary, best[0], "у роутера не было резервного сервера")
    return None
