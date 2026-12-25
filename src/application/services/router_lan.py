"""«Устройства без VPN»: the customer picks devices of their home network whose traffic skips the
VPN (a smart TV whose apps check the country, a gaming PC). Pure functions, no HTTP/DB.

Everything here comes from the router (agent v9) and is untrusted: MACs, addresses and names are
checked strictly before they reach a cabinet page or an Xray rule. The agent only collects the
list when the server asks (the customer opened the block, or some device is already picked).

A choice is kept by MAC (DHCP may move a device to another address); the address the Xray rule
uses is the last one the router reported for that MAC. Every address change restarts Xray and
drops the whole home's internet for a few seconds, so the selection changes only when an address
of a PICKED device really moves — a device that left the network keeps its last address.
"""

from __future__ import annotations

import ipaddress
import re
import unicodedata
from collections.abc import Collection, Iterable, Sequence
from typing import Any

MAX_LAN_DEVICES = 64
MAX_BYPASS = 16
NAME_MAX = 40
# The LAN ranges a home router hands out. No CGNAT/link-local/public: such an address can't be
# a device behind this router, and a rule on it could only do harm.
_LAN_NETS = tuple(
    ipaddress.IPv4Network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)
_MAC_RE = re.compile(r"^[0-9a-f]{2}([:-])[0-9a-f]{2}(\1[0-9a-f]{2}){4}$")


def normalize_mac(value: Any) -> str | None:
    """``aa:bb:cc:dd:ee:ff`` (lower case) or None. Group/broadcast/all-zero addresses are no
    device's own."""
    if not isinstance(value, str):
        return None
    mac = value.strip().lower()
    if not _MAC_RE.match(mac):
        return None
    mac = mac.replace("-", ":")
    first = int(mac[:2], 16)
    if first & 1 or mac == "00:00:00:00:00:00":
        return None
    return mac


def is_random_mac(mac: str) -> bool:
    """A «private» (locally administered) address: phones make one up per network and may
    change it — such a device has to be picked again after it does."""
    return len(mac) > 1 and mac[1] in "26ae"


def lan_ip(value: Any, router_ips: Collection[str] = ()) -> str | None:
    """A single private LAN IPv4 address of a device, else None: no subnets, no network or
    broadcast-looking ends, never the router's own address."""
    if not isinstance(value, str) or "/" in value:
        return None
    try:
        ip = ipaddress.IPv4Address(value.strip())
    except ValueError:
        return None
    if not any(ip in net for net in _LAN_NETS):
        return None
    last = int(ip) & 0xFF
    if last in (0, 255) or str(ip) in router_ips:
        return None
    return str(ip)


def clean_name(value: Any) -> str:
    """A device name for display: printable characters only (no control/format characters, no
    replacement marks from a cut multibyte name), single spaces, at most NAME_MAX characters."""
    if not isinstance(value, str):
        return ""
    kept = []
    for ch in value[: NAME_MAX * 8]:  # untrusted: never walk a megabyte-long «name»
        if ch == "\ufffd":
            continue
        cat = unicodedata.category(ch)
        if cat.startswith(("C", "Z")):  # control/format/separators -> one space
            kept.append(" ")
        else:
            kept.append(ch)
    return " ".join("".join(kept).split())[:NAME_MAX].strip()


def parse_report(raw: Any) -> dict[str, Any] | None:
    """The agent's ``lan_devices`` ({source, items, router_ips}) -> a clean report, or None when
    it isn't one. Devices are de-duplicated by MAC (first wins), at most MAX_LAN_DEVICES."""
    if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
        return None
    router_ips: list[str] = []
    reported_ips = raw.get("router_ips")
    for value in reported_ips[:16] if isinstance(reported_ips, list) else []:
        if not isinstance(value, str):
            continue
        try:
            router_ips.append(str(ipaddress.IPv4Address(value.strip())))
        except ValueError:
            continue
    source = raw.get("source")
    items: list[dict[str, Any]] = []
    seen: dict[str, dict[str, Any]] = {}
    for item in raw["items"][: MAX_LAN_DEVICES * 2]:
        if len(items) >= MAX_LAN_DEVICES:
            break
        if not isinstance(item, dict):
            continue
        mac = normalize_mac(item.get("mac"))
        if mac is None:
            continue
        ip = lan_ip(item.get("ip"), router_ips)
        if mac in seen:
            # The same device under a second address (a Wi-Fi extender, stale ARP): remembered,
            # so the rule doesn't jump when the router lists them in another order.
            if ip and ip != seen[mac]["ip"]:
                seen[mac].setdefault("also", []).append(ip)
            continue
        seen[mac] = {
            "mac": mac,
            "ip": ip,
            "active": item.get("active") is True,
            "name": clean_name(item.get("name")),
        }
        items.append(seen[mac])
    return {
        "source": source if source in ("rci", "ndmc", "arp", "none") else "none",
        "items": items,
        "router_ips": router_ips,
    }


def entries(value: Any) -> list[dict[str, Any]]:
    """The stored selection (RouterDevice.lan_bypass), re-validated on read."""
    out: list[dict[str, Any]] = []
    for e in value if isinstance(value, list) else []:
        if not isinstance(e, dict):
            continue
        mac = normalize_mac(e.get("mac"))
        if mac is None or any(x["mac"] == mac for x in out):
            continue
        out.append({"mac": mac, "name": clean_name(e.get("name")), "ip": lan_ip(e.get("ip"))})
    return out[:MAX_BYPASS]


def refresh_bypass(current: Any, report: dict[str, Any]) -> list[dict[str, Any]]:
    """The selection after a new report from the router:
    - a picked device seen with an address takes that address (and its current name);
    - a picked device not seen (switched off) keeps its last address — no config change;
    - a picked device whose last address another device now holds loses it, also when Keenetic
      still lists the picked one (switched off) with that old address: the new holder must not
      end up outside the VPN — and gets an address back only once it is online again, so the
      new holder coming and going doesn't restart Xray each time;
    - a device listed under several addresses keeps the one it had."""
    items = report.get("items") or []
    by_mac = {i["mac"]: i for i in items}
    listed = {i["ip"]: i["mac"] for i in items if i.get("ip")}
    online = {i["ip"]: i["mac"] for i in items if i.get("ip") and i.get("active")}
    out: list[dict[str, Any]] = []
    for e in entries(current):
        seen = by_mac.get(e["mac"])
        ip = e["ip"]
        name = e["name"]
        if seen is not None:
            name = seen["name"] or name
        if seen is not None and seen.get("ip"):
            if ip != seen["ip"] and ip not in seen.get("also", ()):
                ip = seen["ip"] if ip or seen.get("active") else None
            if not seen.get("active") and online.get(ip) not in (None, e["mac"]):
                ip = None
        elif ip and (online.get(ip) or listed.get(ip)) not in (None, e["mac"]):
            ip = None
        out.append({"mac": e["mac"], "name": name, "ip": ip})
    return out


def select_bypass(
    macs: Iterable[str], report: dict[str, Any] | None, current: Any
) -> list[dict[str, Any]]:
    """A new selection from the customer's ticks. ``macs`` must already be normalized and each
    one either in the router's latest list or already picked (a TV that is off is still in the
    selection). The address comes from the latest list, else the last one known — under the
    same rule as refresh_bypass(): never one another device is using now."""
    by_mac = {i["mac"]: i for i in (report or {}).get("items") or []}
    known = {e["mac"]: e for e in entries(current)}
    out: list[dict[str, Any]] = []
    for mac in dict.fromkeys(macs):
        seen = by_mac.get(mac)
        old = known.get(mac)
        if old is not None:
            out.append(dict(old))
        elif seen is not None:
            out.append({"mac": mac, "name": seen["name"], "ip": seen["ip"]})
    return refresh_bypass(out, report or {})


def bypass_ips(selection: Any) -> list[str]:
    """Addresses the Xray rule sends direct, sorted — what the config and its revision use."""
    return sorted({e["ip"] for e in entries(selection) if e["ip"]})


def bypass_stamp(selection: Any) -> str:
    return ",".join(bypass_ips(selection))


def bypass_rule(ips: Sequence[str]) -> dict[str, Any]:
    """Xray routing rule: everything from these LAN devices leaves direct, TCP and UDP alike.
    ``source`` (Xray 26.7.28 also accepts ``sourceIP``; ``source`` is the older spelling, so a
    router left on an older core understands it too)."""
    return {"type": "field", "source": list(ips), "outboundTag": "direct"}
