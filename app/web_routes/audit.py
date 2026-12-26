"""审计与备份。"""
from __future__ import annotations

import logging

from ..utils import utcnow
from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from urllib.parse import urlencode

from ..web_support import (
    _clamp_page,
    _page_url,
)

logger = logging.getLogger("app.webui")


def register_audit_routes(app, deps):
    base_ctx = deps.base_ctx
    page_of = deps.page_of
    render = deps.render
    repo = deps.repo
    require_super = deps.require_super

    @app.get("/audit", response_class=HTMLResponse)
    async def audit_page(request: Request):
        require_super(request)
        q = request.query_params.get("q", "").strip()[:120]
        page = _clamp_page(request.query_params.get("page"))
        data = page_of(lambda page: repo.list_audit(page=page, page_size=50, search=q), page)
        base_qs = urlencode({"q": q}) if q else ""
        prev_url = _page_url("/audit", max(1, data["page"] - 1), base_qs)
        next_url = _page_url("/audit", min(data["pages"], data["page"] + 1), base_qs)
        return render(
            request,
            "audit.html",
            **base_ctx(request, audit=data, q=q, prev_url=prev_url, next_url=next_url),
        )


    @app.get("/backup.sqlite")
    async def backup_download(request: Request):
        require_super(request)
        try:
            data = repo.snapshot_bytes()
        except Exception:
            logger.exception("backup download failed")
            raise HTTPException(status_code=500, detail="备份失败，请稍后重试并查看日志")
        filename = f"adguard-backup-{utcnow().strftime('%Y%m%d-%H%M%S')}.sqlite"
        return Response(
            content=data,
            media_type="application/octet-stream",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
