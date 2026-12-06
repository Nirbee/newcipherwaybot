"""get_xray_template_json(): the panel's XRAY_JSON subscription template body — the full split
rules a router on a HWID-stub subscription takes instead of the stub's (see agent._stub_split).
The list route carries ``templateJson: null``, the body comes from the by-uuid route."""

from __future__ import annotations

import httpx
import pytest
import respx

from src.core.config.remnawave import PanelAuthType, RemnawaveSettings
from src.core.exceptions import RemnawaveTransientError
from src.infrastructure.remnawave.client import RemnawaveHttpClient
from src.infrastructure.remnawave.connection import build_profile

BASE = "https://panel.example.com"
_TEMPLATE = {
    "dns": {"servers": ["https://common.dot.dns.yandex.net/dns-query", "1.1.1.1"]},
    "outbounds": [
        {"tag": "direct", "protocol": "freedom"},
        {"tag": "block", "protocol": "blackhole"},
    ],
    "routing": {
        "domainStrategy": "IPIfNonMatch",
        "domainMatcher": "hybrid",
        "rules": [{"type": "field", "domain": ["domain:okko.tv"], "outboundTag": "direct"}],
    },
}


def _client() -> RemnawaveHttpClient:
    cfg = RemnawaveSettings(base_url=BASE, auth_type=PanelAuthType.API_KEY, token="secret")
    return RemnawaveHttpClient.from_profile(build_profile(cfg))


def _list(*templates: dict[str, object]) -> httpx.Response:
    return httpx.Response(
        200, json={"response": {"total": len(templates), "templates": list(templates)}}
    )


@respx.mock
async def test_takes_the_first_xray_json_template_by_position() -> None:
    respx.get(f"{BASE}/api/subscription-templates").mock(
        return_value=_list(
            {"uuid": "m-1", "viewPosition": 0, "name": "Clash", "templateType": "MIHOMO"},
            {"uuid": "x-2", "viewPosition": 4, "name": "Second", "templateType": "XRAY_JSON"},
            {"uuid": "x-1", "viewPosition": 2, "name": "Default", "templateType": "XRAY_JSON"},
        )
    )
    chosen = respx.get(f"{BASE}/api/subscription-templates/x-1").mock(
        return_value=httpx.Response(
            200, json={"response": {"uuid": "x-1", "templateJson": _TEMPLATE}}
        )
    )
    other = respx.get(f"{BASE}/api/subscription-templates/x-2")
    client = _client()
    try:
        assert await client.get_xray_template_json() == _TEMPLATE
    finally:
        await client.aclose()
    assert chosen.called and not other.called


@respx.mock
async def test_none_when_the_panel_has_no_xray_json_template() -> None:
    respx.get(f"{BASE}/api/subscription-templates").mock(
        return_value=_list({"uuid": "m-1", "viewPosition": 0, "templateType": "MIHOMO"})
    )
    client = _client()
    try:
        assert await client.get_xray_template_json() is None
    finally:
        await client.aclose()


@respx.mock
async def test_template_json_as_a_string_or_junk() -> None:
    respx.get(f"{BASE}/api/subscription-templates").mock(
        return_value=_list({"uuid": "x-1", "viewPosition": 0, "templateType": "XRAY_JSON"})
    )
    route = respx.get(f"{BASE}/api/subscription-templates/x-1").mock(
        side_effect=[
            httpx.Response(200, json={"response": {"templateJson": '{"routing": {"rules": []}}'}}),
            httpx.Response(200, json={"response": {"templateJson": None}}),
        ]
    )
    client = _client()
    try:
        assert await client.get_xray_template_json() == {"routing": {"rules": []}}
        assert await client.get_xray_template_json() is None
    finally:
        await client.aclose()
    assert route.call_count == 2


@respx.mock
async def test_panel_outage_raises_like_other_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """An outage is not «no template»: the caller falls back to its last good copy."""
    import src.infrastructure.remnawave.client as client_mod

    monkeypatch.setattr(client_mod, "PANEL_RETRY_BASE_DELAY", 0)
    respx.get(f"{BASE}/api/subscription-templates").mock(
        return_value=httpx.Response(502, text="bad gateway")
    )
    client = _client()
    try:
        with pytest.raises(RemnawaveTransientError):
            await client.get_xray_template_json()
    finally:
        await client.aclose()
