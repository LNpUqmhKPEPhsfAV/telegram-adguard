"""概览、日志与恢复。"""
from __future__ import annotations

import logging

from ..admin_actions import AdminActionError, restore_log_entry
from ..ai import CATEGORY_LABELS
from ..utils import day_key, utcnow
from datetime import timedelta
from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from typing import Any
from urllib.parse import urlencode

from ..web_support import (
    IMAGE_MODE_LABELS,
    LOG_PAGE_SIZE,
    RESTORED_OPTIONS,
    SOURCE_LABELS,
    _clamp_page,
    _clean_date,
    _page_url,
    _safe_next,
)

logger = logging.getLogger("app.webui")


def register_dashboard_routes(app, deps):
    actor_name = deps.actor_name
    allowed_chats = deps.allowed_chats
    base_ctx = deps.base_ctx
    chat_groups = deps.chat_groups
    current_path = deps.current_path
    flash = deps.flash
    is_super = deps.is_super
    page_of = deps.page_of
    render = deps.render
    repo = deps.repo
    require_permission = deps.require_permission
    session_role = deps.session_role
    tz = deps.tz
    verify_csrf = deps.verify_csrf

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request):
        stats_chats = allowed_chats(request, "stats")
        if session_role(request) == "user" or (stats_chats is not None and not stats_chats):
            return RedirectResponse("/tickets", status_code=303)
        settings = repo.get_settings()
        now = utcnow()
        today = day_key(now, tz)
        today_local = now.astimezone(tz)
        days = [
            (today_local.date() - timedelta(days=offset)).isoformat()
            for offset in range(6, -1, -1)
        ]
        if stats_chats is None or len(stats_chats) == 1:
            overview = repo.stats_overview(
                days, today, tz=tz, chat_id=stats_chats[0] if stats_chats else None
            )
        else:
            parts = [repo.stats_overview(days, today, tz=tz, chat_id=cid) for cid in stats_chats]
            overview = {"today": {}, "trend": [], "categories": []}
            for key in parts[0]["today"]:
                overview["today"][key] = sum(int(part["today"].get(key, 0)) for part in parts)
            for index, day in enumerate(days):
                row: dict[str, Any] = {"day": day}
                for key, value in parts[0]["trend"][index].items():
                    if key != "day":
                        row[key] = sum(int(part["trend"][index].get(key, 0)) for part in parts)
                overview["trend"].append(row)
            merged: dict[str, int] = {}
            for part in parts:
                for cat in part["categories"]:
                    merged[str(cat["category"])] = merged.get(str(cat["category"]), 0) + int(cat["count"])
            overview["categories"] = [
                {"category": key, "count": value}
                for key, value in sorted(merged.items(), key=lambda item: (-item[1], item[0]))
            ]
        trend = overview["trend"]
        trend_max = max([int(row["ads_detected"]) for row in trend] + [1])
        for row in trend:
            row["height"] = round(int(row["ads_detected"]) / trend_max * 100, 1)
        categories = []
        palette = ["#0f766e", "#0284c7", "#7c3aed", "#d97706", "#dc2626", "#64748b", "#0891b2"]
        category_total = sum(int(cat["count"]) for cat in overview["categories"])
        for index, cat in enumerate(overview["categories"]):
            count = int(cat["count"])
            categories.append(
                {
                    "category": cat["category"],
                    "count": count,
                    "label": CATEGORY_LABELS.get(cat["category"], cat["category"] or "其他"),
                    "pct": round(count / category_total * 100, 1) if category_total else 0,
                    "color": palette[index % len(palette)],
                }
            )
        log_chats = allowed_chats(request, "logs")
        latest = (
            repo.list_logs(page=1, page_size=6, chat_ids=log_chats)["items"]
            if log_chats is None or log_chats
            else []
        )
        pool_total = repo.list_pool(page=1, page_size=1)["total"] if is_super(request) else 0
        whitelist_chats = allowed_chats(request, "whitelist")
        whitelist_total = (
            repo.list_whitelist(page=1, page_size=1, chat_ids=whitelist_chats)["total"]
            if is_super(request) or whitelist_chats
            else 0
        )
        ticket_chats = allowed_chats(request, "tickets")
        open_tickets = (
            repo.list_tickets(page=1, page_size=1, status="open", chat_ids=ticket_chats)["total"]
            if is_super(request) or ticket_chats
            else 0
        )
        return render(
            request,
            "dashboard.html",
            **base_ctx(
                request,
                today=overview["today"],
                trend=trend,
                categories=categories,
                latest=latest,
                settings=settings,
                pool_total=pool_total,
                whitelist_total=whitelist_total,
                open_tickets=open_tickets,
                today_label=today_local.strftime("%Y-%m-%d"),
                image_mode_label=IMAGE_MODE_LABELS.get(settings["image_scan_mode"], settings["image_scan_mode"]),
            ),
        )


    @app.get("/logs", response_class=HTMLResponse)
    async def logs_page(request: Request):
        perm_chats = require_permission(request, "logs")
        params = request.query_params
        q = params.get("q", "").strip()[:120]
        category = params.get("category", "").strip()
        if category not in CATEGORY_LABELS:
            category = ""
        source = params.get("source", "").strip()
        if source not in SOURCE_LABELS:
            source = ""
        restored = params.get("restored", "").strip()
        if restored not in {"yes", "no"}:
            restored = ""
        chat_id: int | None = None
        chat_raw = params.get("chat_id", "").strip()
        if chat_raw:
            try:
                chat_id = int(chat_raw)
            except ValueError:
                chat_id = None
        if chat_id is not None and perm_chats is not None and chat_id not in perm_chats:
            raise HTTPException(status_code=403, detail="无权查看该群组的日志")
        date = _clean_date(params.get("date"))
        page = _clamp_page(params.get("page"))
        data = page_of(
            lambda page: repo.list_logs(
                page=page,
                page_size=LOG_PAGE_SIZE,
                search=q,
                category=category,
                source=source,
                chat_id=chat_id,
                chat_ids=perm_chats,
                restored=restored,
                date=date,
            ),
            page,
        )
        groups = chat_groups(request, perm_chats)
        filter_values = {
            "q": q,
            "category": category,
            "source": source,
            "restored": restored,
            "chat_id": chat_id,
            "date": date,
        }
        base_qs = urlencode({key: value for key, value in filter_values.items() if value not in ("", None)})
        prev_url = _page_url("/logs", max(1, data["page"] - 1), base_qs)
        next_url = _page_url("/logs", min(data["pages"], data["page"] + 1), base_qs)
        return render(
            request,
            "logs.html",
            **base_ctx(
                request,
                logs=data,
                groups=groups,
                filters=filter_values,
                category_options=list(CATEGORY_LABELS.items()),
                source_options=list(SOURCE_LABELS.items()),
                restored_options=RESTORED_OPTIONS,
                prev_url=prev_url,
                next_url=next_url,
                restore_next=current_path(request),
                page_size=LOG_PAGE_SIZE,
            ),
        )


    @app.post("/logs/{log_id}/restore")
    async def restore_action(request: Request, log_id: int):
        perm_chats = require_permission(request, "restore")
        form = await request.form()
        verify_csrf(request, form.get("csrf_token"))
        next_path = _safe_next(form.get("next"), "/logs")
        log = repo.get_log(log_id)
        if log is None:
            raise HTTPException(status_code=404, detail="日志不存在")
        if perm_chats is not None and int(log["chat_id"]) not in perm_chats:
            raise HTTPException(status_code=403, detail="无权恢复该群组的记录")
        try:
            outcome = await restore_log_entry(
                repo,
                app.state.env,
                log_id,
                actor=actor_name(request),
                note="WebUI 一键恢复误杀",
            )
        except AdminActionError as exc:
            flash(request, "error", str(exc))
        except Exception:
            logger.exception("web restore failed for log %s", log_id)
            flash(request, "error", "恢复失败：机器人接口调用异常，请稍后重试并查看日志。")
        else:
            parts = ["已记录恢复并回喂误杀样本库。"]
            if outcome.log.get("punishment") == "decline_join":
                parts.append("入群申请已拒绝，无法自动重放，请通知对方重新申请入群。")
            if outcome.warnings:
                parts.append("部分处罚未能解除：" + "；".join(outcome.warnings)[:280])
                flash(request, "warning", " ".join(parts))
            else:
                flash(request, "success", " ".join(parts))
        return RedirectResponse(next_path, status_code=303)
