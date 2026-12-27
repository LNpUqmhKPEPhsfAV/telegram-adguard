"""登录与会话。"""
from __future__ import annotations

import hmac
import time

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..web_support import (
    LOGIN_MAX_FAILURES,
    LOGIN_WINDOW_SECONDS,
    ROLE_LABELS,
    _safe_next,
)


_MAX_FAILURE_KEYS = 2000


def _client_ip(request: Request) -> str:
    host = request.client.host if request.client else "unknown"
    if host in {"127.0.0.1", "::1"}:
        real_ip = request.headers.get("x-real-ip", "").strip()
        if real_ip:
            return real_ip[:64]
    return host


def _is_rate_limited(login_failures: dict[str, list[float]], key: str, now_mono: float) -> bool:
    attempts = [stamp for stamp in login_failures.get(key, []) if now_mono - stamp < LOGIN_WINDOW_SECONDS]
    if attempts:
        login_failures[key] = attempts
    else:
        login_failures.pop(key, None)
    return len(attempts) >= LOGIN_MAX_FAILURES


def _record_failure(login_failures: dict[str, list[float]], key: str, now_mono: float) -> None:
    if key not in login_failures and len(login_failures) >= _MAX_FAILURE_KEYS:
        expired = [
            k for k, stamps in login_failures.items()
            if not any(now_mono - s < LOGIN_WINDOW_SECONDS for s in stamps)
        ]
        for k in expired:
            login_failures.pop(k, None)
        while len(login_failures) >= _MAX_FAILURE_KEYS:
            login_failures.pop(next(iter(login_failures)))
    login_failures.setdefault(key, []).append(now_mono)


def register_auth_routes(app, deps):
    env = deps.env
    flash = deps.flash
    get_csrf = deps.get_csrf
    login_failures = deps.login_failures
    render = deps.render
    repo = deps.repo
    verify_csrf = deps.verify_csrf

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request):
        next_url = _safe_next(request.query_params.get("next"), "/")
        if request.session.get("authenticated"):
            return RedirectResponse(next_url, status_code=303)
        return render(
            request,
            "login.html",
            csrf_token=get_csrf(request),
            next_url=next_url,
            error=None,
            username_value="",
            flash=request.session.pop("flash", None),
        )


    @app.post("/login", response_class=HTMLResponse)
    async def login_submit(request: Request):
        form = await request.form()
        verify_csrf(request, form.get("csrf_token"))
        username = str(form.get("username") or "").strip()[:128]
        password = str(form.get("password") or "")
        next_url = _safe_next(form.get("next"), "/")
        ip = _client_ip(request)
        key = f"{ip}|{username.casefold()}"
        now_mono = time.monotonic()
        if _is_rate_limited(login_failures, key, now_mono):
            return render(
                request,
                "login.html",
                status_code=429,
                csrf_token=get_csrf(request),
                next_url=next_url,
                error="登录尝试过于频繁，请 5 分钟后再试。",
                username_value=username,
                flash=None,
            )
        user_ok = hmac.compare_digest(
            username.encode("utf-8"), env.webui_username.encode("utf-8")
        )
        pass_ok = hmac.compare_digest(
            password.encode("utf-8"), env.webui_password.encode("utf-8")
        )
        if not (user_ok and pass_ok):
            _record_failure(login_failures, key, now_mono)
            return render(
                request,
                "login.html",
                status_code=401,
                csrf_token=get_csrf(request),
                next_url=next_url,
                error="账号或密码不正确。",
                username_value=username,
                flash=None,
            )
        login_failures.pop(key, None)
        csrf = get_csrf(request)
        request.session.update(
            authenticated=True, user=username, role="super_admin",
            display_name=username, user_id=None, _csrf=csrf,
            flash={"level": "success", "text": "登录成功，欢迎回来。"},
        )
        return RedirectResponse(next_url, status_code=303)


    @app.post("/login/code", response_class=HTMLResponse)
    async def login_code_submit(request: Request):
        form = await request.form()
        verify_csrf(request, form.get("csrf_token"))
        code = str(form.get("code") or "").strip()
        next_url = _safe_next(form.get("next"), "/tickets")
        ip = _client_ip(request)
        code_key = f"code|{ip}"
        now_mono = time.monotonic()
        if _is_rate_limited(login_failures, code_key, now_mono):
            return render(
                request,
                "login.html",
                status_code=429,
                csrf_token=get_csrf(request),
                next_url=next_url,
                error="登录码尝试过于频繁，请 5 分钟后再试。",
                username_value="",
                flash=None,
            )
        record = repo.consume_login_code(code)
        if record is None:
            _record_failure(login_failures, code_key, now_mono)
            return render(
                request,
                "login.html",
                status_code=401,
                csrf_token=get_csrf(request),
                next_url=next_url,
                error="登录码无效、已过期或已使用。请在 Telegram 私聊机器人重新 /login。",
                username_value="",
                flash=None,
            )
        login_failures.pop(code_key, None)
        user_id = int(record["user_id"])
        grants = repo.get_delegated_admin_for_user(user_id)
        if env.is_super_admin(user_id):
            role = "super_admin"
        elif grants:
            role = "group_admin"
        else:
            role = "user"
        csrf = get_csrf(request)
        request.session.update(
            authenticated=True,
            user=record.get("username") or f"tg:{user_id}",
            display_name=record.get("display_name") or record.get("username") or f"tg:{user_id}",
            user_id=user_id, role=role, _csrf=csrf,
            flash={"level": "success", "text": f"已通过 Telegram 登录（{ROLE_LABELS[role]}）。"},
        )
        if role == "user":
            next_url = "/tickets" if next_url in {"/", "/logs"} else next_url
        return RedirectResponse(next_url, status_code=303)


    @app.post("/logout")
    async def logout(request: Request):
        form = await request.form()
        verify_csrf(request, form.get("csrf_token"))
        request.session.clear()
        flash(request, "success", "已安全退出。")
        return RedirectResponse("/login", status_code=303)
