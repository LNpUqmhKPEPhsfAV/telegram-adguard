from __future__ import annotations

import hmac
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from .admin_actions import AdminActionError, release_account, restore_log_entry
from .ai import CATEGORY_LABELS
from .config import EnvConfig
from .repository import Database
from .settings_schema import SETTING_SPECS, settings_groups
from .utils import day_key, load_tz, to_iso, utcnow

logger = logging.getLogger(__name__)

PUNISHMENT_LABELS = {
    "delete_only": "仅删除",
    "mute": "禁言",
    "ban": "封禁",
    "ban_channel": "封禁频道",
    "decline_join": "拒绝入群",
}
PUNISHMENT_TONES = {
    "delete_only": "neutral",
    "mute": "warn",
    "ban": "danger",
    "ban_channel": "danger",
    "decline_join": "warn",
}
SOURCE_LABELS = {
    "text": "文本",
    "image": "图片",
    "text+image": "文本+图片",
    "profile_bio": "入群简介",
    "profile_avatar": "入群头像",
    "account_pool": "账号池",
    "account_pool_join": "账号池·入群",
    "account_pool_join_request": "账号池·入群申请",
}
SOURCE_TONES = {
    "text": "neutral",
    "image": "neutral",
    "text+image": "neutral",
    "profile_bio": "info",
    "profile_avatar": "info",
    "account_pool": "warn",
    "account_pool_join": "warn",
    "account_pool_join_request": "warn",
}
IMAGE_MODE_LABELS = {"off": "关闭", "suspicious": "仅可疑图片", "all": "所有图片"}
RESTORED_OPTIONS = [("", "全部状态"), ("no", "未恢复"), ("yes", "已恢复")]
LOGIN_MAX_FAILURES = 8
LOGIN_WINDOW_SECONDS = 300
LOG_PAGE_SIZE = 20


def _parse_iso(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _format_dt(value: Any, tz: Any, fmt: str) -> str:
    parsed = _parse_iso(value)
    if parsed is None:
        return "—"
    return parsed.astimezone(tz).strftime(fmt)


def _safe_next(value: Any, default: str = "/") -> str:
    """Only allow same-site absolute paths, never protocol-relative or external URLs."""
    if not isinstance(value, str) or not value.startswith("/") or value.startswith("//"):
        return default
    if "\\" in value or any(ord(ch) < 32 for ch in value):
        return default
    try:
        parsed = urlsplit(value)
    except ValueError:
        return default
    if parsed.scheme or parsed.netloc:
        return default
    return value


def _clamp_page(raw: Any) -> int:
    try:
        page = int(str(raw))
    except (TypeError, ValueError):
        return 1
    return min(max(page, 1), 1_000_000)


def _clean_date(raw: Any) -> str:
    value = str(raw or "").strip()
    if not value:
        return ""
    try:
        return datetime.strptime(value, "%Y-%m-%d").date().isoformat()
    except ValueError:
        return ""


def _page_url(path: str, page: int, base_qs: str) -> str:
    query = f"page={page}" + (f"&{base_qs}" if base_qs else "")
    return f"{path}?{query}"


def create_app(env: EnvConfig | None = None) -> FastAPI:
    env = env or EnvConfig.from_env()
    env.validate_for_web()

    repo = Database(env.database_path, defaults=env.defaults)
    tz = load_tz(env.timezone)
    app_dir = Path(__file__).resolve().parent
    templates = Jinja2Templates(directory=str(app_dir / "templates"))
    login_failures: dict[str, list[float]] = {}

    templates.env.globals.update(tz_name=env.timezone)
    templates.env.filters.update(
        {
            "dt_short": lambda value: _format_dt(value, tz, "%m-%d %H:%M"),
            "dt_seconds": lambda value: _format_dt(value, tz, "%m-%d %H:%M:%S"),
            "dt_full": lambda value: _format_dt(value, tz, "%Y-%m-%d %H:%M:%S"),
            "category_label": lambda value: CATEGORY_LABELS.get(str(value or ""), str(value or "—")),
            "punishment_label": lambda value: PUNISHMENT_LABELS.get(str(value or ""), str(value or "—")),
            "punishment_tone": lambda value: PUNISHMENT_TONES.get(str(value or ""), "neutral"),
            "source_label": lambda value: SOURCE_LABELS.get(str(value or ""), str(value or "—")),
            "source_tone": lambda value: SOURCE_TONES.get(str(value or ""), "neutral"),
        }
    )

    app = FastAPI(title="AdGuard WebUI", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.env = env
    app.state.repo = repo

    # ------------------------------------------------------------------ helpers
    def render(request: Request, name: str, *, status_code: int = 200, **context: Any):
        context.setdefault("request", request)
        return templates.TemplateResponse(
            request=request, name=name, context=context, status_code=status_code
        )

    def flash(request: Request, level: str, text: str) -> None:
        request.session["flash"] = {"level": level, "text": text[:600]}

    def get_csrf(request: Request) -> str:
        token = request.session.get("_csrf")
        if not isinstance(token, str) or len(token) < 20:
            token = secrets.token_urlsafe(32)
            request.session["_csrf"] = token
        return token

    def verify_csrf(request: Request, submitted: Any) -> None:
        expected = request.session.get("_csrf")
        if (
            not isinstance(expected, str)
            or not isinstance(submitted, str)
            or not hmac.compare_digest(expected, submitted)
        ):
            raise HTTPException(status_code=403, detail="CSRF 校验失败，请刷新页面后重试")

    def base_ctx(request: Request, **extra: Any) -> dict[str, Any]:
        ctx: dict[str, Any] = {
            "csrf_token": get_csrf(request),
            "username": request.session.get("user", ""),
            "flash": request.session.pop("flash", None),
        }
        ctx.update(extra)
        return ctx

    def actor_name(request: Request) -> str:
        return f"web:{request.session.get('user', 'admin')}"

    def current_path(request: Request) -> str:
        query = request.url.query
        return request.url.path + (f"?{query}" if query else "")

    def page_of(fetcher, page: int) -> dict[str, Any]:
        data = fetcher(page=page)
        if data["page"] != page:
            data = fetcher(page=data["page"])
        return data

    # ---------------------------------------------------------------- middleware
    # SessionMiddleware is added last, so it wraps this guard and the security headers.
    @app.middleware("http")
    async def auth_guard(request: Request, call_next):
        path = request.url.path
        if path in {"/login", "/health"} or path.startswith("/static/"):
            return await call_next(request)
        if not request.session.get("authenticated"):
            if request.method in {"GET", "HEAD"}:
                query = request.url.query
                target = path + (f"?{query}" if query else "")
                return RedirectResponse(
                    "/login?" + urlencode({"next": target}), status_code=303
                )
            return RedirectResponse("/login", status_code=303)
        return await call_next(request)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        headers = response.headers
        if "x-content-type-options" not in headers:
            headers["X-Content-Type-Options"] = "nosniff"
        if "x-frame-options" not in headers:
            headers["X-Frame-Options"] = "DENY"
        if "referrer-policy" not in headers:
            headers["Referrer-Policy"] = "no-referrer"
        if "permissions-policy" not in headers:
            headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        if "content-security-policy" not in headers:
            headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; font-src 'self'; connect-src 'self'; "
                "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
            )
        if not request.url.path.startswith("/static/") and "cache-control" not in headers:
            headers["Cache-Control"] = "no-store"
        if env.webui_cookie_secure and "strict-transport-security" not in headers:
            headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return response

    app.add_middleware(
        SessionMiddleware,
        secret_key=env.webui_secret_key,
        session_cookie="adguard_session",
        max_age=env.webui_session_hours * 3600,
        same_site="lax",
        https_only=env.webui_cookie_secure,
    )

    app.mount("/static", StaticFiles(directory=str(app_dir / "static")), name="static")

    # --------------------------------------------------------------------- auth
    @app.get("/health")
    async def health():
        return JSONResponse({"status": "ok", "service": "adguard-webui"})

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
        ip = request.client.host if request.client else "unknown"
        key = f"{ip}|{username.casefold()}"
        now_mono = time.monotonic()
        attempts = [stamp for stamp in login_failures.get(key, []) if now_mono - stamp < LOGIN_WINDOW_SECONDS]
        if attempts:
            login_failures[key] = attempts
        else:
            login_failures.pop(key, None)
        if len(attempts) >= LOGIN_MAX_FAILURES:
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
            login_failures.setdefault(key, []).append(now_mono)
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
        request.session.clear()
        request.session["authenticated"] = True
        request.session["user"] = username
        flash(request, "success", "登录成功，欢迎回来。")
        return RedirectResponse(next_url, status_code=303)

    @app.post("/logout")
    async def logout(request: Request):
        form = await request.form()
        verify_csrf(request, form.get("csrf_token"))
        request.session.clear()
        flash(request, "success", "已安全退出。")
        return RedirectResponse("/login", status_code=303)

    # ----------------------------------------------------------------- overview
    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request):
        settings = repo.get_settings()
        now = utcnow()
        today = day_key(now, tz)
        today_local = now.astimezone(tz)
        days = [
            (today_local.date() - timedelta(days=offset)).isoformat()
            for offset in range(6, -1, -1)
        ]
        overview = repo.stats_overview(days, today, tz=tz)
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
        latest = repo.list_logs(page=1, page_size=6)["items"]
        pool_total = repo.list_pool(page=1, page_size=1)["total"]
        whitelist_total = repo.list_whitelist(page=1, page_size=1)["total"]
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
                today_label=today_local.strftime("%Y-%m-%d"),
                image_mode_label=IMAGE_MODE_LABELS.get(settings["image_scan_mode"], settings["image_scan_mode"]),
            ),
        )

    # --------------------------------------------------------------------- logs
    @app.get("/logs", response_class=HTMLResponse)
    async def logs_page(request: Request):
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
                restored=restored,
                date=date,
            ),
            page,
        )
        groups = repo.list_groups()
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
        form = await request.form()
        verify_csrf(request, form.get("csrf_token"))
        next_path = _safe_next(form.get("next"), "/logs")
        try:
            outcome = await restore_log_entry(
                repo,
                env,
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

    # --------------------------------------------------------------------- pool
    @app.get("/pool", response_class=HTMLResponse)
    async def pool_page(request: Request):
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
                env,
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

    # ----------------------------------------------------------------- whitelist
    @app.get("/whitelist", response_class=HTMLResponse)
    async def whitelist_page(request: Request):
        params = request.query_params
        q = params.get("q", "").strip()[:120]
        page = _clamp_page(params.get("page"))
        data = page_of(lambda page: repo.list_whitelist(page=page, page_size=20, search=q), page)
        groups = repo.list_groups()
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
        form = await request.form()
        verify_csrf(request, form.get("csrf_token"))
        next_path = _safe_next(form.get("next"), "/whitelist")
        if repo.remove_whitelist(whitelist_id, actor=actor_name(request)):
            flash(request, "success", f"已移除白名单 #{whitelist_id}。此操作不会撤销已有处罚。")
        else:
            flash(request, "error", "白名单记录不存在，可能已被其他管理员移除。")
        return RedirectResponse(next_path, status_code=303)

    # ------------------------------------------------------------------ settings
    @app.get("/settings", response_class=HTMLResponse)
    async def settings_page(request: Request):
        settings = repo.get_settings()
        return render(
            request,
            "settings.html",
            **base_ctx(request, setting_groups=settings_groups(settings)),
        )

    @app.post("/settings")
    async def settings_save(request: Request):
        form = await request.form()
        verify_csrf(request, form.get("csrf_token"))
        patch: dict[str, Any] = {}
        for spec in SETTING_SPECS:
            if spec.kind == "bool":
                patch[spec.key] = spec.key in form
            else:
                raw = form.get(spec.key)
                patch[spec.key] = "" if raw is None else str(raw).strip()
        try:
            repo.update_settings(patch, actor_name(request))
        except ValueError as exc:
            flash(request, "error", f"设置未保存：{exc}")
        else:
            flash(request, "success", "设置已保存。机器人从下一条消息起按新配置执行。")
        return RedirectResponse("/settings", status_code=303)

    return app


if __name__ == "__main__":
    import uvicorn

    config = EnvConfig.from_env()
    uvicorn.run(
        create_app(config),
        host=config.webui_host,
        port=config.webui_port,
        log_level=config.log_level.lower(),
    )
