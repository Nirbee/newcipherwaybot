"""Permanent download links (public, no auth).

``/download/windows`` — the Windows app installer: a redirect to the current
``/download/win/<setup.exe>`` named by the mirrored ``latest.yml`` (the folder Caddy serves,
filled by the worker — see infrastructure/services/win_app.py), or to the latest GitHub release
page while nothing is mirrored yet. The file name comes from our own validated manifest, never
from the request, so this is not an open redirect.
"""

from __future__ import annotations

import asyncio
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import RedirectResponse

from src.infrastructure.di import AppContainer
from src.infrastructure.services.win_app import (
    DOWNLOAD_PATH,
    PUBLIC_PREFIX,
    REPO_RE,
    current_installer,
)
from src.web.deps import get_container

router = APIRouter(tags=["downloads"])


@router.api_route(DOWNLOAD_PATH, methods=["GET", "HEAD"], include_in_schema=False)
async def windows_installer(container: AppContainer = Depends(get_container)) -> RedirectResponse:
    web = container.settings.web
    if not web.win_app_repo or not REPO_RE.fullmatch(web.win_app_repo):
        raise HTTPException(404, "Приложение для Windows недоступно")
    name = await asyncio.to_thread(current_installer, web.win_app_dir)
    url = (
        PUBLIC_PREFIX + quote(name)
        if name
        else f"https://github.com/{web.win_app_repo}/releases/latest"
    )
    # Not cached: the target moves with every release.
    return RedirectResponse(url, status_code=302, headers={"Cache-Control": "no-store"})
