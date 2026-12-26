"""规则与模拟。"""
from __future__ import annotations

from ..normalize import normalize_text
from ..prefilter import evaluate_prefilter
from ..utils import to_iso, utcnow
from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from typing import Any


def register_rules_routes(app, deps):
    _rule_for_action = deps._rule_for_action
    actor_name = deps.actor_name
    base_ctx = deps.base_ctx
    chat_groups = deps.chat_groups
    flash = deps.flash
    form_checked = deps.form_checked
    is_super = deps.is_super
    render = deps.render
    repo = deps.repo
    require_permission = deps.require_permission
    verify_csrf = deps.verify_csrf

    @app.get("/rules", response_class=HTMLResponse)
    async def rules_page(request: Request):
        perm_chats = require_permission(request, "rules")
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
                raise HTTPException(status_code=403, detail="无权管理该群组的规则")
        rules = repo.list_custom_rules(chat_id=chat_id, only_enabled=False)
        groups = chat_groups(request, perm_chats)
        chat_map = {int(g["chat_id"]): g for g in repo.list_groups()}
        now_iso = to_iso(utcnow())
        for rule in rules:
            rule["scope_label"] = (
                "全局（所有群）"
                if rule.get("chat_id") is None
                else (chat_map.get(int(rule["chat_id"]), {}).get("title") or f"群 {rule['chat_id']}")
            )
            rule["expired"] = bool(rule.get("expires_at") and rule["expires_at"] <= now_iso)
        return render(
            request,
            "rules.html",
            **base_ctx(
                request,
                rules=rules,
                chat_id=chat_id,
                scope_groups=groups,
                chat_map=chat_map,
            ),
        )


    @app.post("/rules")
    async def rule_add(request: Request):
        perm_chats = require_permission(request, "rules")
        form = await request.form()
        verify_csrf(request, form.get("csrf_token"))
        raw_chat = str(form.get("chat_id") or "").strip()
        chat_id: int | None = None
        if raw_chat:
            try:
                chat_id = int(raw_chat)
            except ValueError:
                flash(request, "error", "无效的群组 ID。")
                return RedirectResponse("/rules", status_code=303)
        if perm_chats is not None:
            if chat_id is None or chat_id not in perm_chats:
                flash(request, "error", "只能为自己被授权的群组创建规则。")
                return RedirectResponse("/rules", status_code=303)
        name = str(form.get("name") or "").strip()[:100]
        pattern = str(form.get("pattern") or "").strip()[:500]
        match_type = str(form.get("match_type") or "keyword").strip()
        if match_type not in {"keyword", "regex"}:
            match_type = "keyword"
        try:
            risk = int(str(form.get("risk") or "2").strip())
        except ValueError:
            risk = 2
        risk = min(max(risk, 1), 10)
        enabled = form_checked(form, "enabled", strict_explicit=True, default=True)
        target = f"/rules?chat_id={chat_id}" if chat_id is not None else "/rules"
        try:
            repo.add_custom_rule(
                chat_id=chat_id,
                name=name or "未命名规则",
                pattern=pattern,
                match_type=match_type,
                risk=risk,
                enabled=enabled,
                created_by=actor_name(request),
            )
        except ValueError as exc:
            flash(request, "error", f"规则未保存：{exc}")
        else:
            flash(request, "success", "自定义规则已添加。机器人从下一条消息起生效。")
        return RedirectResponse(target, status_code=303)


    @app.post("/rules/{rule_id}/toggle")
    async def rule_toggle(request: Request, rule_id: int):
        rule, _ = _rule_for_action(request, rule_id)
        form = await request.form()
        verify_csrf(request, form.get("csrf_token"))
        try:
            if rule.get("chat_id") is None and not is_super(request):
                raise HTTPException(status_code=403, detail="仅超级管理员可以操作全局规则")
            current = int(rule["enabled"])
            enabled_now = current == 0
            changes: dict[str, Any] = {"enabled": enabled_now}
            requested_match = form.get("match_type")
            if enabled_now:
                if requested_match:
                    changes["match_type"] = requested_match
            repo.update_custom_rule(rule_id, actor=actor_name(request), **changes)
            flash(request, "success", "规则状态已切换。")
        except HTTPException:
            raise
        except ValueError as exc:
            flash(request, "error", f"规则状态未更新：{exc}")
        target = f"/rules?chat_id={rule['chat_id']}" if rule.get("chat_id") is not None else "/rules"
        return RedirectResponse(target, status_code=303)


    @app.post("/rules/{rule_id}/delete")
    async def rule_delete(request: Request, rule_id: int):
        rule, _ = _rule_for_action(request, rule_id)
        form = await request.form()
        verify_csrf(request, form.get("csrf_token"))
        repo.delete_custom_rule(rule_id, actor=actor_name(request))
        flash(request, "success", "规则已删除。")
        target = f"/rules?chat_id={rule['chat_id']}" if rule.get("chat_id") is not None else "/rules"
        return RedirectResponse(target, status_code=303)


    @app.api_route("/simulate", methods=["GET", "POST"], response_class=HTMLResponse)
    async def simulate_page(request: Request):
        perm_chats = require_permission(request, "rules")
        groups = chat_groups(request, perm_chats)
        form = await request.form() if request.method == "POST" else None
        if form is not None:
            verify_csrf(request, form.get("csrf_token"))
        raw_chat = str((form.get("chat_id") if form is not None else request.query_params.get("chat_id")) or "").strip()
        chat_id: int | None = None
        if raw_chat:
            try:
                chat_id = int(raw_chat)
            except ValueError:
                flash(request, "warning", "群组 ID 必须是整数；未执行本地模拟。")
                return RedirectResponse("/rules", status_code=303)
        if perm_chats is not None:
            if chat_id is None:
                chat_id = perm_chats[0]
            if chat_id not in perm_chats:
                raise HTTPException(status_code=403, detail="无权模拟该群组的规则")
        text = str((form.get("text") if form is not None else request.query_params.get("text")) or "")
        strict = form_checked(form, "strict", strict_explicit=True) if form is not None else (
            str(request.query_params.get("strict") or "").strip().lower() in {"1", "on", "true", "yes"}
        )
        result = None
        normalized = ""
        if form is not None:
            if len(text) > 10000:
                text = text[:10000]
            rules = repo.list_custom_rules(chat_id=chat_id, only_enabled=True)
            if chat_id is None:
                # chat_id=None in the repository means "all rules" for management
                # listings; a global simulation must only apply global rules.
                rules = [rule for rule in rules if rule.get("chat_id") is None]
            if text.strip():
                result = evaluate_prefilter(text, strict=strict, custom_rules=rules)
            normalized = normalize_text(text)
        return render(
            request,
            "simulate.html",
            **base_ctx(
                request,
                chat_id=chat_id,
                scope_groups=groups,
                text=text,
                strict=strict,
                result=result,
                normalized=normalized,
                submitted=form is not None,
            ),
        )
