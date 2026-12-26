from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from telegram import (
    Bot,
    BotCommand,
    Chat,
    ChatPermissions,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Update,
    User,
)
from telegram.error import TelegramError
from telegram.request import HTTPXRequest
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    ChatJoinRequestHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from .admin_actions import AdminActionError, release_account, restore_log_entry
from .ai import (
    AIError,
    AIJudge,
    AIResult,
    CATEGORY_LABELS,
    JudgeOutcome,
    TICKET_QUALITY_LABELS,
)
from .config import EnvConfig
from .normalize import normalize_text
from .prefilter import PrefilterResult, evaluate_prefilter
from .storage import Database
from .ticket_alerts import alert_ticket
from .tickets import (
    DELEGATE_PERMISSIONS,
    PERMISSION_LABELS,
    TICKET_CATEGORY_LABELS,
    TICKET_PRIORITY_LABELS,
    TICKET_STATUS_LABELS,
    assess_ticket_with_ai,
    parse_permissions,
)
from .utils import day_key, load_tz, parse_ts, to_iso, truncate, utcnow

logger = logging.getLogger(__name__)

from .bot_runtime import (
    ADMIN_CACHE_TTL,
    ALLOWED_GROUP_TYPES,
    Actor,
    Runtime,
    Target,
    _PUNISHMENT_ALERT_LABELS,
    _actor_from_message,
    _actor_label,
    _admin_status,
    _alert_ai_failure,
    _alert_moderation_result,
    _describe_forward,
    _display_user,
    _error_text,
    _is_new_member,
    _muted_permissions,
    _require_admin,
    _resolve_target,
    _runtime,
    _safe_reply,
    _safe_reply_markup,
    _send_admin_alert,
    _vision_available,
)
from .bot_admin import (
    IMAGE_MODE_LABELS,
    PANEL_TOGGLES,
    _command_tail,
    _extract_days,
    _panel_keyboard,
    _panel_text,
    _parse_permission_args,
    _permissions_text,
    _require_owner,
    _route_label,
    cmd_ban,
    cmd_grant,
    cmd_grants,
    cmd_help,
    cmd_id,
    cmd_login,
    cmd_panel,
    cmd_restore,
    cmd_revoke,
    cmd_stats,
    cmd_unban,
    cmd_whitelist,
    on_settings_callback,
)
from .bot_tickets import (
    _can_staff_ticket,
    _ticket_detail_text,
    _ticket_quality_text,
    cmd_reply,
    cmd_ticket,
    cmd_tickets,
)
from .bot_moderation import (
    FORWARD_SOURCES,
    MODEL_SOURCES,
    _execute_actions,
    _handle_detection,
    _handle_join_profile_detection,
    _handle_pool_hit,
    _judge_photo,
    on_chat_member,
    on_join_request,
    on_message,
)


async def _cleanup_expired(runtime: Runtime) -> None:
    try:
        removed = await asyncio.to_thread(runtime.repo.cleanup_expired)
        if any(removed.values()):
            logger.info("expired cleanup: %s", removed)
    except Exception:
        logger.exception("cleanup_expired failed")


async def _cleanup_loop(runtime: Runtime) -> None:
    while True:
        await asyncio.sleep(3600)
        await _cleanup_expired(runtime)


async def _post_init(application: Application) -> None:
    runtime: Runtime | None = application.bot_data.get("runtime")
    if runtime is None:
        return
    runtime.cleanup_task = asyncio.create_task(_cleanup_loop(runtime))
    try:
        await application.bot.set_my_commands(
            [
                BotCommand("ban", "管理员：封禁用户或频道马甲"),
                BotCommand("unban", "管理员：解封并清除 strikes，可临时加白"),
                BotCommand("whitelist", "管理员：加入本群白名单"),
                BotCommand("restore", "管理员：误杀恢复（参数为日志ID）"),
                BotCommand("stats", "管理员：本群统计"),
                BotCommand("panel", "管理员：本群设置面板"),
                BotCommand("id", "查看群组/用户 ID"),
                BotCommand("login", "私聊获取 WebUI 一次性登录码"),
                BotCommand("grant", "群主：授予 WebUI 管理权限"),
                BotCommand("revoke", "群主：撤销 WebUI 管理权限"),
                BotCommand("grants", "群主：查看 WebUI 管理授权"),
                BotCommand("ticket", "提交或查看工单"),
                BotCommand("tickets", "查看工单列表"),
                BotCommand("reply", "管理员：回复工单"),
                BotCommand("help", "查看命令说明"),
            ]
        )
    except TelegramError as exc:
        logger.warning("set_my_commands failed: %s", truncate(str(exc), 150))


async def _post_shutdown(application: Application) -> None:
    runtime: Runtime | None = application.bot_data.get("runtime")
    pending = list(runtime._alert_tasks) if runtime else []
    if pending:
        _done, still_running = await asyncio.wait(pending, timeout=3)
        for task in still_running:
            task.cancel()
        if still_running:
            await asyncio.gather(*still_running, return_exceptions=True)
    task = getattr(runtime, "cleanup_task", None) if runtime else None
    if task is not None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def _on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("unhandled bot error", exc_info=context.error)


def build_application(env: EnvConfig, runtime: Runtime | None = None) -> Application:
    env.validate_for_bot()
    if runtime is None:
        repo = Database(env.database_path, defaults=env.defaults)
        runtime = Runtime(
            env=env, repo=repo, ai=AIJudge(env, repo), tz=load_tz(env.timezone)
        )
    application = (
        Application.builder()
        .token(env.bot_token)
        # Use a dedicated pool for getUpdates with a longer read budget. PTB
        # adds the 10 s long-poll timeout to this value when sending the request.
        .get_updates_request(HTTPXRequest(read_timeout=10))
        .concurrent_updates(8)
        .post_init(_post_init)
        .post_shutdown(_post_shutdown)
        .build()
    )
    application.bot_data["runtime"] = runtime
    application.add_handler(CommandHandler("ban", cmd_ban))
    application.add_handler(CommandHandler("unban", cmd_unban))
    application.add_handler(CommandHandler("whitelist", cmd_whitelist))
    application.add_handler(CommandHandler("stats", cmd_stats))
    application.add_handler(CommandHandler("restore", cmd_restore))
    application.add_handler(CommandHandler("help", cmd_help))
    application.add_handler(CommandHandler("id", cmd_id))
    application.add_handler(CommandHandler("login", cmd_login))
    application.add_handler(CommandHandler("panel", cmd_panel))
    application.add_handler(CommandHandler("grant", cmd_grant))
    application.add_handler(CommandHandler("revoke", cmd_revoke))
    application.add_handler(CommandHandler("grants", cmd_grants))
    application.add_handler(CommandHandler("ticket", cmd_ticket))
    application.add_handler(CommandHandler("tickets", cmd_tickets))
    application.add_handler(CommandHandler("reply", cmd_reply))
    application.add_handler(CallbackQueryHandler(on_settings_callback, pattern=r"^st:-?\d+:"))
    application.add_handler(ChatMemberHandler(on_chat_member, ChatMemberHandler.CHAT_MEMBER))
    application.add_handler(ChatJoinRequestHandler(on_join_request))
    application.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS
            & ~filters.COMMAND
            & (
                filters.UpdateType.MESSAGE
                | filters.UpdateType.EDITED_MESSAGE
                | filters.UpdateType.CHANNEL_POST
                | filters.UpdateType.EDITED_CHANNEL_POST
            ),
            on_message,
        )
    )
    application.add_error_handler(_on_error)
    return application
