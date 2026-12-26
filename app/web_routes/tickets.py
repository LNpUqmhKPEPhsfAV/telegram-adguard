"""工单。"""
from __future__ import annotations

import logging

from ..ai import AIJudge, TICKET_QUALITY_LABELS
from ..ticket_alerts import alert_ticket
from ..tickets import TICKET_CATEGORIES, TICKET_CATEGORY_LABELS, TICKET_PRIORITIES, TICKET_PRIORITY_LABELS, TICKET_STATUSES, TICKET_STATUS_LABELS
from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from typing import Any
from urllib.parse import urlencode

from ..web_support import (
    QUALITY_OPTIONS,
    _clamp_page,
    _page_url,
)

logger = logging.getLogger("app.webui")


def register_tickets_routes(app, deps):
    assess_ticket_with_ai = deps.assess_ticket_with_ai
    actor_name = deps.actor_name
    allowed_chats = deps.allowed_chats
    base_ctx = deps.base_ctx
    can_view_ticket = deps.can_view_ticket
    env = deps.env
    flash = deps.flash
    is_super = deps.is_super
    page_of = deps.page_of
    render = deps.render
    repo = deps.repo
    session_user_id = deps.session_user_id
    staff_for_ticket_chat = deps.staff_for_ticket_chat
    ticket_staff_mode = deps.ticket_staff_mode
    verify_csrf = deps.verify_csrf

    @app.get("/tickets", response_class=HTMLResponse)
    async def tickets_page(request: Request):
        params = request.query_params
        q = params.get("q", "").strip()[:120]
        status = params.get("status", "").strip()
        if status not in TICKET_STATUSES:
            status = ""
        category = params.get("category", "").strip()
        if category not in TICKET_CATEGORIES:
            category = ""
        quality = params.get("quality", "").strip()
        if quality != "unreviewed" and quality not in TICKET_QUALITY_LABELS:
            quality = ""
        staff_mode = ticket_staff_mode(request)
        mine = params.get("mine") == "1" or not staff_mode
        page = _clamp_page(params.get("page"))
        filters = {"q": q, "status": status, "category": category, "quality": quality, "mine": "1" if mine else ""}

        def load_page(page: int) -> dict[str, Any]:
            kwargs: dict[str, Any] = {
                "page": page,
                "page_size": 20,
                "search": q,
                "status": status,
                "category": category,
                "quality": quality,
            }
            if staff_mode and not mine:
                if not is_super(request):
                    kwargs["chat_ids"] = allowed_chats(request, "tickets")
            else:
                uid = session_user_id(request)
                kwargs["user_id"] = 0 if uid is None else uid
            return repo.list_tickets(**kwargs)

        data = page_of(load_page, page)
        base_qs = urlencode({key: value for key, value in filters.items() if value not in ("", None)})
        prev_url = _page_url("/tickets", max(1, data["page"] - 1), base_qs)
        next_url = _page_url("/tickets", min(data["pages"], data["page"] + 1), base_qs)
        return render(
            request,
            "tickets.html",
            **base_ctx(
                request,
                tickets=data,
                filters=filters,
                staff_mode=staff_mode,
                category_options=list(TICKET_CATEGORY_LABELS.items()),
                ticket_auto_ai_review=bool(repo.get_settings(chat_id=allowed_chats(request, "tickets")[0])["ticket_auto_ai_review"]) if staff_mode and not is_super(request) and len(allowed_chats(request, "tickets") or []) == 1 else True,
                status_options=list(TICKET_STATUS_LABELS.items()),
                quality_options=QUALITY_OPTIONS,
                groups=repo.list_groups() if staff_mode else [],
                prev_url=prev_url,
                next_url=next_url,
            ),
        )


    @app.post("/tickets")
    async def ticket_create(request: Request):
        form = await request.form()
        verify_csrf(request, form.get("csrf_token"))
        subject = str(form.get("subject") or "").strip()[:200]
        body = str(form.get("body") or "").strip()[:5000]
        category = str(form.get("category") or "other").strip()
        if category not in TICKET_CATEGORIES:
            category = "other"
        if len(subject) < 2 or len(body) < 5:
            flash(request, "error", "工单标题至少 2 个字，正文至少 5 个字。")
            return RedirectResponse("/tickets", status_code=303)
        chat_id: int | None = None
        raw_chat = str(form.get("chat_id") or "").strip()
        if raw_chat:
            try:
                chat_id = int(raw_chat)
            except ValueError:
                flash(request, "error", "群组 ID 必须是整数，也可以留空。")
                return RedirectResponse("/tickets", status_code=303)
        related_log_id: int | None = None
        raw_related = str(form.get("related_log_id") or "").strip()
        if raw_related:
            try:
                related_log_id = int(raw_related)
            except ValueError:
                related_log_id = None
        uid = session_user_id(request)
        username = str(request.session.get("user") or "")
        display_name = str(request.session.get("display_name") or username)
        if uid is None and chat_id is not None and not is_super(request):
            flash(request, "error", "请关联 Telegram 账号后再提交指定群组的工单。")
            return RedirectResponse("/tickets", status_code=303)
        ticket_settings = repo.get_settings(chat_id=chat_id)
        auto_review = bool(ticket_settings.get("ticket_auto_ai_review", True))
        ticket_id = repo.create_ticket(
            user_id=0 if uid is None else uid,
            username=username or None,
            display_name=display_name or None,
            chat_id=chat_id,
            subject=subject,
            body=body,
            category=category,
            source="webui",
            related_log_id=related_log_id,
            auto_ai_review=auto_review,
        )
        quality = ""
        if auto_review:
            quality = await assess_ticket_with_ai(repo, AIJudge(app.state.env, repo), ticket_id)
        if getattr(app.state, "notify_bot", None) is not None and ticket_settings.get("alert_enabled", True):
            try:
                await alert_ticket(app.state.notify_bot, repo, ticket_id=ticket_id,
                    settings=ticket_settings, alert_chat_ids=env.alert_chat_ids, ai_quality=quality or "")
            except Exception:
                logger.exception("failed to notify staff for ticket")
        flash(request, "success", f"工单 #{ticket_id} 已创建。")
        return RedirectResponse(f"/tickets/{ticket_id}", status_code=303)


    @app.get("/tickets/{ticket_id}", response_class=HTMLResponse)
    async def ticket_detail(request: Request, ticket_id: int):
        ticket = repo.get_ticket(ticket_id)
        if ticket is None:
            raise HTTPException(status_code=404, detail="工单不存在")
        if not can_view_ticket(request, ticket):
            raise HTTPException(status_code=403, detail="无权查看该工单")
        staff = staff_for_ticket_chat(request, ticket.get("chat_id"))
        messages = repo.list_ticket_messages(ticket_id, include_internal=staff)
        group = None
        if ticket.get("chat_id") is not None:
            group = next(
                (g for g in repo.list_groups() if int(g["chat_id"]) == int(ticket["chat_id"])),
                None,
            )
        return render(
            request,
            "ticket_detail.html",
            **base_ctx(
                request,
                ticket=ticket,
                messages=messages,
                staff_mode=staff,
                group=group,
                status_options=list(TICKET_STATUS_LABELS.items()),
                priority_options=list(TICKET_PRIORITY_LABELS.items()),
            ),
        )


    @app.post("/tickets/{ticket_id}/reply")
    async def ticket_reply(request: Request, ticket_id: int):
        ticket = repo.get_ticket(ticket_id)
        if ticket is None:
            raise HTTPException(status_code=404, detail="工单不存在")
        if not can_view_ticket(request, ticket):
            raise HTTPException(status_code=403, detail="无权回复该工单")
        staff = staff_for_ticket_chat(request, ticket.get("chat_id"))
        form = await request.form()
        verify_csrf(request, form.get("csrf_token"))
        body = str(form.get("body") or "").strip()[:5000]
        if not body:
            flash(request, "error", "回复内容不能为空。")
            return RedirectResponse(f"/tickets/{ticket_id}", status_code=303)
        internal_raw = str(form.get("is_internal") or "").strip().lower()
        is_internal = bool(staff and internal_raw in {"1", "true", "on", "yes"})
        uid = session_user_id(request)
        author = str(request.session.get("display_name") or request.session.get("user") or "用户")
        repo.add_ticket_message(
            ticket_id,
            author_type="staff" if staff else "user",
            author_id=str(uid) if uid is not None else "0",
            author_name=author,
            body=body,
            is_internal=is_internal,
        )
        if staff and not is_internal and ticket.get("status") == "open":
            repo.update_ticket(ticket_id, actor=actor_name(request), status="in_progress")
        flash(request, "success", "回复已提交。")
        return RedirectResponse(f"/tickets/{ticket_id}", status_code=303)


    @app.post("/tickets/{ticket_id}/status")
    async def ticket_status(request: Request, ticket_id: int):
        ticket = repo.get_ticket(ticket_id)
        if ticket is None:
            raise HTTPException(status_code=404, detail="工单不存在")
        if not staff_for_ticket_chat(request, ticket.get("chat_id")):
            raise HTTPException(status_code=403, detail="无权处理该工单")
        form = await request.form()
        verify_csrf(request, form.get("csrf_token"))
        status = str(form.get("status") or "").strip()
        priority = str(form.get("priority") or "").strip()
        if status not in TICKET_STATUSES:
            flash(request, "error", "无效的工单状态。")
            return RedirectResponse(f"/tickets/{ticket_id}", status_code=303)
        changes: dict[str, Any] = {"status": status}
        if priority in TICKET_PRIORITIES:
            changes["priority"] = priority
        repo.update_ticket(ticket_id, actor=actor_name(request), **changes)
        flash(request, "success", "工单状态已更新。")
        return RedirectResponse(f"/tickets/{ticket_id}", status_code=303)


    @app.post("/tickets/{ticket_id}/ai-review")
    async def ticket_ai_review(request: Request, ticket_id: int):
        ticket = repo.get_ticket(ticket_id)
        if ticket is None:
            raise HTTPException(status_code=404, detail="工单不存在")
        if not staff_for_ticket_chat(request, ticket.get("chat_id")):
            raise HTTPException(status_code=403, detail="无权评审该工单")
        form = await request.form()
        verify_csrf(request, form.get("csrf_token"))
        result = await assess_ticket_with_ai(repo, AIJudge(app.state.env, repo), ticket_id)
        if result is None:
            flash(request, "warning", "AI 初筛未完成：没有可用的文本 AI 路由或接口调用失败，请查看服务日志。")
        else:
            flash(request, "success", f"AI 初筛完成：{TICKET_QUALITY_LABELS.get(result.quality, result.quality)}。")
        return RedirectResponse(f"/tickets/{ticket_id}", status_code=303)
