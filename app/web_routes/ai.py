"""AI 供应商与路由。"""
from __future__ import annotations

import logging

from ..crypto import encrypt_secret
from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

logger = logging.getLogger("app.webui")


def register_ai_routes(app, deps):
    actor_name = deps.actor_name
    base_ctx = deps.base_ctx
    env = deps.env
    flash = deps.flash
    form_checked = deps.form_checked
    render = deps.render
    repo = deps.repo
    require_super = deps.require_super
    verify_csrf = deps.verify_csrf

    @app.get("/ai", response_class=HTMLResponse)
    async def ai_page(request: Request):
        require_super(request)
        providers = repo.list_ai_providers()
        routes = repo.list_ai_routes()
        safe_providers = [{k: v for k, v in item.items() if k not in {"api_key_enc"}} for item in providers]
        safe_routes = [{k: v for k, v in item.items() if k not in {"api_key_enc"}} for item in routes]
        settings = repo.get_settings()
        return render(
            request,
            "ai.html",
            **base_ctx(
                request,
                providers=safe_providers,
                routes=safe_routes,
                text_route_id=settings.get("text_route_id"),
                vision_route_id=settings.get("vision_route_id"),
            ),
        )


    @app.post("/ai/providers")
    async def ai_provider_add(request: Request):
        require_super(request)
        form = await request.form()
        verify_csrf(request, form.get("csrf_token"))
        name = str(form.get("name") or "").strip()[:120]
        base_url = str(form.get("base_url") or "").strip().rstrip("/")
        api_key = str(form.get("api_key") or "").strip()
        note = str(form.get("note") or "").strip()[:500]
        try:
            timeout_seconds = float(str(form.get("timeout_seconds") or "30").strip())
        except ValueError:
            timeout_seconds = 30.0
        timeout_seconds = min(max(timeout_seconds, 5.0), 120.0)
        if not name or not base_url.startswith(("http://", "https://")) or not api_key or any(ch.isspace() for ch in base_url):
            flash(request, "error", "请填写名称、http(s) Base URL 和 API Key。")
            return RedirectResponse("/ai", status_code=303)
        try:
            encrypted = encrypt_secret(api_key, env.webui_secret_key)
            repo.add_ai_provider(
                name=name, base_url=base_url, api_key_enc=encrypted,
                key_hint="…" + api_key[-4:] if len(api_key) >= 4 else "已配置",
                timeout_seconds=timeout_seconds, note=note, created_by=actor_name(request),
            )
        except Exception:
            logger.exception("failed to store AI provider")
            flash(request, "error", "供应商未保存：加密配置无效或数据库写入失败，请检查 WEBUI_SECRET_KEY 与服务日志。")
            return RedirectResponse("/ai", status_code=303)
        flash(request, "success", f"AI 供应商「{name}」已添加。请继续添加文本或视觉路由。")
        return RedirectResponse("/ai", status_code=303)


    @app.post("/ai/providers/{provider_id}/toggle")
    async def ai_provider_toggle(request: Request, provider_id: int):
        require_super(request)
        form = await request.form()
        verify_csrf(request, form.get("csrf_token"))
        provider = repo.get_ai_provider(provider_id)
        if provider is None:
            raise HTTPException(status_code=404, detail="AI 供应商不存在")
        repo.update_ai_provider(provider_id, actor=actor_name(request), enabled=not bool(provider["enabled"]))
        flash(request, "success", "AI 供应商状态已切换。")
        return RedirectResponse("/ai", status_code=303)


    @app.post("/ai/providers/{provider_id}/delete")
    async def ai_provider_delete(request: Request, provider_id: int):
        require_super(request)
        form = await request.form()
        verify_csrf(request, form.get("csrf_token"))
        if repo.delete_ai_provider(provider_id, actor_name(request)):
            flash(request, "success", "AI 供应商及其路由已删除。")
        else:
            flash(request, "error", "AI 供应商不存在。")
        return RedirectResponse("/ai", status_code=303)


    @app.post("/ai/routes")
    async def ai_route_add(request: Request):
        require_super(request)
        form = await request.form()
        verify_csrf(request, form.get("csrf_token"))
        try:
            provider_id = int(str(form.get("provider_id") or "").strip())
        except ValueError:
            flash(request, "error", "请选择 AI 供应商。")
            return RedirectResponse("/ai", status_code=303)
        kind = str(form.get("kind") or "text").strip()
        model = str(form.get("model") or "").strip()[:200]
        label = str(form.get("label") or "").strip()[:120]
        try:
            priority = int(str(form.get("priority") or "100").strip())
        except ValueError:
            priority = 100
        priority = min(max(priority, 0), 10000)
        enabled = form_checked(form, "enabled", strict_explicit=True, default=True)
        if repo.get_ai_provider(provider_id) is None:
            flash(request, "error", "所选 AI 供应商不存在。")
            return RedirectResponse("/ai", status_code=303)
        try:
            repo.add_ai_route(
                provider_id=provider_id,
                kind=kind,
                model=model,
                label=label,
                priority=priority,
                enabled=enabled,
                actor=actor_name(request),
            )
        except ValueError as exc:
            flash(request, "error", f"路由未添加：{exc}")
        else:
            flash(request, "success", "AI 路由已添加（数字越小越优先）。")
        return RedirectResponse("/ai", status_code=303)


    @app.post("/ai/routes/{route_id}/toggle")
    async def ai_route_toggle(request: Request, route_id: int):
        require_super(request)
        form = await request.form()
        verify_csrf(request, form.get("csrf_token"))
        route = repo.get_ai_route(route_id)
        if route is None:
            raise HTTPException(status_code=404, detail="AI 路由不存在")
        repo.update_ai_route(route_id, actor=actor_name(request), enabled=not bool(route["enabled"]))
        flash(request, "success", "AI 路由状态已切换。")
        return RedirectResponse("/ai", status_code=303)


    @app.post("/ai/routes/{route_id}/delete")
    async def ai_route_delete(request: Request, route_id: int):
        require_super(request)
        form = await request.form()
        verify_csrf(request, form.get("csrf_token"))
        if repo.delete_ai_route(route_id, actor=actor_name(request)):
            flash(request, "success", "AI 路由已删除。")
        else:
            flash(request, "error", "AI 路由不存在。")
        return RedirectResponse("/ai", status_code=303)
