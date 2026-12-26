"""管理授权。"""
from __future__ import annotations

from ..tickets import DELEGATE_PERMISSIONS, PERMISSION_LABELS, parse_permissions
from ..utils import to_iso, utcnow
from datetime import timedelta
from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse


def register_grants_routes(app, deps):
    actor_name = deps.actor_name
    base_ctx = deps.base_ctx
    flash = deps.flash
    render = deps.render
    repo = deps.repo
    require_super = deps.require_super
    verify_csrf = deps.verify_csrf

    @app.get("/grants", response_class=HTMLResponse)
    async def grants_page(request: Request):
        require_super(request)
        grants = repo.list_group_admins(include_inactive=False)
        groups = repo.list_groups()
        group_map = {int(g["chat_id"]): g for g in groups}
        now_iso = to_iso(utcnow())
        for grant in grants:
            grant["permissions_list"] = parse_permissions(grant.get("permissions"))
            grant["expired"] = bool(grant.get("expires_at") and grant["expires_at"] <= now_iso)
            group = group_map.get(int(grant["chat_id"]))
            grant["group_title"] = (group.get("title") or f"群 {grant['chat_id']}") if group else f"群 {grant['chat_id']}"
        return render(
            request,
            "grants.html",
            **base_ctx(
                request,
                grants=grants,
                groups=groups,
                all_permissions=DELEGATE_PERMISSIONS,
                permission_labels=PERMISSION_LABELS,
            ),
        )


    @app.post("/grants/add")
    async def grant_add(request: Request):
        require_super(request)
        form = await request.form()
        verify_csrf(request, form.get("csrf_token"))
        try:
            chat_id = int(str(form.get("chat_id") or "").strip())
            user_id = int(str(form.get("user_id") or "").strip())
        except ValueError:
            flash(request, "error", "群组 ID 和用户 ID 必须是整数。")
            return RedirectResponse("/grants", status_code=303)
        if user_id == 0:
            flash(request, "error", "用户 ID 不能为 0。")
            return RedirectResponse("/grants", status_code=303)
        known_chats = {int(g["chat_id"]) for g in repo.list_groups()}
        if chat_id not in known_chats:
            flash(request, "error", "所选群组不存在，请先让 bot 进入群并收到过消息。")
            return RedirectResponse("/grants", status_code=303)
        permissions = [p for p in form.getlist("permissions") if p in DELEGATE_PERMISSIONS]
        if not permissions:
            flash(request, "error", "至少选择一项授权权限。")
            return RedirectResponse("/grants", status_code=303)
        try:
            days = int(str(form.get("days") or "0").strip())
        except ValueError:
            days = -1
        if days < 0 or days > 3650:
            flash(request, "error", "有效天数需为 0–3650 的整数（0 表示永久）。")
            return RedirectResponse("/grants", status_code=303)
        expires_at = utcnow() + timedelta(days=days) if days > 0 else None
        repo.upsert_group_admin(
            chat_id=chat_id,
            user_id=user_id,
            username=str(form.get("username") or "").strip()[:64] or None,
            display_name=str(form.get("display_name") or "").strip()[:120] or None,
            permissions=permissions,
            created_by=actor_name(request),
            expires_at=expires_at,
        )
        flash(request, "success", f"已为 {user_id} 授权，可让对方在 Telegram 私聊 bot 发送 /login 获取登录码。")
        return RedirectResponse("/grants", status_code=303)


    @app.post("/grants/revoke")
    async def grant_revoke(request: Request):
        require_super(request)
        form = await request.form()
        verify_csrf(request, form.get("csrf_token"))
        try:
            chat_id = int(str(form.get("chat_id") or "").strip())
            user_id = int(str(form.get("user_id") or "").strip())
        except ValueError:
            flash(request, "error", "无效的群组或用户 ID。")
            return RedirectResponse("/grants", status_code=303)
        if repo.delete_group_admin(chat_id, user_id, actor_name(request)):
            flash(request, "success", "已撤销该群组授权。")
        else:
            flash(request, "error", "授权记录不存在。")
        return RedirectResponse("/grants", status_code=303)
