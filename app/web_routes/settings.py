"""群设置与模型连接。"""
from __future__ import annotations

from ..config import validate_ai_api_key, validate_bot_token
from ..crypto import encrypt_secret, secret_hint
from ..service_config import load_effective_env
from ..settings_schema import SETTING_SPECS, settings_groups
from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from typing import Any
from urllib.parse import urlsplit


def register_settings_routes(app, deps):
    actor_name = deps.actor_name
    base_ctx = deps.base_ctx
    base_env = deps.base_env
    connection_context = deps.connection_context
    flash = deps.flash
    form_checked = deps.form_checked
    last_form_value = deps.last_form_value
    render = deps.render
    repo = deps.repo
    require_permission = deps.require_permission
    require_super = deps.require_super
    verify_csrf = deps.verify_csrf

    @app.get("/settings", response_class=HTMLResponse)
    async def settings_page(request: Request):
        perm_chats = require_permission(request, "settings")
        raw_chat = request.query_params.get("chat_id", "").strip()
        chat_id: int | None = None
        if perm_chats is not None and not raw_chat:
            groups = repo.list_groups(chat_ids=perm_chats)
            return render(request, "groups.html", **base_ctx(request, groups=groups))
        if raw_chat:
            try:
                chat_id = int(raw_chat)
            except ValueError:
                raise HTTPException(status_code=400, detail="无效的群组 ID")
        if perm_chats is not None:
            if chat_id is None:
                chat_id = perm_chats[0]
            if chat_id not in perm_chats:
                raise HTTPException(status_code=403, detail="无权修改该群组的设置")
        settings = repo.get_settings(chat_id=chat_id)
        overrides = repo.get_group_overrides(chat_id) if chat_id is not None else {}
        groups = repo.list_groups() if perm_chats is None else repo.list_groups(chat_ids=perm_chats)
        global_settings = repo.get_settings() if chat_id is not None else settings
        return render(
            request,
            "settings.html",
            **base_ctx(
                request,
                setting_groups=settings_groups(
                    {spec.key: global_settings[spec.key] if chat_id is not None and spec.kind == "bool" and spec.key not in overrides else settings[spec.key]
                     for spec in SETTING_SPECS}
                ),
                chat_id=chat_id,
                scope_groups=groups,
                has_overrides=bool(overrides),
                page_title_suffix=f" · {next((g.get('title') or str(g['chat_id']) for g in groups if int(g['chat_id']) == chat_id), str(chat_id))}" if chat_id else " · 全局",
            ),
        )


    @app.post("/settings")
    async def settings_save(request: Request):
        perm_chats = require_permission(request, "settings")
        form = await request.form()
        verify_csrf(request, form.get("csrf_token"))
        raw_chat = str(form.get("chat_id") or "").strip()
        chat_id: int | None = None
        if raw_chat:
            try:
                chat_id = int(raw_chat)
            except ValueError:
                raise HTTPException(status_code=400, detail="无效的群组 ID")
        if perm_chats is not None:
            if chat_id is None or chat_id not in perm_chats:
                raise HTTPException(status_code=403, detail="无权修改该群组的设置")
        patch: dict[str, Any] = {}
        current = repo.get_settings(chat_id=chat_id)
        for spec in SETTING_SPECS:
            if spec.kind == "bool":
                marker = "explicit__" + spec.key
                if last_form_value(form, spec.key):
                    patch[spec.key] = form_checked(form, spec.key)
                elif chat_id is None or marker in form:
                    # Global forms always carry every control. For a group a
                    # marker means this specific control (including unchecked) was submitted.
                    patch[spec.key] = False
            else:
                raw = last_form_value(form, spec.key).strip()
                if not raw:
                    if chat_id is not None:
                        continue
                    patch[spec.key] = spec.default
                else:
                    patch[spec.key] = raw
        try:
            repo.update_settings(patch, actor_name(request), chat_id=chat_id)
        except ValueError as exc:
            flash(request, "error", f"设置未保存：{exc}")
        else:
            scope = "全局" if chat_id is None else f"群 {chat_id}"
            flash(request, "success", f"{scope}设置已保存。机器人从下一条消息起按新配置执行。")
        target = f"/settings?chat_id={chat_id}" if chat_id is not None else "/settings"
        return RedirectResponse(target, status_code=303)


    @app.post("/settings/reset")
    async def settings_reset(request: Request):
        perm_chats = require_permission(request, "settings")
        form = await request.form()
        verify_csrf(request, form.get("csrf_token"))
        raw_chat = str(form.get("chat_id") or "").strip()
        try:
            chat_id = int(raw_chat)
        except ValueError:
            flash(request, "error", "缺少群组 ID，无法重置。")
            return RedirectResponse("/settings", status_code=303)
        if perm_chats is not None and chat_id not in perm_chats:
            raise HTTPException(status_code=403, detail="无权修改该群组的设置")
        repo.reset_group_settings(chat_id, actor_name(request))
        flash(request, "success", f"群 {chat_id} 的设置已恢复为全局默认。")
        return RedirectResponse(f"/settings?chat_id={chat_id}", status_code=303)


    @app.get("/connections", response_class=HTMLResponse)
    async def connections_page(request: Request):
        require_super(request)
        return render(request, "connections.html", **connection_context(request))


    @app.post("/connections")
    async def connections_save(request: Request):
        require_super(request)
        form = await request.form()
        verify_csrf(request, form.get("csrf_token"))
        updates: dict[str, str] = {}
        raw_token = str(form.get("bot_token") or "").strip()
        if raw_token:
            try:
                token = validate_bot_token(raw_token)
            except ValueError as exc:
                flash(request, "error", str(exc))
                return RedirectResponse("/connections", status_code=303)
            updates.update(bot_token_enc=encrypt_secret(token, base_env.webui_secret_key),
                           bot_token_hint=secret_hint(token))
        raw_key = str(form.get("ai_api_key") or "").strip()
        if raw_key:
            try:
                key = validate_ai_api_key(raw_key)
            except ValueError as exc:
                flash(request, "error", str(exc))
                return RedirectResponse("/connections", status_code=303)
            updates.update(ai_api_key_enc=encrypt_secret(key, base_env.webui_secret_key),
                           ai_api_key_hint=secret_hint(key))
        if "ai_base_url" in form:
            base_url = str(form.get("ai_base_url") or "").strip().rstrip("/")
            if base_url:
                try:
                    parts = urlsplit(base_url)
                    parts.port  # Also validates the port range.
                except ValueError:
                    parts = None
                if (
                    parts is None
                    or parts.scheme not in {"http", "https"}
                    or not parts.netloc
                    or any(ch.isspace() for ch in base_url)
                ):
                    flash(request, "error", "AI_BASE_URL 必须以 http:// 或 https:// 开头，完整示例：https://api.deepseek.com")
                    return RedirectResponse("/connections", status_code=303)
                if len(base_url) > 500:
                    flash(request, "error", "AI_BASE_URL 过长（最多 500 字符）")
                    return RedirectResponse("/connections", status_code=303)
            updates["ai_base_url"] = base_url
        if "ai_model" in form:
            model = str(form.get("ai_model") or "").strip()
            if len(model) > 200 or any(ch.isspace() for ch in model):
                flash(request, "error", "AI_MODEL 不能包含空白，且最长 200 字符")
                return RedirectResponse("/connections", status_code=303)
            updates["ai_model"] = model
        if not updates:
            flash(request, "info", "没有填写新值，连接配置未改变。")
            return RedirectResponse("/connections", status_code=303)
        old_env = app.state.env
        repo.update_service_config(actor_name(request), **updates)
        new_env = load_effective_env(base_env, repo)
        app.state.env = new_env
        deps.env = new_env
        runtime = getattr(app.state, "runtime", None)
        if runtime is not None:
            runtime.env = new_env
            runtime.ai.env = new_env
        reload_event = getattr(app.state, "bot_reload", None)
        if reload_event is not None and (
            old_env.bot_token != new_env.bot_token
            or app.state.service_status.bot_state in {"error", "unconfigured"}
        ):
            reload_event.set()
        flash(request, "success", "连接配置已保存并生效。机器人 token 变化时会在后台自动重启轮询，无需重启容器。")
        return RedirectResponse("/connections", status_code=303)
