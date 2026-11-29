"""Windows-app downloads mirror (infrastructure/services/win_app.py): the latest GitHub release
copied into the folder Caddy serves — verified, atomic, two builds kept, GitHub hosts only."""

from __future__ import annotations

import base64
import hashlib
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx

from src.infrastructure.services import win_app

REPO = "Nirbee/CipherWay"
API = f"https://api.github.com/repos/{REPO}/releases/latest"
GH = f"https://github.com/{REPO}/releases/download"
ASSETS = "https://release-assets.githubusercontent.com/github-production-release-asset"


def _exe(version: str) -> bytes:
    return b"MZ" + version.encode() * 1000


def _yml(version: str, body: bytes | None = None, *, sha: str | None = None) -> bytes:
    """latest.yml exactly as electron-builder writes it."""
    body = _exe(version) if body is None else body
    sha = sha or base64.b64encode(hashlib.sha512(body).digest()).decode()
    name = f"CipherWay-VPN-{version}-setup.exe"
    return (
        f"version: {version}\n"
        f"files:\n"
        f"  - url: {name}\n"
        f"    sha512: {sha}\n"
        f"    size: {len(body)}\n"
        f"path: {name}\n"
        f"sha512: {sha}\n"
        f"releaseDate: '2026-11-27T12:51:41.217Z'\n"
    ).encode()


class _Release:
    """A fake GitHub: the API + assets behind github.com → release-assets redirects."""

    def __init__(self, router: respx.MockRouter) -> None:
        self.router = router
        self.etag = ""
        self.api_calls = 0

    def publish(
        self,
        version: str,
        *,
        exe: bytes | None = None,
        yml: bytes | None = None,
        exe_response: httpx.Response | None = None,
        exe_location: str | None = None,
    ) -> dict[str, respx.Route]:
        name = f"CipherWay-VPN-{version}-setup.exe"
        exe = _exe(version) if exe is None else exe
        files = {
            "latest.yml": yml if yml is not None else _yml(version),
            name: exe,
            f"{name}.blockmap": b"BLOCKMAP-" + version.encode(),
        }
        self.etag = f'W/"{version}"'
        assets = [
            {"name": n, "size": len(b), "browser_download_url": f"{GH}/v{version}/{n}"}
            for n, b in files.items()
        ]
        release = {"tag_name": f"v{version}", "assets": assets}

        def api(request: httpx.Request) -> httpx.Response:
            self.api_calls += 1
            if request.headers.get("if-none-match") == self.etag:
                return httpx.Response(304)
            return httpx.Response(200, json=release, headers={"ETag": self.etag})

        self.router.get(API).mock(side_effect=api)
        routes = {}
        for n, body in files.items():
            target = f"{ASSETS}/{version}/{n}"
            location = exe_location if (n == name and exe_location) else target
            self.router.get(f"{GH}/v{version}/{n}").mock(
                return_value=httpx.Response(302, headers={"Location": location})
            )
            response = exe_response if (n == name and exe_response) else None
            routes[n] = self.router.get(target).mock(
                return_value=response or httpx.Response(200, content=body)
            )
        return routes


@pytest.fixture
def github() -> AsyncIterator[_Release]:
    with respx.mock(assert_all_called=False) as router:
        yield _Release(router)


def _names(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir() if p.is_file())


def _no_leftovers(folder: Path) -> None:
    partial = folder / win_app.PARTIAL
    assert not partial.exists() or list(partial.iterdir()) == []


async def test_new_release_is_published_files_first_manifest_byte_for_byte(
    tmp_path: Path, github: _Release
) -> None:
    routes = github.publish("0.7.6")
    result = await win_app.sync(tmp_path, REPO)
    assert result == {"status": "updated", "version": "0.7.6", "etag": 'W/"0.7.6"'}
    assert _names(tmp_path) == [
        "CipherWay-VPN-0.7.6-setup.exe",
        "CipherWay-VPN-0.7.6-setup.exe.blockmap",
        "latest.yml",
    ]
    assert (tmp_path / "latest.yml").read_bytes() == _yml("0.7.6")  # untouched
    assert (tmp_path / "CipherWay-VPN-0.7.6-setup.exe").read_bytes() == _exe("0.7.6")
    assert routes["CipherWay-VPN-0.7.6-setup.exe"].call_count == 1
    _no_leftovers(tmp_path)
    assert win_app.current_installer(tmp_path) == "CipherWay-VPN-0.7.6-setup.exe"


async def test_unchanged_release_downloads_nothing(tmp_path: Path, github: _Release) -> None:
    routes = github.publish("0.7.6")
    first = await win_app.sync(tmp_path, REPO)
    # the same ETag → one 304 from the API, nothing else
    assert await win_app.sync(tmp_path, REPO, etag=first["etag"]) == {"status": "unchanged"}
    assert routes["latest.yml"].call_count == 1
    # no ETag (e.g. Redis was flushed): latest.yml is read, the build is the same → no exe
    again = await win_app.sync(tmp_path, REPO)
    assert again["status"] == "unchanged" and again["version"] == "0.7.6"
    assert routes["CipherWay-VPN-0.7.6-setup.exe"].call_count == 1
    assert routes["CipherWay-VPN-0.7.6-setup.exe.blockmap"].call_count == 1


async def test_current_and_previous_builds_are_kept_older_removed(
    tmp_path: Path, github: _Release
) -> None:
    for version in ("0.7.4", "0.7.5", "0.7.6"):
        github.publish(version)
        assert (await win_app.sync(tmp_path, REPO))["status"] == "updated"
    assert _names(tmp_path) == [
        "CipherWay-VPN-0.7.5-setup.exe",
        "CipherWay-VPN-0.7.5-setup.exe.blockmap",  # the installed build's, for differential
        "CipherWay-VPN-0.7.6-setup.exe",
        "CipherWay-VPN-0.7.6-setup.exe.blockmap",
        "latest.yml",
    ]
    assert (tmp_path / "latest.yml").read_bytes() == _yml("0.7.6")


async def test_wrong_sha512_publishes_nothing(tmp_path: Path, github: _Release) -> None:
    github.publish("0.7.5")
    await win_app.sync(tmp_path, REPO)
    before = (tmp_path / "latest.yml").read_bytes()
    bad_sha = base64.b64encode(hashlib.sha512(b"something else").digest()).decode()
    github.publish("0.7.6", yml=_yml("0.7.6", sha=bad_sha))
    result = await win_app.sync(tmp_path, REPO)
    assert result["status"] == "error" and "sha512" in result["error"]
    assert (tmp_path / "latest.yml").read_bytes() == before  # still the old, working build
    assert "CipherWay-VPN-0.7.6-setup.exe" not in _names(tmp_path)
    _no_leftovers(tmp_path)


class _Broken(httpx.AsyncByteStream):
    """The connection drops half-way through the installer."""

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b"MZ" + b"x" * 1000
        raise httpx.ReadError("connection reset")


async def test_dropped_connection_is_retried_next_time(tmp_path: Path, github: _Release) -> None:
    github.publish("0.7.6", exe_response=httpx.Response(200, stream=_Broken()))
    result = await win_app.sync(tmp_path, REPO)
    assert result["status"] == "error"
    assert _names(tmp_path) == []  # no manifest naming a half-written file
    _no_leftovers(tmp_path)
    github.publish("0.7.6")
    assert (await win_app.sync(tmp_path, REPO))["status"] == "updated"


async def test_truncated_download_is_refused(tmp_path: Path, github: _Release) -> None:
    github.publish("0.7.6", exe_response=httpx.Response(200, content=_exe("0.7.6")[:100]))
    result = await win_app.sync(tmp_path, REPO)
    assert result["status"] == "error" and "size mismatch" in result["error"]
    assert _names(tmp_path) == []


async def test_redirect_to_a_foreign_host_is_not_followed(tmp_path: Path, github: _Release) -> None:
    evil = github.router.get("https://evil.example/x.exe").mock(
        return_value=httpx.Response(200, content=_exe("0.7.6"))
    )
    github.publish("0.7.6", exe_location="https://evil.example/x.exe")
    result = await win_app.sync(tmp_path, REPO)
    assert result["status"] == "error" and "evil.example" in result["error"]
    assert not evil.called
    assert _names(tmp_path) == []
    # plain http to an allowed host is refused as well
    github.publish("0.7.6", exe_location="http://release-assets.githubusercontent.com/x.exe")
    assert (await win_app.sync(tmp_path, REPO))["status"] == "error"


async def test_oversized_installer_is_refused(
    tmp_path: Path, github: _Release, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(win_app, "_MAX_BYTES", 500)
    github.publish("0.7.6")
    assert (await win_app.sync(tmp_path, REPO))["status"] == "error"
    assert _names(tmp_path) == []


async def test_no_release_and_github_down(tmp_path: Path) -> None:
    with respx.mock() as router:
        router.get(API).mock(return_value=httpx.Response(404))
        assert await win_app.sync(tmp_path, REPO) == {"status": "no release"}
        router.get(API).mock(side_effect=httpx.ConnectError("down"))
        assert (await win_app.sync(tmp_path, REPO))["status"] == "error"


def test_manifest_names_and_hashes_are_validated() -> None:
    good = _yml("0.7.6")
    manifest = win_app.parse_manifest(good)
    assert manifest is not None
    assert manifest.path == "CipherWay-VPN-0.7.6-setup.exe" and manifest.size == len(_exe("0.7.6"))
    for bad in (
        good.replace(b"path: CipherWay", b"path: ../CipherWay"),
        good.replace(b"CipherWay-VPN-0.7.6-setup.exe", b"a/b.exe"),
        good.replace(b"sha512: ", b"sha512: xx"),
        b"\xff\xfe",
        b"",
    ):
        assert win_app.parse_manifest(bad) is None


# --- the worker task: lock, ETag, the failure alert -------------------------------------------


class _Redis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def set(self, key: str, value: str, nx: bool = False, ex: int | None = None) -> bool:
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def delete(self, *keys: str) -> int:
        return sum(1 for k in keys if self.store.pop(k, None) is not None)

    async def incr(self, key: str) -> int:
        self.store[key] = str(int(self.store.get(key, "0")) + 1)
        return int(self.store[key])

    async def expire(self, key: str, seconds: int) -> bool:
        return key in self.store


class _Notifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str | None]] = []

    async def notify_admins(self, text: str, *, topic: str | None = None) -> None:
        self.sent.append((text, topic))


def _container(folder: Path, repo: str = REPO) -> Any:
    return SimpleNamespace(
        settings=SimpleNamespace(web=SimpleNamespace(win_app_repo=repo, win_app_dir=str(folder))),
        redis=_Redis(),
        notifier=_Notifier(),
    )


async def test_task_remembers_the_etag_and_holds_a_lock(tmp_path: Path, github: _Release) -> None:
    github.publish("0.7.6")
    container = _container(tmp_path)
    assert await win_app.sync_if_enabled(container) == {"status": "updated", "version": "0.7.6"}
    assert container.redis.store["winapp:etag:nirbee/cipherway"] == 'W/"0.7.6"'
    assert "winapp:sync" not in container.redis.store  # the lock is released
    assert await win_app.sync_if_enabled(container) == {"status": "unchanged"}  # 304
    container.redis.store["winapp:sync"] = "1"  # another run in progress
    assert await win_app.sync_if_enabled(container) == {"status": "busy"}
    assert await win_app.sync_if_enabled(_container(tmp_path, repo="")) == {}
    assert await win_app.sync_if_enabled(_container(tmp_path, repo="no slash")) == {
        "status": "bad repo"
    }


async def test_an_hour_of_failures_alerts_the_admins_once(tmp_path: Path) -> None:
    container = _container(tmp_path)
    with respx.mock() as router:
        router.get(API).mock(side_effect=httpx.ConnectError("down"))
        for _ in range(5):
            assert (await win_app.sync_if_enabled(container))["status"] == "error"
        assert container.notifier.sent == []
        for _ in range(5):  # the 6th failure alerts, the next ones within 6 h don't
            await win_app.sync_if_enabled(container)
    assert len(container.notifier.sent) == 1
    text, topic = container.notifier.sent[0]
    assert topic == "alerts" and "6 неудачных синхронизаций" in text and "down" in text
    with respx.mock(assert_all_called=False) as router:
        _Release(router).publish("0.7.6")
        assert (await win_app.sync_if_enabled(container))["status"] == "updated"
    assert len(container.notifier.sent) == 2 and "снова" in container.notifier.sent[1][0]
    assert "winapp:fails" not in container.redis.store
