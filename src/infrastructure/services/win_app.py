"""Mirror of the Windows app's releases on our server (``/download/win/*``, served by Caddy).

The installer and electron-updater's files — ``latest.yml``, ``<name>-setup.exe`` and its
``.blockmap`` — are published in the GitHub Releases of ``WEB__WIN_APP_REPO``; GitHub stays the
source and the fallback. The worker's task (every 10 min) asks the GitHub API for the latest
release (with its ETag — an unchanged release costs one 304), reads its ``latest.yml`` and, when
that names a build we don't have yet, downloads the exe (its sha512 from ``latest.yml`` is
checked before anything is published) and the blockmap into ``.partial/``, renames them in and
swaps ``latest.yml`` in LAST — a client never sees a manifest naming a file that isn't there.
The current and the previous build stay (the updater's differential download reads the
installed build's blockmap); older ones are removed. HTTPS only and only GitHub hosts —
redirects included; 300 MB per file; one run at a time (Redis lock); a network error is logged
and retried on the next tick; after ~an hour of failures in a row (the apps would silently stop
seeing updates — the server answers «no update» and GitHub isn't asked) the admins get an
alert, at most once per 6 hours, and a note when it works again. ``/download/windows`` (web)
redirects to the current installer.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hmac
import json
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from src.core.logging import get_logger

if TYPE_CHECKING:
    from src.infrastructure.di import AppContainer

log = get_logger(__name__)

LATEST = "latest.yml"
DOWNLOAD_PATH = "/download/windows"  # the permanent link (web) -> the current installer
PUBLIC_PREFIX = "/download/win/"  # where Caddy serves the folder
PARTIAL = ".partial"  # downloads in progress — inside the folder (same volume: atomic rename)
_API = "https://api.github.com/repos/{repo}/releases/latest"
_HOSTS = frozenset(
    {
        "api.github.com",
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)
REPO_RE = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")
_FILE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,150}\.exe")
_VERSION_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}")
_MAX_BYTES = 300 * 1024 * 1024  # one file (the installer is ~120 MB)
_MAX_MANIFEST = 64 * 1024
_MAX_API = 2 * 1024 * 1024
_MAX_REDIRECTS = 5
_TOTAL_TIMEOUT = 900.0  # the whole run
_LOCK_KEY = "winapp:sync"
_ETAG_KEY = "winapp:etag:{repo}"
_ETAG_TTL = 7 * 86400
_FAILS_KEY = "winapp:fails"
_ALERT_AFTER = 6  # failed runs in a row (the task runs every 10 min → ~1 hour)
_ALERT_KEY = "winapp:alert"  # rate limit of the alert
_ALERT_EVERY = 6 * 3600
_ALERTED_KEY = "winapp:alerted"  # an alert went out → say so when it recovers
_UA = "cipherway-win-app-mirror"


class SyncError(Exception):
    pass


@dataclass(frozen=True)
class Manifest:
    """What we need from electron-updater's ``latest.yml``."""

    version: str
    path: str  # the setup exe, relative to the folder
    sha512: str  # base64, as electron-updater checks it
    size: int | None

    @property
    def blockmap(self) -> str:
        return f"{self.path}.blockmap"


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


def parse_manifest(raw: bytes) -> Manifest | None:
    """``latest.yml`` → Manifest, or None when it isn't a sane one. A tiny reader for the flat
    shape electron-builder writes (``version``/``path``/``sha512`` + a ``files`` list) — no
    YAML library, nothing in it is evaluated; names and hashes are validated."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    top: dict[str, str] = {}
    files: list[dict[str, str]] = []
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            key, sep, value = line.partition(":")
            if sep:
                top[key.strip()] = _unquote(value)
            continue
        item = line.strip()
        if item.startswith("- "):
            files.append({})
            item = item[2:]
        key, sep, value = item.partition(":")
        if sep and files:
            files[-1][key.strip()] = _unquote(value)
    path = top.get("path") or (files[0].get("url", "") if files else "")
    entry = next((f for f in files if f.get("url") == path), {})
    sha512 = top.get("sha512") or entry.get("sha512", "")
    version = top.get("version", "")
    if not (_VERSION_RE.fullmatch(version) and _FILE_RE.fullmatch(path)):
        return None
    try:
        if len(base64.b64decode(sha512, validate=True)) != 64:
            return None
    except (binascii.Error, ValueError):
        return None
    size_s = entry.get("size", "")
    return Manifest(version, path, sha512, int(size_s) if size_s.isdigit() else None)


def read_manifest(directory: str | Path) -> Manifest | None:
    """The published ``latest.yml`` of the folder (None — nothing published / unreadable)."""
    target = Path(directory) / LATEST
    try:
        if target.stat().st_size > _MAX_MANIFEST:
            return None
        return parse_manifest(target.read_bytes())
    except OSError:
        return None


def current_installer(directory: str | Path) -> str | None:
    """File name of the installer ``latest.yml`` points at — only when it is really there."""
    manifest = read_manifest(directory)
    if manifest is None or not (Path(directory) / manifest.path).is_file():
        return None
    return manifest.path


def _allowed(url: str) -> bool:
    """Requests (redirects included) only over HTTPS and only to GitHub's hosts."""
    try:
        parts = httpx.URL(url)
    except (httpx.InvalidURL, ValueError):
        return False
    return parts.scheme == "https" and (parts.host or "").lower() in _HOSTS


@asynccontextmanager
async def _open(
    client: httpx.AsyncClient, url: str, headers: dict[str, str] | None = None
) -> AsyncIterator[httpx.Response]:
    """GET following redirects by hand — every hop must pass ``_allowed``."""
    for _ in range(_MAX_REDIRECTS + 1):
        if not _allowed(url):
            raise SyncError(f"refused to fetch from {httpx.URL(url).host or url[:80]!r}")
        async with client.stream("GET", url, headers=headers) as res:
            if res.has_redirect_location:  # not is_redirect: a 304 is 3xx too
                url = str(res.url.join(res.headers.get("location", "")))
                continue
            yield res
            return
    raise SyncError("too many redirects")


def _too_big(res: httpx.Response, limit: int) -> bool:
    declared = res.headers.get("content-length", "")
    return declared.isdigit() and int(declared) > limit


async def _read(res: httpx.Response, limit: int) -> bytes:
    if _too_big(res, limit):
        raise SyncError("response too large")
    buf = bytearray()
    async for chunk in res.aiter_bytes():
        buf += chunk
        if len(buf) > limit:
            raise SyncError("response too large")
    return bytes(buf)


async def _fetch(client: httpx.AsyncClient, url: str, limit: int) -> bytes:
    async with _open(client, url, {"User-Agent": _UA}) as res:
        res.raise_for_status()
        return await _read(res, limit)


async def _download(
    client: httpx.AsyncClient, url: str, dest: Path, *, expected_size: int | None
) -> str:
    """Stream ``url`` into ``dest`` (bounded); returns the base64 sha512 of what was written."""
    import hashlib

    digest = hashlib.sha512()
    size = 0
    async with _open(client, url, {"User-Agent": _UA}) as res:
        res.raise_for_status()
        if _too_big(res, _MAX_BYTES):
            raise SyncError("file too large")
        with dest.open("wb") as fh:
            async for chunk in res.aiter_bytes():
                size += len(chunk)
                if size > _MAX_BYTES:
                    raise SyncError("file too large")
                digest.update(chunk)
                fh.write(chunk)
    if expected_size is not None and size != expected_size:
        raise SyncError(f"size mismatch: {size} != {expected_size}")
    return base64.b64encode(digest.digest()).decode()


def _asset_url(assets: dict[str, dict[str, Any]], name: str) -> str:
    url = (assets.get(name) or {}).get("browser_download_url")
    if not isinstance(url, str):
        raise SyncError(f"release has no {name}")
    return url


def _prune(folder: Path, keep: set[str]) -> None:
    """Drop installers/blockmaps of builds older than the current and the previous one."""
    for item in folder.iterdir():
        if item.is_file() and item.name.endswith((".exe", ".blockmap")) and item.name not in keep:
            with suppress(OSError):
                item.unlink()


async def _sync(
    client: httpx.AsyncClient, folder: Path, repo: str, etag: str | None
) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": _UA,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if etag:
        headers["If-None-Match"] = etag
    async with _open(client, _API.format(repo=repo), headers) as res:
        if res.status_code == 304:
            return {"status": "unchanged"}
        if res.status_code == 404:
            return {"status": "no release"}
        res.raise_for_status()
        release = json.loads(await _read(res, _MAX_API))
        new_etag = res.headers.get("etag", "")
    assets = {
        a["name"]: a
        for a in (release.get("assets") if isinstance(release, dict) else None) or []
        if isinstance(a, dict) and isinstance(a.get("name"), str)
    }
    raw = await _fetch(client, _asset_url(assets, LATEST), _MAX_MANIFEST)
    manifest = parse_manifest(raw)
    if manifest is None:
        raise SyncError("latest.yml is unreadable")
    current = read_manifest(folder)
    has_blockmap = manifest.blockmap in assets
    if (
        current == manifest
        and (folder / manifest.path).is_file()
        and (not has_blockmap or (folder / manifest.blockmap).is_file())
    ):
        return {"status": "unchanged", "version": manifest.version, "etag": new_etag}
    asset_size = (assets.get(manifest.path) or {}).get("size")
    if isinstance(asset_size, int) and asset_size > _MAX_BYTES:
        raise SyncError("installer too large")

    partial = folder / PARTIAL
    partial.mkdir(exist_ok=True)
    tmp_exe = partial / f"{manifest.path}.part"
    tmp_map = partial / f"{manifest.blockmap}.part"
    tmp_yml = partial / f"{LATEST}.part"
    try:
        got = await _download(
            client,
            _asset_url(assets, manifest.path),
            tmp_exe,
            expected_size=manifest.size if manifest.size is not None else asset_size,
        )
        if not hmac.compare_digest(got, manifest.sha512):
            raise SyncError("sha512 of the installer doesn't match latest.yml")
        if has_blockmap:
            await _download(
                client,
                _asset_url(assets, manifest.blockmap),
                tmp_map,
                expected_size=(assets[manifest.blockmap] or {}).get("size"),
            )
        # Files first, the manifest that names them last.
        os.replace(tmp_exe, folder / manifest.path)
        if has_blockmap:
            os.replace(tmp_map, folder / manifest.blockmap)
        tmp_yml.write_bytes(raw)
        os.replace(tmp_yml, folder / LATEST)
    finally:
        for tmp in (tmp_exe, tmp_map, tmp_yml):
            with suppress(OSError):
                tmp.unlink()
    keep = {manifest.path, manifest.blockmap}
    if current is not None:
        keep |= {current.path, current.blockmap}
    _prune(folder, keep)
    log.info(
        "windows app mirrored",
        version=manifest.version,
        previous=current.version if current else None,
    )
    return {"status": "updated", "version": manifest.version, "etag": new_etag}


async def sync(directory: str | Path, repo: str, *, etag: str | None = None) -> dict[str, str]:
    """One pass: the latest release of ``repo`` into ``directory``. Never raises — returns
    ``status`` (updated / unchanged / no release / error), ``version`` and the API ``etag``."""
    folder = Path(directory)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        async with (
            asyncio.timeout(_TOTAL_TIMEOUT),
            httpx.AsyncClient(
                timeout=httpx.Timeout(30.0, read=120.0), follow_redirects=False
            ) as client,
        ):
            return await _sync(client, folder, repo, etag)
    except TimeoutError:
        log.warning("windows app mirror timed out", repo=repo)
        return {"status": "error", "error": "timeout"}
    except Exception as exc:  # network / GitHub / disk / a bad file — retried next tick
        error = str(exc)[:200] or type(exc).__name__
        log.warning("windows app mirror failed", repo=repo, error=error)
        return {"status": "error", "error": error}


async def sync_if_enabled(container: AppContainer) -> dict[str, str]:
    """Worker task body: off with an empty ``WEB__WIN_APP_REPO``; one run at a time; the API
    ETag is remembered only after a good run and only while the files are still on disk."""
    web = container.settings.web
    repo = web.win_app_repo
    if not repo:
        return {}
    if not REPO_RE.fullmatch(repo):
        log.warning("windows app mirror: WEB__WIN_APP_REPO must be owner/name", repo=repo[:100])
        return {"status": "bad repo"}
    try:
        if not await container.redis.set(_LOCK_KEY, "1", nx=True, ex=int(_TOTAL_TIMEOUT) + 60):
            return {"status": "busy"}
    except Exception:
        return {}
    etag_key = _ETAG_KEY.format(repo=repo.lower())
    try:
        etag: Any = None
        if current_installer(web.win_app_dir) is not None:
            with suppress(Exception):
                etag = await container.redis.get(etag_key)
        if isinstance(etag, bytes):
            etag = etag.decode()
        result = await sync(web.win_app_dir, repo, etag=etag or None)
        new_etag = result.pop("etag", "")
        if new_etag:
            with suppress(Exception):
                await container.redis.set(etag_key, new_etag, ex=_ETAG_TTL)
        await _watch_failures(container, repo, result)
        return result
    finally:
        with suppress(Exception):
            await container.redis.delete(_LOCK_KEY)


async def _watch_failures(container: AppContainer, repo: str, result: dict[str, str]) -> None:
    """Count failed runs in a row; past _ALERT_AFTER — an alert to the admins (once per
    _ALERT_EVERY); the first good run after an alert says it recovered. Best-effort."""
    redis = container.redis
    try:
        if result.get("status") != "error":
            await redis.delete(_FAILS_KEY)
            if await redis.delete(_ALERTED_KEY):
                await container.notifier.notify_admins(
                    "✅ Зеркало приложения для Windows снова забирает релизы с GitHub "
                    f"({repo}). На сервере версия {result.get('version') or '—'}.",
                    topic="alerts",
                )
            return
        fails = int(await redis.incr(_FAILS_KEY))
        await redis.expire(_FAILS_KEY, 7 * 86400)
        if fails < _ALERT_AFTER:
            return
        if not await redis.set(_ALERT_KEY, "1", nx=True, ex=_ALERT_EVERY):
            return
        await redis.set(_ALERTED_KEY, "1", ex=30 * 86400)
        local = read_manifest(container.settings.web.win_app_dir)
        await container.notifier.notify_admins(
            f"⚠️ Зеркало приложения для Windows: {fails} неудачных синхронизаций с GitHub "
            f"({repo}) подряд (~{fails * 10} мин). На сервере остаётся версия "
            f"{local.version if local else '— (файлов нет)'}: приложения не увидят новые "
            "обновления, пока это не исправится. Последняя ошибка: "
            f"{result.get('error') or '—'}. Подробности — в логах worker "
            "(строки «windows app mirror»).",
            topic="alerts",
        )
    except Exception as exc:
        log.warning("windows app mirror: failure watch failed", error=str(exc)[:200])
