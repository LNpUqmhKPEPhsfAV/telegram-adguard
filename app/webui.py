from __future__ import annotations

import builtins
import hmac
import logging
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from .admin_actions import AdminActionError, release_account, restore_log_entry
from .ai import AIError, AIJudge, CATEGORY_LABELS, TICKET_QUALITY_LABELS
from .config import EnvConfig, validate_ai_api_key, validate_bot_token
from .crypto import encrypt_secret, secret_hint
from .normalize import normalize_text
from .prefilter import evaluate_prefilter
from .repository import Database
from .runtime import ServiceStatus
from .service_config import connection_state, load_effective_env
from .settings_schema import SETTING_SPECS, settings_groups
from .tickets import (
    DELEGATE_PERMISSIONS,
    PERMISSION_LABELS,
    TICKET_CATEGORIES,
    TICKET_CATEGORY_LABELS,
    TICKET_PRIORITIES,
    TICKET_PRIORITY_LABELS,
    TICKET_STATUSES,
    TICKET_STATUS_LABELS,
    assess_ticket_with_ai,
    parse_permissions,
)
from .ticket_alerts import alert_ticket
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
ROLE_LABELS = {"super_admin": "超级管理员", "group_admin": "群管理员", "user": "普通用户"}
RESTORED_OPTIONS = [("", "全部状态"), ("no", "未恢复"), ("yes", "已恢复")]
QUALITY_OPTIONS = [("", "全部初筛"), ("unreviewed", "未研判")] + [
    (key, label) for key, label in TICKET_QUALITY_LABELS.items()
]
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


def create_app(env: EnvConfig | None = None, *, repo: Database | None = None) -> FastAPI:
    base_env = env or EnvConfig.from_env()
    base_env.validate_for_web()

    repo = repo or Database(base_env.database_path, defaults=base_env.defaults)
    env = load_effective_env(base_env, repo)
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
            "ticket_status_label": lambda value: TICKET_STATUS_LABELS.get(str(value or ""), str(value or "—")),
            "ticket_category_label": lambda value: TICKET_CATEGORY_LABELS.get(str(value or ""), str(value or "—")),
            "ticket_priority_label": lambda value: TICKET_PRIORITY_LABELS.get(str(value or ""), str(value or "—")),
            "ticket_quality_label": lambda value: TICKET_QUALITY_LABELS.get(str(value or ""), "未研判") if value else "未研判",
            "permission_label": lambda value: PERMISSION_LABELS.get(str(value or ""), str(value or "—")),
        }
    )

    app = FastAPI(title="AdGuard WebUI", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.base_env = base_env
    app.state.env = env
    app.state.repo = repo
    app.state.service_status = ServiceStatus()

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

    def session_role(request: Request) -> str:
        role = str(request.session.get("role") or "super_admin")
        return role if role in ROLE_LABELS else "super_admin"

    def session_user_id(request: Request) -> int | None:
        raw = request.session.get("user_id")
        if raw is None:
            return None
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None

    def is_super(request: Request) -> bool:
        return session_role(request) == "super_admin"

    def active_grants(request: Request) -> list[dict[str, Any]]:
        if is_super(request):
            return []
        user_id = session_user_id(request)
        if user_id is None:
            return []
        return repo.get_delegated_admin_for_user(user_id)

    def permissions_for(request: Request) -> set[str]:
        if is_super(request):
            return set(DELEGATE_PERMISSIONS)
        permissions: set[str] = set()
        for grant in active_grants(request):
            permissions.update(parse_permissions(grant.get("permissions")))
        return permissions

    def allowed_chats(request: Request, permission: str | None = None) -> list[int] | None:
        """None means unrestricted super admin; [] means no grant for this permission."""
        if is_super(request):
            return None
        chats: set[int] = set()
        for grant in active_grants(request):
            if permission is not None and permission not in parse_permissions(grant.get("permissions")):
                continue
            chats.add(int(grant["chat_id"]))
        return sorted(chats)

    def require_super(request: Request) -> None:
        if not is_super(request):
            raise HTTPException(status_code=403, detail="仅超级管理员可以访问该页面")

    def require_permission(request: Request, permission: str) -> list[int] | None:
        chats = allowed_chats(request, permission)
        if chats is not None and not chats:
            raise HTTPException(status_code=403, detail="当前账号没有此操作权限")
        return chats

    def chat_groups(request: Request, chats: list[int] | None) -> list[dict[str, Any]]:
        return repo.list_groups(chat_ids=chats) if chats is not None else repo.list_groups()

    def base_ctx(request: Request, **extra: Any) -> dict[str, Any]:
        role = session_role(request)
        username = request.session.get("user", "")
        ctx: dict[str, Any] = {
            "csrf_token": get_csrf(request),
            "username": username,
            "display_name": request.session.get("display_name") or username,
            "flash": request.session.pop("flash", None),
            "role": role,
            "role_label": ROLE_LABELS.get(role, role),
            "is_super": role == "super_admin",
            "session_user_id": session_user_id(request),
            "permissions": sorted(permissions_for(request)),
        }
        ctx.update(extra)
        return ctx

    def actor_name(request: Request) -> str:
        return f"web:{request.session.get('user', 'admin')}"

    def current_path(request: Request) -> str:
        query = request.url.query
        return request.url.path + (f"?{query}" if query else "")

    def last_form_value(form: Any, key: str) -> str:
        # Browsers send hidden defaults first, then an enabled checkbox with
        # the same name. Only the final value reflects the actual control.
        values = form.multi_items()
        for name, value in reversed(values):
            if name == key:
                return str(value)
        return ""

    def form_checked(form: Any, key: str, *, strict_explicit: bool = False, default: bool = False) -> bool:
        # A hidden marker must never masquerade as a submitted checkbox. A
        # legacy submit that never emits a control marker retains its default.
        if not last_form_value(form, key):
            return default if not strict_explicit or f"explicit__{key}" not in form else False
        return last_form_value(form, key).strip().lower() in {"1", "on", "true", "yes"}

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
        if path in {"/login", "/login/code", "/health"} or path.startswith("/static/"):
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
        if getattr(app.state, "managed_bot", False):
            current = app.state.service_status
            if current.stopped:
                return JSONResponse({"status": "stopped"}, status_code=503)
            # WebUI is alive even when the Bot is unconfigured, retrying or down.
            return JSONResponse(
                {"status": "ok", "service": "adguard", "bot": current.bot_state or "starting"}
            )
        if env.bot_token and (app.state.service_status.stopped or not app.state.service_status.ready):
            status = "stopped" if app.state.service_status.stopped else "starting"
            return JSONResponse({"status": status}, status_code=503)
        return JSONResponse({"status": "ok", "service": "adguard"})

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
        record = repo.consume_login_code(code)
        if record is None:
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

    # ----------------------------------------------------------------- overview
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

    # --------------------------------------------------------------------- logs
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

    # --------------------------------------------------------------------- pool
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

    # ----------------------------------------------------------------- whitelist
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

    # ------------------------------------------------------------------ settings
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

    # ---------------------------------------------------------------- connections
    bot_state_labels = {
        "running": "运行中", "starting": "正在启动", "unconfigured": "等待 BOT_TOKEN",
        "error": "启动失败，自动重试中", "stopped": "已停止", "idle": "WebUI 独立模式",
    }
    bot_state_tones = {
        "running": "success", "starting": "info", "unconfigured": "warn",
        "error": "danger", "stopped": "neutral", "idle": "neutral",
    }

    def connection_context(request: Request) -> dict[str, Any]:
        saved = repo.get_service_config()
        current = app.state.env
        state = connection_state(current, saved)
        status = app.state.service_status
        bot_state = status.bot_state or ("running" if status.ready else "idle")
        bot_error = status.bot_error.replace(current.bot_token, state["bot_hint"] or "••••") if status.bot_error else ""
        return base_ctx(
            request,
            saved=saved,
            bot_source=state["bot_source"],
            bot_hint=state["bot_hint"],
            ai_source=state["ai_source"],
            ai_hint=state["ai_hint"],
            bot_state=bot_state,
            bot_state_label=bot_state_labels.get(bot_state, bot_state),
            bot_state_tone=bot_state_tones.get(bot_state, "neutral"),
            bot_error=bot_error,
            env_bot_hint=secret_hint(base_env.bot_token) if base_env.bot_configured else "",
            env_ai_hint=secret_hint(base_env.ai_api_key) if base_env.ai_configured else "",
            effective_ai_base_url=current.ai_base_url,
            effective_ai_model=current.ai_model,
            effective_vision_model=current.vision_model,
            text_ai_ready=bool(current.ai_configured and current.ai_base_url and current.ai_model),
            vision_ready=current.vision_configured,
            bot_configured=current.bot_configured,
        )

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

    # ------------------------------------------------------------------ tickets
    def ticket_staff_mode(request: Request) -> bool:
        return is_super(request) or bool(allowed_chats(request, "tickets"))

    def can_view_ticket(request: Request, ticket: dict[str, Any]) -> bool:
        if is_super(request):
            return True
        ticket_chats = allowed_chats(request, "tickets")
        if ticket_chats and ticket.get("chat_id") is not None and int(ticket["chat_id"]) in ticket_chats:
            return True
        uid = session_user_id(request)
        return uid is not None and int(ticket.get("user_id") or 0) == uid

    def staff_for_ticket_chat(request: Request, chat_id: int | None) -> bool:
        if is_super(request):
            return True
        if chat_id is None:
            return False
        ticket_chats = allowed_chats(request, "tickets") or []
        return int(chat_id) in ticket_chats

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

    # ------------------------------------------------------------- custom rules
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

    def _rule_for_action(request: Request, rule_id: int) -> tuple[dict[str, Any] | None, list[int] | None]:
        perm_chats = require_permission(request, "rules")
        rule = repo.get_custom_rule(rule_id)
        if rule is None:
            raise HTTPException(status_code=404, detail="规则不存在")
        if perm_chats is not None and (
            rule.get("chat_id") is None or int(rule["chat_id"]) not in perm_chats
        ):
            raise HTTPException(status_code=403, detail="无权操作该规则")
        return rule, perm_chats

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

    # ------------------------------------------------------------ AI providers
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

    # ------------------------------------------------------------ group grants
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

    # ------------------------------------------------------------ audit / backup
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

    return app


def _standalone_app(env: EnvConfig) -> FastAPI:
    """Build the WebUI-only app; run_services is not managing readiness here."""
    web_app = create_app(env)
    web_app.state.service_status.ready = True
    return web_app


if __name__ == "__main__":
    import uvicorn

    config = EnvConfig.from_env()
    uvicorn.run(
        _standalone_app(config),
        host=config.webui_host,
        port=config.webui_port,
        log_level=config.log_level.lower(),
    )
