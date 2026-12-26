from __future__ import annotations

import hmac
import logging
import secrets
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlencode

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from .ai import CATEGORY_LABELS, TICKET_QUALITY_LABELS
from .config import EnvConfig
from .crypto import secret_hint
from .runtime import ServiceStatus
from .service_config import connection_state, load_effective_env
from .storage import Database
from .tickets import (
    DELEGATE_PERMISSIONS,
    PERMISSION_LABELS,
    TICKET_CATEGORY_LABELS,
    TICKET_PRIORITY_LABELS,
    TICKET_STATUS_LABELS,
    assess_ticket_with_ai,
    parse_permissions,
)
from .utils import load_tz
from .web_support import (
    PUNISHMENT_LABELS,
    PUNISHMENT_TONES,
    ROLE_LABELS,
    SOURCE_LABELS,
    SOURCE_TONES,
    _format_dt,
)
from .web_routes.ai import register_ai_routes
from .web_routes.audit import register_audit_routes
from .web_routes.auth import register_auth_routes
from .web_routes.dashboard import register_dashboard_routes
from .web_routes.grants import register_grants_routes
from .web_routes.health import register_health_routes
from .web_routes.members import register_members_routes
from .web_routes.rules import register_rules_routes
from .web_routes.settings import register_settings_routes
from .web_routes.tickets import register_tickets_routes

logger = logging.getLogger(__name__)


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


    # ----------------------------------------------------------------- overview

    # --------------------------------------------------------------------- logs


    # --------------------------------------------------------------------- pool


    # ----------------------------------------------------------------- whitelist


    # ------------------------------------------------------------------ settings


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


    # ------------------------------------------------------------- custom rules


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


    # ------------------------------------------------------------ AI providers


    # ------------------------------------------------------------ group grants


    # ------------------------------------------------------------ audit / backup


    deps = SimpleNamespace(
        _rule_for_action=_rule_for_action,
        actor_name=actor_name,
        allowed_chats=allowed_chats,
        base_ctx=base_ctx,
        base_env=base_env,
        can_view_ticket=can_view_ticket,
        chat_groups=chat_groups,
        connection_context=connection_context,
        current_path=current_path,
        env=env,
        flash=flash,
        form_checked=form_checked,
        get_csrf=get_csrf,
        is_super=is_super,
        last_form_value=last_form_value,
        login_failures=login_failures,
        page_of=page_of,
        render=render,
        repo=repo,
        require_permission=require_permission,
        require_super=require_super,
        session_role=session_role,
        session_user_id=session_user_id,
        staff_for_ticket_chat=staff_for_ticket_chat,
        ticket_staff_mode=ticket_staff_mode,
        tz=tz,
        verify_csrf=verify_csrf,
    )
    # Keep tests (and operators) able to patch app.webui.assess_ticket_with_ai.
    deps.assess_ticket_with_ai = lambda *args, **kwargs: assess_ticket_with_ai(*args, **kwargs)
    register_health_routes(app, deps)
    register_auth_routes(app, deps)
    register_dashboard_routes(app, deps)
    register_members_routes(app, deps)
    register_settings_routes(app, deps)
    register_tickets_routes(app, deps)
    register_rules_routes(app, deps)
    register_ai_routes(app, deps)
    register_grants_routes(app, deps)
    register_audit_routes(app, deps)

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
