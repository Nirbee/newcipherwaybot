"""/download/windows — the permanent link to the Windows installer (src/web/routes/downloads.py),
and the «Скачать для Windows» link in the public site / web cabinet config.

Reuses the ApiTestContainer/client fixture of test_admin_api.py.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from tests.integration.test_admin_api import ApiTestContainer, client
from tests.unit.test_win_app import _exe, _yml

_FIXTURES = (client,)  # the shared ASGI-client fixture, re-exported (keeps ruff F401/F811 quiet)

EXE = "CipherWay-VPN-0.7.6-setup.exe"


@pytest.fixture
def mirror(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    _http, container = client
    monkeypatch.setattr(container.settings.web, "win_app_dir", str(tmp_path))
    monkeypatch.setattr(container.settings.web, "win_app_repo", "Nirbee/CipherWay")
    return tmp_path


async def test_redirects_to_the_mirrored_installer(
    client: tuple[httpx.AsyncClient, ApiTestContainer], mirror: Path
) -> None:
    http, _ = client
    (mirror / EXE).write_bytes(_exe("0.7.6"))
    (mirror / "latest.yml").write_bytes(_yml("0.7.6"))
    for method in ("GET", "HEAD"):
        res = await http.request(method, "/download/windows")
        assert res.status_code == 302
        assert res.headers["location"] == f"/download/win/{EXE}"
        assert res.headers["cache-control"] == "no-store"


async def test_nothing_mirrored_yet_goes_to_github(
    client: tuple[httpx.AsyncClient, ApiTestContainer], mirror: Path
) -> None:
    http, _ = client
    github = "https://github.com/Nirbee/CipherWay/releases/latest"
    res = await http.get("/download/windows")
    assert res.status_code == 302 and res.headers["location"] == github
    # a manifest naming a file that isn't there (yet) isn't trusted either
    (mirror / "latest.yml").write_bytes(_yml("0.7.6"))
    res = await http.get("/download/windows")
    assert res.headers["location"] == github


async def test_mirror_off(
    client: tuple[httpx.AsyncClient, ApiTestContainer], monkeypatch: pytest.MonkeyPatch
) -> None:
    http, container = client
    monkeypatch.setattr(container.settings.web, "win_app_repo", "")
    assert (await http.get("/download/windows")).status_code == 404
    assert (await http.get("/api/cabinet/config")).json()["windows_app_url"] == ""


async def test_site_and_cabinet_get_the_permanent_link(
    client: tuple[httpx.AsyncClient, ApiTestContainer], mirror: Path
) -> None:
    http, _ = client
    assert (await http.get("/api/cabinet/config")).json()["windows_app_url"] == "/download/windows"
    landing = await http.get("/api/cabinet/public/landing")
    assert landing.json()["windows_app_url"] == "/download/windows"


async def test_buyer_letters_link_the_mirror_unless_the_owner_set_a_link(
    client: tuple[httpx.AsyncClient, ApiTestContainer],
    mirror: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.infrastructure.services.user_mail import windows_app_text

    _, container = client
    monkeypatch.setattr(container.settings.web, "public_url", "https://vpn.example")
    async with container.uow() as uow:
        text = await windows_app_text(container, uow, "CipherWay")
        assert text == "наше приложение CipherWay: https://vpn.example/download/windows"
        await container.bot_config.set_values(uow, {"WINDOWS_APP_URL": "https://own.example/w"})
        await uow.commit()
    async with container.uow() as uow:
        assert (await windows_app_text(container, uow, "X")).endswith("https://own.example/w")
    monkeypatch.setattr(container.settings.web, "public_url", "")
    async with container.uow() as uow:
        await container.bot_config.set_values(uow, {"WINDOWS_APP_URL": ""})
        await uow.commit()
        assert await windows_app_text(container, uow, "X") == "Happ или Hiddify"
