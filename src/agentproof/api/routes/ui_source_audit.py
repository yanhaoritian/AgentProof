from __future__ import annotations

import hashlib
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from agentproof.api.routes.ui import _render
from agentproof.config import get_settings
from agentproof.security import source_archive


router = APIRouter(tags=["ui-source-audit"])
_SCRIPT = Path(__file__).resolve().parents[4] / "web" / "static" / "source-audit.js"


@router.get("/source-audit", response_class=HTMLResponse)
def source_audit_page(request: Request) -> HTMLResponse:
    settings = get_settings()
    response = _render(
        request,
        "source_audit.html",
        {
            "source_audit_enabled": settings.source_audit_enabled and settings.app_env == "development",
            "source_audit_asset_version": hashlib.sha256(_SCRIPT.read_bytes()).hexdigest()[:12],
            "source_max_zip_bytes": source_archive.MAX_ARCHIVE_BYTES,
            "source_max_zip_mib": f"{source_archive.MAX_ARCHIVE_BYTES / (1024 * 1024):g}",
            "source_max_member_mib": f"{source_archive.MAX_MEMBER_BYTES / (1024 * 1024):g}",
            "source_max_members": source_archive.MAX_ARCHIVE_MEMBERS,
            "source_max_text_kib": source_archive.MAX_TEXT_FILE_BYTES // 1024,
            "source_max_readable_kib": source_archive.MAX_READABLE_BYTES // 1024,
            "nav_items": [
                {"label": "首页", "url": "/", "current": False},
                {"label": "源码审计", "url": "/source-audit", "current": True},
                {"label": "接口验收", "url": "/ui/test-my-agent", "current": False},
            ],
        },
    )
    response.headers.update(
        {
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "X-Robots-Tag": "noindex, nofollow",
            "Content-Security-Policy": (
                "default-src 'self'; script-src 'self'; style-src 'self'; "
                "img-src 'self' data:; connect-src 'self'; object-src 'none'; "
                "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
            ),
        }
    )
    return response
