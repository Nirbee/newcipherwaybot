"""«Устройства без VPN»: the checks on what a router reports, and how a selection follows it.

Addresses and MACs are documentation-style placeholders, not anyone's real devices.
"""

from __future__ import annotations

from src.application.services import router_lan as lan

TV = "02:00:00:00:00:01"
PC = "00:16:3e:00:00:02"
OTHER = "00:16:3e:00:00:03"


def _report(*items: tuple[str, str | None, str], router_ips: tuple[str, ...] = ()) -> dict:
    report = lan.parse_report(
        {
            "source": "ndmc",
            "router_ips": list(router_ips),
            "items": [
                {"mac": mac, "ip": ip, "active": True, "name": name} for mac, ip, name in items
            ],
        }
    )
    assert report is not None
    return report


def test_mac_format_and_kind() -> None:
    assert lan.normalize_mac("00-16-3E-00-00-02") == PC
    assert lan.normalize_mac(" 00:16:3e:00:00:02 ") == PC
    for bad in (
        "00:16:3e:00:00",
        "00:16:3e:00:00:0g",
        "00:16-3e:00:00:02",  # mixed separators
        "01:00:5e:00:00:01",  # multicast
        "ff:ff:ff:ff:ff:ff",
        "00:00:00:00:00:00",
        None,
        42,
    ):
        assert lan.normalize_mac(bad) is None, bad
    # Phones' private addresses: second hex digit 2, 6, a or e.
    assert lan.is_random_mac("02:00:00:00:00:01") and lan.is_random_mac("da:00:00:00:00:01")
    assert not lan.is_random_mac(PC)


def test_only_single_private_lan_addresses() -> None:
    assert lan.lan_ip("192.168.1.20") == "192.168.1.20"
    assert lan.lan_ip("10.0.5.7") == "10.0.5.7"
    assert lan.lan_ip("172.16.0.9") == "172.16.0.9"
    for bad in (
        "8.8.8.8",  # public
        "100.64.0.5",  # CGNAT, not a home LAN
        "169.254.1.1",
        "127.0.0.1",
        "192.168.1.0/24",  # a subnet
        "192.168.1.0",
        "192.168.1.255",
        "fe80::1",
        "192.168.1.300",
        "",
        None,
    ):
        assert lan.lan_ip(bad) is None, bad
    assert lan.lan_ip("192.168.1.1", ["192.168.1.1"]) is None  # the router itself


def test_names_are_plain_short_text() -> None:
    assert lan.clean_name("  Living\troom\n TV  ") == "Living room TV"
    assert lan.clean_name("TV\u202e\x00\ufffd") == "TV"
    assert lan.clean_name("<b>Телевизор</b>") == "<b>Телевизор</b>"  # text, rendered as text
    assert len(lan.clean_name("x" * 500)) == lan.NAME_MAX
    assert lan.clean_name(None) == ""


def test_report_is_deduplicated_capped_and_checked() -> None:
    items = [{"mac": f"00:16:3e:00:01:{i:02x}", "ip": f"192.168.1.{i + 2}"} for i in range(100)]
    items.insert(0, {"mac": "bad", "ip": "192.168.1.9"})
    items.insert(1, {"mac": items[1]["mac"], "ip": "192.168.1.250", "name": "duplicate"})
    items.append({"mac": PC, "ip": "192.168.1.1"})
    report = lan.parse_report({"source": "weird", "router_ips": ["192.168.1.1"], "items": items})
    assert report is not None
    assert report["source"] == "none"
    assert len(report["items"]) == lan.MAX_LAN_DEVICES
    assert report["items"][0]["ip"] == "192.168.1.250"  # first occurrence of a MAC wins
    assert lan.parse_report({"items": "nope"}) is None
    assert lan.parse_report(None) is None
    one = lan.parse_report(
        {"router_ips": ["192.168.1.1"], "items": [{"mac": PC, "ip": "192.168.1.1"}]}
    )
    assert one is not None and one["items"][0]["ip"] is None  # the router's own address


def test_selection_follows_the_picked_devices_only() -> None:
    report = _report((TV, "192.168.1.20", "TV"), (PC, "192.168.1.30", "PC"))
    picked = lan.select_bypass([TV], report, None)
    assert picked == [{"mac": TV, "name": "TV", "ip": "192.168.1.20"}]
    assert lan.bypass_ips(picked) == ["192.168.1.20"]

    # Another device changes its address: the selection (and so the config) stays the same.
    assert (
        lan.refresh_bypass(picked, _report((TV, "192.168.1.20", "TV"), (PC, "192.168.1.31", "PC")))
        == picked
    )

    # The TV gets a new address from DHCP: the rule follows it.
    moved = lan.refresh_bypass(picked, _report((TV, "192.168.1.21", "TV")))
    assert lan.bypass_ips(moved) == ["192.168.1.21"]

    # The TV is switched off and gone from the list: its last address stays — no restart.
    gone = lan.refresh_bypass(moved, _report((PC, "192.168.1.30", "PC")))
    assert lan.bypass_ips(gone) == ["192.168.1.21"]

    # Its old address now belongs to another, unpicked device: that one must not lose VPN.
    taken = lan.refresh_bypass(gone, _report((OTHER, "192.168.1.21", "phone")))
    assert lan.bypass_ips(taken) == [] and taken[0]["mac"] == TV


def test_stamp_is_sorted_addresses_of_picked_devices() -> None:
    a = [
        {"mac": TV, "name": "", "ip": "192.168.1.30"},
        {"mac": PC, "name": "", "ip": "192.168.1.4"},
    ]
    b = list(reversed(a))
    assert lan.bypass_stamp(a) == lan.bypass_stamp(b) == "192.168.1.30,192.168.1.4"
    assert lan.bypass_stamp(None) == "" and lan.bypass_stamp([]) == ""
    # A stored row that went bad is re-checked on read.
    assert lan.bypass_ips([{"mac": "x", "ip": "192.168.1.5"}, {"mac": TV, "ip": "8.8.8.8"}]) == []


def test_rule_shape() -> None:
    assert lan.bypass_rule(["192.168.1.20"]) == {
        "type": "field",
        "source": ["192.168.1.20"],
        "outboundTag": "direct",
    }


def test_address_of_a_switched_off_pick_taken_by_a_live_device() -> None:
    """Keenetic may keep listing an offline host with its old address: once a phone that is on
    has that address, the rule must not send the phone around the VPN."""
    report = lan.parse_report(
        {
            "source": "ndmc",
            "items": [
                {"mac": TV, "ip": "192.168.1.20", "active": False, "name": "TV"},
                {"mac": OTHER, "ip": "192.168.1.20", "active": True, "name": "phone"},
            ],
        }
    )
    assert report is not None
    current = [{"mac": TV, "name": "TV", "ip": "192.168.1.20"}]
    assert lan.bypass_ips(lan.refresh_bypass(current, report)) == []
    assert lan.bypass_ips(lan.select_bypass([TV], report, current)) == []
    # Nobody else has it: a switched-off device keeps its address, so nothing restarts.
    report["items"].pop()
    assert lan.refresh_bypass(current, report) == current


def test_broken_report_never_raises_and_stays_cheap() -> None:
    for bad in (5, True, 1.5, "x", {"a": 1}, [None, 7, [], "300.1.1.1"]):
        report = lan.parse_report({"items": [], "router_ips": bad})
        assert report is not None and report["router_ips"] == []
    assert len(lan.clean_name("я" * 5_000_000)) == lan.NAME_MAX


def _raw(*items: tuple[str, str, bool]) -> dict:
    report = lan.parse_report(
        {"items": [{"mac": m, "ip": ip, "active": a, "name": ""} for m, ip, a in items]}
    )
    assert report is not None
    return report


def test_address_taken_once_does_not_flap() -> None:
    """The TV is off but still listed with its old address, a phone comes and goes on that
    address: the rule is dropped once and returns only when the TV itself is back online."""
    tv_off, phone = (TV, "192.168.1.20", False), (OTHER, "192.168.1.20", True)
    current = [{"mac": TV, "name": "", "ip": "192.168.1.20"}]
    current = lan.refresh_bypass(current, _raw(tv_off, phone))
    assert lan.bypass_ips(current) == []
    for report in (_raw(tv_off), _raw(tv_off, phone), _raw(tv_off)):
        current = lan.refresh_bypass(current, report)
        assert lan.bypass_ips(current) == []
    back = lan.refresh_bypass(current, _raw((TV, "192.168.1.20", True)))
    assert lan.bypass_ips(back) == ["192.168.1.20"]


def test_device_with_two_addresses_keeps_the_one_it_had() -> None:
    a, b = (TV, "192.168.1.20", True), (TV, "192.168.1.21", True)
    current = [{"mac": TV, "name": "", "ip": "192.168.1.20"}]
    for report in (_raw(a, b), _raw(b, a)):
        assert len(report["items"]) == 1
        assert lan.bypass_ips(lan.refresh_bypass(current, report)) == ["192.168.1.20"]
    assert lan.bypass_ips(lan.refresh_bypass(current, _raw(b))) == ["192.168.1.21"]
