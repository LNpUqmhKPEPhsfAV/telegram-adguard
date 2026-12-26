"""账号池与白名单。"""
from __future__ import annotations

import logging

from ..admin_actions import release_account
from ..utils import to_iso, utcnow
from datetime import timedelta
from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from urllib.parse import urlencode

from ..web_support import (
    _clamp_page,
    _format_dt,
    _page_url,
    _safe_next,
)

logger = logging.getLogger("app.webui")


def register_members_routes(app, deps):
    actor_name = deps.actor_name
    base_ctx = deps.base_ctx
    chat_groups = deps.chat_groups
    current_path = deps.current_path
    flash = deps.flash
    page_of = deps.page_of
    render = deps.render
    repo = deps.repo
    require_permission = deps.require_permission
    require_super = deps.require_super
    tz = deps.tz
    verify_csrf = deps.verify_csrf

    @app.get("/pool", response_class=HTMLResponse)
    async def pool_page(request: Request):
        require_super(request)
        params = request.query_params
        q = params.get("q", "").strip()[:120]
        page = _clamp_page(params.get("page"))
        data = page_of(lambda page: repo.list_pool(page=page, page_size=20, search=q), page)
        now_iso = to_iso(utcnow())
        for item in data["items"]:
            item["expired"] = bool(item.get("expires_at") and item["expires_at"] <= now_iso)
            item["samples"] = repo.get_samples(int(item["user_id"]), limit=5)
        base_qs = urlencode({"q": q}) if q else ""
        prev_url = _page_url("/pool", max(1, data["page"] - 1), base_qs)
        next_url = _page_url("/pool", min(data["pages"], data["page"] + 1), base_qs)
        return render(
            request,
            "pool.html",
            **base_ctx(
                request,
                pool=data,
                q=q,
                settings=repo.get_settings(),
                prev_url=prev_url,
                next_url=next_url,
                pool_next=current_path(request),
            ),
        )


    @app.post("/pool/{user_id}/release")
    async def pool_release(request: Request, user_id: int):
        require_super(request)
        form = await request.form()
        verify_csrf(request, form.get("csrf_token"))
        next_path = _safe_next(form.get("next"), "/pool")
        try:
            days = int(str(form.get("days") or "0").strip())
        except ValueError:
            days = -1
        if days < 0 or days > 3650:
            flash(request, "error", "加白天数需为 0–3650 的整数（0 表示只解封、不加白）。")
            return RedirectResponse(next_path, status_code=303)
        record = repo.get_pool_record(user_id)
        username = record.get("username") if record else None
        try:
            outcome = await release_account(
                repo,
                app.state.env,
                user_id=user_id,
                username=username,
                chat_id=None,
                actor=actor_name(request),
                reason="WebUI 申诉解封",
                whitelist_days=days,
            )
        except Exception:
            logger.exception("web release failed for user %s", user_id)
            flash(request, "error", "解封失败：机器人接口调用异常，请检查 bot 是否仍在群内并有管理员权限。")
        else:
            result = outcome.db_result
            parts = ["已解除 bot 已知群内的禁言/封禁并清除 strikes。"]
            if result.get("pool_cleared"):
                parts.append("账号池记录已删除。")
            if result.get("whitelist_id"):
                expiry = result.get("whitelist_expires_at")
                if expiry:
                    parts.append(
                        f"已添加全局白名单（至 {_format_dt(expiry, tz, '%Y-%m-%d %H:%M')}，{days} 天）。"
                    )
                else:
                    parts.append("已添加永久全局白名单。")
            else:
                parts.append("未添加白名单。")
            if outcome.warnings:
                parts.append("部分群操作未完成：" + "；".join(outcome.warnings)[:280])
                flash(request, "warning", " ".join(parts))
            else:
                flash(request, "success", " ".join(parts))
        return RedirectResponse(next_path, status_code=303)


    @app.get("/whitelist", response_class=HTMLResponse)
    async def whitelist_page(request: Request):
        perm_chats = require_permission(request, "whitelist")
        params = request.query_params
        q = params.get("q", "").strip()[:120]
        page = _clamp_page(params.get("page"))
        data = page_of(
            lambda page: repo.list_whitelist(page=page, page_size=20, search=q, chat_ids=perm_chats),
            page,
        )
        groups = chat_groups(request, perm_chats)
        group_map = {int(group["chat_id"]): group for group in groups}
        now_iso = to_iso(utcnow())
        for item in data["items"]:
            item["expired"] = bool(item.get("expires_at") and item["expires_at"] <= now_iso)
            if item.get("chat_id") is None:
                item["scope_label"] = "全局（所有群）"
            else:
                group = group_map.get(int(item["chat_id"]))
                item["scope_label"] = (
                    (group.get("title") or f"群 {item['chat_id']}") if group else f"群 {item['chat_id']}"
                )
        base_qs = urlencode({"q": q}) if q else ""
        prev_url = _page_url("/whitelist", max(1, data["page"] - 1), base_qs)
        next_url = _page_url("/whitelist", min(data["pages"], data["page"] + 1), base_qs)
        return render(
            request,
            "whitelist.html",
            **base_ctx(
                request,
                whitelist=data,
                groups=groups,
                q=q,
                prev_url=prev_url,
                next_url=next_url,
                whitelist_next=current_path(request),
                prefill_user_id=params.get("user_id", "").strip()[:32],
            ),
        )


    @app.post("/whitelist/add")
    async def whitelist_add(request: Request):
        perm_chats = require_permission(request, "whitelist")
        form = await request.form()
        verify_csrf(request, form.get("csrf_token"))
        raw_user_id = str(form.get("user_id") or "").strip()
        try:
            user_id = int(raw_user_id)
        except ValueError:
            flash(request, "error", "用户 / 频道 ID 必须是整数（频道 ID 通常以 -100 开头）。")
            return RedirectResponse("/whitelist", status_code=303)
        if user_id == 0:
            flash(request, "error", "用户 / 频道 ID 不能为 0。")
            return RedirectResponse("/whitelist", status_code=303)
        raw_chat = str(form.get("chat_id") or "").strip()
        chat_id: int | None = None
        if raw_chat:
            try:
                chat_id = int(raw_chat)
            except ValueError:
                chat_id = None
                flash(request, "error", "无效的群组范围，请重新选择。")
                return RedirectResponse("/whitelist", status_code=303)
            known_chats = {int(group["chat_id"]) for group in repo.list_groups()}
            if chat_id not in known_chats:
                flash(request, "error", "所选群组不存在，请先在群内启用 bot 后再添加。")
                return RedirectResponse("/whitelist", status_code=303)
        if perm_chats is not None and (chat_id is None or chat_id not in perm_chats):
            flash(request, "error", "只能为自己被授权的群组添加白名单，且不能添加全局白名单。")
            return RedirectResponse("/whitelist", status_code=303)
        try:
            days = int(str(form.get("days") or "0").strip())
        except ValueError:
            days = -1
        if days < 0 or days > 3650:
            flash(request, "error", "有效天数需为 0–3650 的整数（0 表示永久）。")
            return RedirectResponse("/whitelist", status_code=303)
        reason = str(form.get("reason") or "").strip()[:300] or "WebUI 手动加白"
        record = repo.get_pool_record(user_id)
        username = record.get("username") if record else None
        expires_at = utcnow() + timedelta(days=days) if days > 0 else None
        whitelist_id = repo.add_whitelist(
            chat_id=chat_id,
            user_id=user_id,
            username=username,
            reason=reason,
            added_by=actor_name(request),
            expires_at=expires_at,
        )
        scope = "全局" if chat_id is None else f"群 {chat_id}"
        validity = "永久" if expires_at is None else f"{days} 天"
        flash(request, "success", f"已添加 / 更新白名单 #{whitelist_id}（{scope}，{validity}）。白名单仅豁免后续消息，不会解除已有处罚。")
        return RedirectResponse("/whitelist", status_code=303)


    @app.post("/whitelist/{whitelist_id}/delete")
    async def whitelist_delete(request: Request, whitelist_id: int):
        perm_chats = require_permission(request, "whitelist")
        form = await request.form()
        verify_csrf(request, form.get("csrf_token"))
        next_path = _safe_next(form.get("next"), "/whitelist")
        record = repo.get_whitelist(whitelist_id)
        if record is None:
            flash(request, "error", "白名单记录不存在，可能已被其他管理员移除。")
            return RedirectResponse(next_path, status_code=303)
        if perm_chats is not None and (record.get("chat_id") is None or int(record["chat_id"]) not in perm_chats):
            raise HTTPException(status_code=403, detail="无权删除该白名单记录")
        if repo.remove_whitelist(whitelist_id, actor=actor_name(request)):
            flash(request, "success", f"已移除白名单 #{whitelist_id}。此操作不会撤销已有处罚。")
        else:
            flash(request, "error", "白名单记录不存在，可能已被其他管理员移除。")
        return RedirectResponse(next_path, status_code=303)
