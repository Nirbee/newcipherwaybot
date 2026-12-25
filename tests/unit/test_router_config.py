"""build_outbounds() / config_etag(): pure config-generation rules, no HTTP/DB."""

from __future__ import annotations

import json

from src.application.dto.panel import PanelHost
from src.application.services.router_config import (
    RoutingTemplate,
    build_outbounds,
    config_etag,
    proxies_from_subscription,
    routing_template_from_subscription,
    select_subscription_outbounds,
)

VLESS_UUID = "11111111-2222-3333-4444-555555555555"


def _host(**overrides: object) -> PanelHost:
    base: dict[str, object] = {
        "uuid": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "remark": "Test host",
        "address": "203.0.113.10",
        "port": 443,
        "protocol": "vless",
        "network": "tcp",
        "security": "reality",
        "sni": "example.com",
        "fingerprint": "chrome",
        "public_key": "c-i5ggNipCtGIyqBVjcbctf3jLltOcsuLwS1q5RQanI",
        "short_id": "abcd1234",
        "path": None,
        "xhttp_mode": None,
        "service_name": None,
        "is_disabled": False,
        "squad_uuids": (),
    }
    base.update(overrides)
    return PanelHost(**base)  # type: ignore[arg-type]


def test_tcp_reality_gets_vision_flow() -> None:
    cfg = build_outbounds([_host(network="tcp")], vless_uuid=VLESS_UUID, subscription_active=True)
    proxy = cfg["outbounds"][0]
    assert proxy["settings"]["vnext"][0]["users"][0]["flow"] == "xtls-rprx-vision"


def test_raw_reality_also_gets_vision_flow() -> None:
    """Xray >=25.x renamed the tcp transport to "raw" — both spellings seen live."""
    cfg = build_outbounds([_host(network="raw")], vless_uuid=VLESS_UUID, subscription_active=True)
    proxy = cfg["outbounds"][0]
    assert proxy["settings"]["vnext"][0]["users"][0]["flow"] == "xtls-rprx-vision"


def test_xhttp_reality_gets_no_flow_but_gets_path_and_mode() -> None:
    cfg = build_outbounds(
        [_host(network="xhttp", path="/abc123", xhttp_mode="auto")],
        vless_uuid=VLESS_UUID,
        subscription_active=True,
    )
    proxy = cfg["outbounds"][0]
    assert "flow" not in proxy["settings"]["vnext"][0]["users"][0]
    assert proxy["streamSettings"]["xhttpSettings"] == {
        "path": "/abc123",
        "mode": "auto",
        "host": "example.com",
    }


def test_grpc_reality_gets_no_flow_but_gets_service_name() -> None:
    cfg = build_outbounds(
        [_host(network="grpc", service_name="vless-grpc")],
        vless_uuid=VLESS_UUID,
        subscription_active=True,
    )
    proxy = cfg["outbounds"][0]
    assert "flow" not in proxy["settings"]["vnext"][0]["users"][0]
    assert proxy["streamSettings"]["grpcSettings"]["serviceName"] == "vless-grpc"


def test_inactive_subscription_gets_freedom_only_no_uuid_leaked() -> None:
    cfg = build_outbounds([_host()], vless_uuid=VLESS_UUID, subscription_active=False)
    tags = [o["tag"] for o in cfg["outbounds"]]
    assert tags == ["direct", "block"]
    assert "observatory" not in cfg and "burstObservatory" not in cfg
    # explicit «everything direct»: without it XKeen's own template routing takes over and
    # sends traffic to its placeholder proxy (field: router lost internet when a trial ended)
    assert cfg["routing"] == {
        "rules": [{"type": "field", "network": "tcp,udp", "outboundTag": "direct"}]
    }
    assert VLESS_UUID not in json.dumps(cfg)


def test_no_eligible_hosts_also_collapses_to_freedom_only() -> None:
    cfg = build_outbounds([], vless_uuid=VLESS_UUID, subscription_active=True)
    tags = [o["tag"] for o in cfg["outbounds"]]
    assert tags == ["direct", "block"]
    assert "observatory" not in cfg and "burstObservatory" not in cfg


def test_hysteria_hosts_are_filtered_out() -> None:
    cfg = build_outbounds(
        [_host(protocol="hysteria", network="hysteria", security="tls")],
        vless_uuid=VLESS_UUID,
        subscription_active=True,
    )
    tags = [o["tag"] for o in cfg["outbounds"]]
    assert tags == ["direct", "block"]


def test_disabled_hosts_are_filtered_out() -> None:
    cfg = build_outbounds(
        [_host(is_disabled=True)], vless_uuid=VLESS_UUID, subscription_active=True
    )
    tags = [o["tag"] for o in cfg["outbounds"]]
    assert tags == ["direct", "block"]


def test_reality_host_missing_public_key_is_skipped() -> None:
    cfg = build_outbounds([_host(public_key=None)], vless_uuid=VLESS_UUID, subscription_active=True)
    tags = [o["tag"] for o in cfg["outbounds"]]
    assert tags == ["direct", "block"]


def test_empty_short_id_is_preserved_not_replaced() -> None:
    cfg = build_outbounds([_host(short_id="")], vless_uuid=VLESS_UUID, subscription_active=True)
    proxy = cfg["outbounds"][0]
    assert proxy["streamSettings"]["realitySettings"]["shortId"] == ""


def test_primary_and_backup_both_become_balancer_candidates() -> None:
    primary = _host(uuid="11111111-1111-1111-1111-111111111111", address="203.0.113.1")
    backup = _host(uuid="22222222-2222-2222-2222-222222222222", address="203.0.113.2")
    cfg = build_outbounds([primary, backup], vless_uuid=VLESS_UUID, subscription_active=True)
    proxy_tags = [o["tag"] for o in cfg["outbounds"] if o["tag"].startswith("proxy-")]
    assert len(proxy_tags) == 2
    assert cfg["routing"]["balancers"][0]["selector"] == ["proxy-"]


def test_config_etag_is_stable_regardless_of_key_order() -> None:
    a = {"outbounds": [{"tag": "direct", "protocol": "freedom"}], "extra": 1}
    b = {"extra": 1, "outbounds": [{"protocol": "freedom", "tag": "direct"}]}
    assert config_etag(a) == config_etag(b)


def test_config_etag_changes_when_content_changes() -> None:
    a = build_outbounds([_host()], vless_uuid=VLESS_UUID, subscription_active=True)
    b = build_outbounds([_host()], vless_uuid=VLESS_UUID, subscription_active=False)
    assert config_etag(a) != config_etag(b)


# --- split-tunnel template (rules lifted from the Xray-JSON subscription Happ receives) ---

HAPP_SUBSCRIPTION = [
    {
        "remarks": "x",
        "outbounds": [
            {"tag": "proxy", "protocol": "vless"},
            {"tag": "direct", "protocol": "freedom"},
            {"tag": "block", "protocol": "blackhole"},
            {"tag": "dns-out", "protocol": "dns"},
        ],
        "routing": {
            "domainStrategy": "IPIfNonMatch",
            "domainMatcher": "hybrid",
            "rules": [
                {"type": "field", "protocol": ["bittorrent"], "outboundTag": "direct"},
                {"type": "field", "ip": ["10.0.0.0/8"], "outboundTag": "direct"},
                {"type": "field", "domain": ["domain:gosuslugi.ru"], "outboundTag": "direct"},
                {"type": "field", "inboundTag": ["socks"], "outboundTag": "proxy"},
                {"type": "field", "port": "53", "outboundTag": "dns-out"},
                {"type": "field", "domain": ["domain:x.com"], "outboundTag": "proxy"},
                {"type": "field", "network": "tcp,udp", "balancerTag": "auto"},
            ],
            "balancers": [
                {"tag": "auto", "selector": ["proxy"], "fallbackTag": "direct"},
            ],
        },
        "dns": {"servers": ["1.1.1.1"], "queryStrategy": "UseIP"},
    }
]


def test_template_keeps_direct_rules_and_retargets_proxy_rules_at_balancer() -> None:
    tpl = routing_template_from_subscription(HAPP_SUBSCRIPTION)
    assert tpl is not None
    targets = [(r.get("outboundTag"), r.get("balancerTag")) for r in tpl.rules]
    assert targets == [
        ("direct", None),
        ("direct", None),
        ("direct", None),
        (None, "balancer"),
        (None, "balancer"),
    ]
    assert tpl.rules[2]["domain"] == ["domain:gosuslugi.ru"]
    assert tpl.fallback_tag == "direct"
    assert tpl.domain_strategy == "IPIfNonMatch"
    assert tpl.dns == {"servers": ["1.1.1.1"], "queryStrategy": "UseIP"}


def test_template_drops_inbound_and_unknown_outbound_rules() -> None:
    tpl = routing_template_from_subscription(HAPP_SUBSCRIPTION)
    assert tpl is not None
    assert not any("inboundTag" in r for r in tpl.rules)
    assert not any(r.get("port") == "53" for r in tpl.rules)


def test_template_absent_routing_returns_none() -> None:
    assert routing_template_from_subscription([{"outbounds": []}]) is None
    assert routing_template_from_subscription("not json") is None


def test_build_with_template_puts_split_rules_before_catch_all() -> None:
    tpl = routing_template_from_subscription(HAPP_SUBSCRIPTION)
    cfg = build_outbounds([_host()], vless_uuid=VLESS_UUID, subscription_active=True, template=tpl)
    # Self-test probes are routed first (by inbound tag); the split rules follow them.
    rules = [r for r in cfg["routing"]["rules"] if "inboundTag" not in r]
    assert rules[0]["outboundTag"] == "direct"
    assert rules[-1] == {"type": "field", "network": "tcp,udp", "balancerTag": "balancer"}
    assert cfg["routing"]["balancers"][0]["fallbackTag"] == "direct"
    assert cfg["routing"]["domainStrategy"] == "IPIfNonMatch"
    assert cfg["dns"]["servers"] == ["1.1.1.1"]
    tags = {o["tag"] for o in cfg["outbounds"]}
    assert {"direct", "block"} <= tags
    for rule in rules:
        assert rule.get("outboundTag") in (None, "direct", "block")
        assert rule.get("balancerTag") in (None, "balancer")


def test_inactive_subscription_ignores_template() -> None:
    tpl = routing_template_from_subscription(HAPP_SUBSCRIPTION)
    cfg = build_outbounds([_host()], vless_uuid=VLESS_UUID, subscription_active=False, template=tpl)
    assert cfg["routing"]["rules"] == [
        {"type": "field", "network": "tcp,udp", "outboundTag": "direct"}
    ]
    assert "dns" not in cfg


def test_template_round_trips_through_dict() -> None:
    tpl = routing_template_from_subscription(HAPP_SUBSCRIPTION)
    assert tpl is not None
    assert RoutingTemplate.from_dict(json.loads(json.dumps(tpl.to_dict()))) == tpl


# --- servers straight from the customer's subscription (what their Happ actually uses) ------


def _sub_server(remark: str, address: str, port: int = 443, **stream: object) -> dict:
    return {
        "remarks": remark,
        "outbounds": [
            {
                "tag": "proxy",
                "protocol": "vless",
                "settings": {
                    "vnext": [
                        {
                            "address": address,
                            "port": port,
                            "users": [{"id": "customer-uuid", "encryption": "none"}],
                        }
                    ]
                },
                "streamSettings": {"network": "xhttp", "security": "reality", **stream},
            },
            {"tag": "direct", "protocol": "freedom"},
            {"tag": "block", "protocol": "blackhole"},
        ],
    }


def test_subscription_servers_are_used_verbatim_under_router_tags() -> None:
    payload = [
        _sub_server("🇩🇪 DE", "203.0.113.1", xhttpSettings={"path": "/x", "extra": {"a": 1}}),
        _sub_server("🇳🇱 NL", "203.0.113.2"),
    ]
    subs = proxies_from_subscription(payload)
    assert [p.remark for p in subs] == ["🇩🇪 DE", "🇳🇱 NL"]
    pick = select_subscription_outbounds(
        subs,
        [
            _host(uuid="aaaaaaaa-1", address="203.0.113.1"),
            _host(uuid="bbbbbbbb-2", address="203.0.113.2"),
        ],
    )
    assert pick.warning is None
    assert [o["tag"] for o in pick.outbounds] == ["proxy-aaaaaaaa", "proxy-bbbbbbbb"]
    # the node-specific extras Happ gets survive untouched
    assert pick.outbounds[0]["streamSettings"]["xhttpSettings"]["extra"] == {"a": 1}
    user = pick.outbounds[0]["settings"]["vnext"][0]["users"][0]
    assert user["id"] == "customer-uuid"

    cfg = build_outbounds(
        [], vless_uuid="", subscription_active=True, subscription_outbounds=pick.outbounds
    )
    assert [o["tag"] for o in cfg["outbounds"]] == [
        "proxy-aaaaaaaa",
        "proxy-bbbbbbbb",
        "direct",
        "block",
    ]


def test_server_outside_the_customers_squads_is_replaced_and_reported() -> None:
    """The field failure: the assigned server wasn't in the customer's subscription, the node
    rejected the UUID, every probe failed and traffic silently left via ``direct``."""
    subs = proxies_from_subscription([_sub_server("🇳🇱 NL", "203.0.113.2")])
    pick = select_subscription_outbounds(
        subs, [_host(uuid="aaaaaaaa-1", remark="DE", address="203.0.113.9")]
    )
    assert pick.servers == ["🇳🇱 NL"]
    assert pick.warning and "DE" in pick.warning and "не входят в подписку" in pick.warning
    assert pick.outbounds[0]["settings"]["vnext"][0]["address"] == "203.0.113.2"


def test_unassigned_router_still_gets_the_customers_servers() -> None:
    subs = proxies_from_subscription(
        [
            _sub_server("A", "203.0.113.1"),
            _sub_server("B", "203.0.113.2"),
            _sub_server("C", "203.0.113.3"),
        ]
    )
    pick = select_subscription_outbounds(subs, [])
    assert pick.servers == ["A", "B"]  # at most two candidates
    assert pick.warning


def test_dialer_chain_is_carried_and_renamed_out_of_the_proxy_selector() -> None:
    server = _sub_server("DE", "203.0.113.1", sockopt={"dialerProxy": "fragment"})
    server["outbounds"].append(
        {"tag": "fragment", "protocol": "freedom", "settings": {"fragment": {"length": "1-3"}}}
    )
    subs = proxies_from_subscription([server])
    assert len(subs) == 1  # the fragment dialer is not a server of its own
    pick = select_subscription_outbounds(subs, [_host(uuid="aaaaaaaa-1", address="203.0.113.1")])
    tags = [o["tag"] for o in pick.outbounds]
    assert tags == ["proxy-aaaaaaaa", "cwdial-aaaaaaaa-0"]
    assert pick.outbounds[0]["streamSettings"]["sockopt"]["dialerProxy"] == "cwdial-aaaaaaaa-0"


def test_dangling_dialer_reference_is_dropped() -> None:
    subs = proxies_from_subscription(
        [_sub_server("DE", "203.0.113.1", sockopt={"dialerProxy": "missing", "mark": 255})]
    )
    pick = select_subscription_outbounds(subs, [_host(uuid="aaaaaaaa-1", address="203.0.113.1")])
    assert pick.outbounds[0]["streamSettings"]["sockopt"] == {"mark": 255}


def test_self_test_inbounds_route_each_probe_to_its_server() -> None:
    cfg = build_outbounds(
        [
            _host(uuid="aaaaaaaa-1", address="203.0.113.1"),
            _host(uuid="bbbbbbbb-2", address="203.0.113.2"),
        ],
        vless_uuid=VLESS_UUID,
        subscription_active=True,
    )
    ports = {i["tag"]: i["port"] for i in cfg["inbounds"]}
    assert ports == {
        "cwtest-routed": 10868,
        "cwtest-balancer": 10869,
        "cwtest-proxy-aaaaaaaa": 10870,
        "cwtest-proxy-bbbbbbbb": 10871,
    }
    assert all(i["listen"] == "127.0.0.1" for i in cfg["inbounds"])
    rules = cfg["routing"]["rules"]
    assert rules[0] == {
        "type": "field",
        "inboundTag": ["cwtest-balancer"],
        "balancerTag": "balancer",
    }
    assert rules[1]["outboundTag"] == "proxy-aaaaaaaa"
    # no proxies (unpaid) -> no probe listeners either
    assert "inbounds" not in build_outbounds([_host()], vless_uuid="x", subscription_active=False)


def test_hosts_outside_the_customers_squads_are_swapped_for_granted_ones() -> None:
    from src.application.services.router_config import hosts_within_squads

    de = _host(uuid="de-host", remark="DE", squad_uuids=("sq-premium",))
    nl = _host(uuid="nl-host", remark="NL", squad_uuids=("sq-default",))
    kept, warning = hosts_within_squads([de], ("sq-default",), [de, nl])
    assert [h.remark for h in kept] == ["NL"]
    assert warning and "DE" in warning
    # granted, or squads unknown on either side -> untouched, no warning
    assert hosts_within_squads([nl], ("sq-default",)) == ([nl], None)
    assert hosts_within_squads([de], ()) == ([de], None)


def test_balancer_health_uses_burst_observatory_not_single_probe() -> None:
    """Field failure: the plain observatory marked both servers dead on one failed 5 s probe
    and kept them dead for 5 minutes — all traffic went direct while both servers worked.
    burstObservatory only marks a server dead when all of its recent pings failed."""
    cfg = build_outbounds([_host()], vless_uuid=VLESS_UUID, subscription_active=True)
    assert "observatory" not in cfg
    burst = cfg["burstObservatory"]
    assert burst["subjectSelector"] == ["proxy-"]
    ping = burst["pingConfig"]
    assert ping["sampling"] >= 3
    assert ping["timeout"] == "10s"
    assert ping["destination"].startswith("https://")
    # single server: priority strategy with nothing to weigh
    assert cfg["routing"]["balancers"][0]["strategy"] == {
        "type": "leastLoad",
        "settings": {"expected": 1},
    }


def test_primary_wins_while_alive_backup_carries_a_huge_weight() -> None:
    """Owner's request: «основной» must mean it — leastPing sent traffic to whichever server
    pinged faster. leastLoad ranks by deviation × sqrt(weight): the backup's 1e10 weight makes
    it lose to any live primary, while a dead primary drops out and the backup takes over."""
    cfg = build_outbounds(
        [
            _host(uuid="aaaaaaaa-primary", address="203.0.113.1"),
            _host(uuid="bbbbbbbb-backup", address="203.0.113.2"),
        ],
        vless_uuid=VLESS_UUID,
        subscription_active=True,
    )
    strategy = cfg["routing"]["balancers"][0]["strategy"]
    assert strategy["type"] == "leastLoad"
    assert strategy["settings"]["expected"] == 1
    assert strategy["settings"]["costs"] == [
        {"regexp": False, "match": "proxy-bbbbbbbb", "value": 1e10}
    ]


# --- smart AUTO assignment -------------------------------------------------------------------


def _score(uuid: str, ok: bool = True, secs: float | None = 0.3, big: bool | None = None):
    from src.application.services.router_config import ProbeScore

    return ProbeScore(host_uuid=uuid, ok=ok, secs=secs if ok else None, big_ok=big)


def test_first_check_moves_the_router_to_the_fastest_working_servers() -> None:
    from src.application.services.router_config import autotune

    scores = {
        "nl": _score("nl", secs=0.9, big=True),
        "fi": _score("fi", secs=0.2),
        "de": _score("de", ok=False),
        "us": _score("us", secs=0.5),
    }
    d = autotune("nl", "de", scores, {"de": 1}, tuned=False)
    assert d and (d.primary, d.backup) == ("fi", "us")


def test_a_working_primary_is_never_swapped_for_a_faster_one() -> None:
    from src.application.services.router_config import autotune

    scores = {"nl": _score("nl", secs=0.9), "fi": _score("fi", secs=0.1)}
    assert autotune("nl", "fi", scores, {}, tuned=True) is None


def test_primary_failing_twice_hands_over_to_a_healthy_backup() -> None:
    from src.application.services.router_config import autotune

    scores = {
        "nl": _score("nl", ok=False),
        "fi": _score("fi", secs=0.4),
        "us": _score("us", secs=0.2),
    }
    assert autotune("nl", "fi", scores, {"nl": 1}, tuned=True) is None  # one bad report: wait
    d = autotune("nl", "fi", scores, {"nl": 2}, tuned=True)
    assert d and (d.primary, d.backup) == ("fi", "us")


def test_throttled_server_counts_as_failing_and_backup_is_replaced() -> None:
    """A server that answers small probes but cuts large downloads (ISP «16 KB» throttling)
    is not healthy."""
    from src.application.services.router_config import autotune

    scores = {
        "fi": _score("fi", secs=0.2, big=True),
        "nl": _score("nl", secs=0.3, big=False),
        "us": _score("us", secs=0.6),
    }
    d = autotune("fi", "nl", scores, {"nl": 2}, tuned=True)
    assert d and (d.primary, d.backup) == ("fi", "us")
    # nothing healthy to move to -> leave it alone
    assert autotune("fi", "nl", {"nl": _score("nl", ok=False)}, {"nl": 2}, tuned=True) is None


def test_candidates_are_probe_only_never_in_the_balancer() -> None:
    cfg = build_outbounds(
        [_host(uuid="aaaaaaaa-primary", address="203.0.113.1")],
        vless_uuid=VLESS_UUID,
        subscription_active=True,
        candidates=[_host(uuid="cccccccc-cand", address="203.0.113.3")],
    )
    tags = [o["tag"] for o in cfg["outbounds"]]
    assert "cand-cccccccc" in tags
    assert cfg["routing"]["balancers"][0]["selector"] == ["proxy-"]
    assert cfg["burstObservatory"]["subjectSelector"] == ["proxy-"]
    listeners = {i["tag"]: i["port"] for i in cfg["inbounds"]}
    assert "cwtest-cand-cccccccc" in listeners
    rule = [r for r in cfg["routing"]["rules"] if r.get("inboundTag") == ["cwtest-cand-cccccccc"]]
    assert rule and rule[0]["outboundTag"] == "cand-cccccccc"


def _vless(uuid: str, **overrides: object) -> PanelHost:
    return _host(uuid=uuid, address=f"203.0.113.{len(uuid)}", **overrides)


def test_direct_mode_routes_all_clients_direct_but_keeps_test_plumbing() -> None:
    from src.application.services.router_config import TEST_PORT_BASE

    host = _host(uuid="aaaaaaaa-1")
    cand = _host(uuid="bbbbbbbb-2")
    normal = build_outbounds([host], vless_uuid=VLESS_UUID, subscription_active=True)
    direct = build_outbounds(
        [host],
        vless_uuid=VLESS_UUID,
        subscription_active=True,
        candidates=[cand],
        direct_mode=True,
        template=RoutingTemplate(rules=({"type": "field", "outboundTag": "block"},)),
    )
    client_rules = [r for r in direct["routing"]["rules"] if "inboundTag" not in r]
    assert client_rules == [{"type": "field", "network": "tcp,udp", "outboundTag": "direct"}]
    tags = [o["tag"] for o in direct["outbounds"]]
    assert "proxy-aaaaaaaa" in tags and "cand-bbbbbbbb" in tags and "direct" in tags
    ports = {i["port"] for i in direct["inbounds"]}
    assert TEST_PORT_BASE in ports and TEST_PORT_BASE + 1 in ports
    assert direct["routing"]["balancers"] == normal["routing"]["balancers"]
    assert config_etag(direct) != config_etag(normal)


def test_direct_mode_on_an_unpaid_router_stays_plain_freedom() -> None:
    cfg = build_outbounds([], vless_uuid="", subscription_active=False, direct_mode=True)
    assert [o["tag"] for o in cfg["outbounds"]] == ["direct", "block"]


def test_direct_active_compares_with_now() -> None:
    import datetime as dt

    from src.application.services.router_config import direct_active

    now = dt.datetime(2026, 11, 9, 12, 0, tzinfo=dt.UTC)
    assert direct_active(True, None, now) is True
    assert direct_active(False, None, now) is False
    assert direct_active(False, now + dt.timedelta(seconds=1), now) is True
    assert direct_active(False, now, now) is False
    assert direct_active(False, now.replace(tzinfo=None), now) is False  # naive = UTC


def test_pin_takes_the_primary_slot_and_backup_is_always_another_server() -> None:
    from src.application.services.router_config import effective_assignment

    # autotune's own pair is untouched when nothing is pinned
    assert effective_assignment(None, "a", "b") == ("a", "b")
    # pin -> primary; backup = autotune's primary if different
    assert effective_assignment("x", "a", "b") == ("x", "a")
    # the pin equals autotune's primary -> its backup; equals both -> the location list
    assert effective_assignment("a", "a", "b") == ("a", "b")
    assert effective_assignment("a", "a", "a", ["a", "c"]) == ("a", "c")
    assert effective_assignment("a", None, None) == ("a", None)


def test_location_list_excludes_autoselect_hysteria_and_is_capped() -> None:
    from src.application.services.router_config import MAX_LOCATIONS, location_hosts

    hosts = [
        _vless("h-auto", remark="⚡ Автовыбор"),
        _vless("h-tag", remark="Anything", tag="MS_AUTO_ENTRY"),
        _host(uuid="h-hy", remark="Hysteria2", protocol="hysteria", address="203.0.113.90"),
        _vless("h-off", remark="Off", is_disabled=True),
        _vless("h-other-squad", remark="Other", squad_uuids=("sq-2",)),
        *[_vless(f"h-{i:02d}", remark=f"Loc {i}") for i in range(12)],
    ]
    eligible = {h.uuid for h in hosts}
    got = location_hosts(hosts, eligible, ("sq-1",))
    assert [h.uuid for h in got] == [f"h-{i:02d}" for i in range(MAX_LOCATIONS)]
    off = [h for h in hosts if h.uuid == "h-off"]
    assert location_hosts(off, eligible, ()) == []
    assert location_hosts(off, eligible, (), include_disabled=True) == off
    assert MAX_LOCATIONS == 8


def test_pin_is_dropped_only_for_lasting_reasons() -> None:
    from src.application.services.router_config import pin_still_allowed

    host = _vless("h-a")
    assert pin_still_allowed("h-a", [host], {"h-a"}, ()) is True
    assert pin_still_allowed("h-a", [host], set(), ()) is False  # left the allowlist
    assert pin_still_allowed("h-a", [_vless("h-b")], {"h-a"}, ()) is False  # gone from the panel
    assert pin_still_allowed("h-a", [host], {"h-a"}, ()) is True
    # Disabled in the panel: maintenance, the balancer covers it; the pin stays.
    assert pin_still_allowed("h-a", [_vless("h-a", is_disabled=True)], {"h-a"}, ()) is True
    # No panel data at all: can only judge the allowlist.
    assert pin_still_allowed("h-a", [], {"h-a"}, ()) is True


def test_config_revision_tracks_the_switches_only() -> None:
    from src.application.services.router_config import config_revision, eligible_stamp

    base = {
        "mode": "auto",
        "pinned": None,
        "primary": "a",
        "backup": "b",
        "direct_on": False,
        "eligible_stamp": eligible_stamp({"a", "b"}),
    }
    rev = config_revision(**base)
    assert rev == config_revision(**base)
    for change in ({"pinned": "x"}, {"primary": "c"}, {"direct_on": True}):
        assert config_revision(**{**base, **change}) != rev
    assert config_revision(**{**base, "eligible_stamp": eligible_stamp({"a"})}) != rev
    assert len(rev) == 16


def test_autotune_never_touches_a_pin_directly() -> None:
    """The pin lives outside autotune's inputs and outputs: whatever it decides, the config layer
    still puts the pinned server first."""
    from src.application.services.router_config import ProbeScore, autotune, effective_assignment

    scores = {
        "a": ProbeScore("a", False, None, None),
        "b": ProbeScore("b", True, 0.5, None),
        "c": ProbeScore("c", True, 0.2, None),
    }
    decision = autotune("a", "b", scores, {"a": 2, "b": 0, "c": 0}, tuned=True)
    assert decision is not None and decision.primary != "a"
    assert effective_assignment("a", decision.primary, decision.backup) == ("a", decision.primary)


def test_autotune_keeps_the_backup_when_only_it_was_measured() -> None:
    """Locations are probed every few cycles. The primary fails in a cycle without them: the
    backup is the only healthy server known — promoting it now would leave no backup at all."""
    from src.application.services.router_config import ProbeScore, autotune

    scores = {
        "a": ProbeScore("a", False, None, None),
        "b": ProbeScore("b", True, 0.3, True),
    }
    assert autotune("a", "b", scores, {"a": 2, "b": 0}, tuned=True) is None
    # A cycle with the locations measured: the backup moves up, a measured server backs it.
    scores["c"] = ProbeScore("c", True, 0.5, None)
    decision = autotune("a", "b", scores, {"a": 3, "b": 0, "c": 0}, tuned=True)
    assert decision is not None and (decision.primary, decision.backup) == ("b", "c")


def test_autotune_both_down_keeps_a_backup_and_fills_a_missing_one() -> None:
    from src.application.services.router_config import ProbeScore, autotune

    scores = {
        "a": ProbeScore("a", False, None, None),
        "b": ProbeScore("b", False, None, None),
        "c": ProbeScore("c", True, 0.4, None),
    }
    decision = autotune("a", "b", scores, {"a": 2, "b": 2, "c": 0}, tuned=True)
    assert decision is not None and (decision.primary, decision.backup) == ("c", "b")
    # A router left without a backup gets the best healthy other server.
    healthy = {"a": ProbeScore("a", True, 0.2, True), "c": ProbeScore("c", True, 0.4, None)}
    decision = autotune("a", None, healthy, {"a": 0, "c": 0}, tuned=True)
    assert decision is not None and (decision.primary, decision.backup) == ("a", "c")
    # ...but never the primary itself, and nothing to do without a candidate.
    assert autotune("a", None, {"a": healthy["a"]}, {"a": 0}, tuned=True) is None


def test_location_set_ignores_the_panel_order() -> None:
    from src.application.services.router_config import location_hosts

    hosts = [_vless(f"h-{i:02d}", remark=f"Loc {i}") for i in range(10)]
    eligible = {h.uuid for h in hosts}
    first = location_hosts(hosts, eligible, ())
    again = location_hosts(list(reversed(hosts)), eligible, ())
    assert [h.uuid for h in first] == [h.uuid for h in again]


def test_substituted_server_is_scored_as_itself() -> None:
    subs = proxies_from_subscription([_sub_server("🇳🇱 NL", "203.0.113.2")])
    assigned = [_host(uuid="aaaaaaaa-1", remark="DE", address="203.0.113.9")]
    nl = _host(uuid="bbbbbbbb-2", remark="NL", address="203.0.113.2")
    pick = select_subscription_outbounds(subs, assigned, preferred=[nl])
    assert pick.hosts == {"proxy-bbbbbbbb": "bbbbbbbb-2"}


# --- «Устройства без VPN»: the source rule ------------------------------------------------

_BLOCK_ADS = {"type": "field", "domain": ["geosite:category-ads"], "outboundTag": "block"}
_RU_DIRECT = {"type": "field", "domain": ["domain:ru"], "outboundTag": "direct"}
_LAN = ["192.168.1.20", "192.168.1.31"]


def test_bypass_rule_sits_after_the_probes_and_before_every_template_rule() -> None:
    template = RoutingTemplate(rules=(_BLOCK_ADS, _RU_DIRECT), fallback_tag="direct")
    cfg = build_outbounds(
        [_host()],
        vless_uuid=VLESS_UUID,
        subscription_active=True,
        template=template,
        bypass_sources=_LAN,
    )
    rules = cfg["routing"]["rules"]
    first_client = next(i for i, r in enumerate(rules) if "inboundTag" not in r)
    assert all("inboundTag" in r for r in rules[:first_client])  # cwtest-* rules first
    assert rules[first_client] == {"type": "field", "source": _LAN, "outboundTag": "direct"}
    # ...then the template, its block list included, then the balancer catch-all.
    assert rules[first_client + 1 :] == [
        _BLOCK_ADS,
        _RU_DIRECT,
        {"type": "field", "network": "tcp,udp", "balancerTag": "balancer"},
    ]


def test_bypass_rule_is_not_added_when_everything_is_direct_anyway() -> None:
    plain = build_outbounds([_host()], vless_uuid=VLESS_UUID, subscription_active=True)
    with_lan = build_outbounds(
        [_host()], vless_uuid=VLESS_UUID, subscription_active=True, bypass_sources=_LAN
    )
    assert any(r.get("source") == _LAN for r in with_lan["routing"]["rules"])
    assert config_etag(plain) != config_etag(with_lan)
    # «Напрямую»: one direct rule, exactly as without picked devices.
    direct = build_outbounds(
        [_host()],
        vless_uuid=VLESS_UUID,
        subscription_active=True,
        direct_mode=True,
        bypass_sources=_LAN,
    )
    direct_plain = build_outbounds(
        [_host()], vless_uuid=VLESS_UUID, subscription_active=True, direct_mode=True
    )
    assert direct == direct_plain
    # No subscription: freedom only, nothing else.
    off = build_outbounds(
        [_host()], vless_uuid=VLESS_UUID, subscription_active=False, bypass_sources=_LAN
    )
    assert off["routing"] == {
        "rules": [{"type": "field", "network": "tcp,udp", "outboundTag": "direct"}]
    }


def test_revision_moves_with_the_picked_addresses_only() -> None:
    from src.application.services.router_config import config_revision

    def rev(bypass: str = "") -> str:
        return config_revision(
            mode="auto",
            pinned=None,
            primary="p",
            backup="b",
            direct_on=False,
            eligible_stamp="e",
            bypass=bypass,
        )

    base = config_revision(
        mode="auto", pinned=None, primary="p", backup="b", direct_on=False, eligible_stamp="e"
    )
    assert rev() == base  # no picked devices: the revision every router already has
    assert rev("192.168.1.20") != base
    assert rev("192.168.1.21") != rev("192.168.1.20")
