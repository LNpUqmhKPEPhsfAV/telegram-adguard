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

ADMIN_CACHE_TTL = 300.0
ALLOWED_GROUP_TYPES = {"group", "supergroup"}

_PUNISHMENT_ALERT_LABELS = {
    "mute": "已禁言", "ban": "已封禁", "ban_channel": "已封禁频道身份",
    "decline_join": "已拒绝入群", "delete_only": "仅删除消息",
}


@dataclass
class Runtime:
    env: EnvConfig
    repo: Database
    ai: AIJudge
    tz: ZoneInfo
    admin_cache: dict[tuple[int, int], tuple[bool, float]] = field(default_factory=dict)
    warned_no_vision: bool = False
    _alert_tasks: set[asyncio.Task[Any]] = field(default_factory=set)


@dataclass
class Actor:
    id: int
    type: str
    username: str | None
    display_name: str


@dataclass
class Target:
    id: int
    username: str | None
    display_name: str
    from_reply: bool = False


def _runtime(context: ContextTypes.DEFAULT_TYPE) -> Runtime:
    return context.application.bot_data["runtime"]


def _actor_label(update: Update) -> str:
    user = update.effective_user
    if user:
        return f"bot:{user.id}"
    chat = update.effective_chat
    return f"anonymous:{chat.id if chat else 'unknown'}"


def _error_text(exc: BaseException) -> str:
    return truncate(str(exc) or type(exc).__name__, 300)


async def _send_admin_alert(
    context: ContextTypes.DEFAULT_TYPE,
    runtime: Runtime,
    *,
    chat_id: int,
    settings: dict[str, Any],
    title: str,
    log_id: int | None = None,
    details: list[str],
) -> None:
    """Best-effort Telegram notification; alert failures never undo moderation."""
    if not runtime.env.alert_chat_ids:
        return
    try:
        merged = {**settings, **runtime.repo.get_settings(chat_id=int(chat_id))}
        if not merged.get("alert_enabled", True):
            return
    except Exception:
        logger.exception("alert settings read failed chat=%s", chat_id)
        return
    lines = [f"AdGuard · {title}", *details]
    if log_id is not None:
        lines.append(f"日志 #{log_id}")
    text = truncate("\n".join(lines), 1200)
    delivered = 0
    for recipient in runtime.env.alert_chat_ids:
        try:
            await context.bot.send_message(chat_id=recipient, text=text)
            delivered += 1
        except TelegramError as exc:
            logger.warning("admin alert failed recipient=%s: %s", recipient, _error_text(exc))
        except Exception:
            logger.exception("admin alert failed recipient=%s", recipient)
    if delivered:
        local_day = day_key(utcnow(), runtime.tz)
        try:
            runtime.repo.bump_metric(local_day, int(chat_id), "alerts_sent", delivered)
        except Exception:
            logger.exception("alert metric failed chat=%s", chat_id)


async def _alert_moderation_result(
    context: ContextTypes.DEFAULT_TYPE,
    runtime: Runtime,
    *,
    chat: Chat,
    actor: Actor,
    settings: dict[str, Any],
    log_id: int,
    reason: str,
    punishment: str,
    fields: dict[str, Any],
    score: float | None = None,
    category: str | None = None,
    now: datetime | None = None,
    join_profile: bool = False,
) -> None:
    if not runtime.env.alert_chat_ids:
        return
    title = "入群资料广告" if join_profile else "广告命中"
    details = [f"群：{chat.title or chat.id}（{chat.id}）"]
    if actor.id != int(chat.id):
        details.append(f"账号：{actor.display_name}（{actor.id}）")
        if actor.username:
            details.append(f"用户名：@{actor.username}")
    if score is not None:
        details.append(f"分数：{score:.2f}" + (f" · 分类：{category}" if category else ""))
    if reason:
        details.append(f"原因：{truncate(reason, 180)}")
    if fields.get("delete_ok"):
        details.append("消息：已删除")
    elif fields.get("delete_error"):
        details.append(f"删除失败：{truncate(str(fields['delete_error']), 140)}")
    if not join_profile:
        label = _PUNISHMENT_ALERT_LABELS.get(punishment, punishment)
        if fields.get("punishment_ok"):
            details.append(f"处置：{label}")
        elif fields.get("punishment_error"):
            details.append(f"处置失败（{label}）：{truncate(str(fields['punishment_error']), 140)}")
    await _send_admin_alert(
        context, runtime, chat_id=int(chat.id), settings=settings,
        title=title, log_id=log_id, details=details,
    )


def _alert_ai_failure(
    context: ContextTypes.DEFAULT_TYPE,
    runtime: Runtime,
    *,
    chat_id: int,
    settings: dict[str, Any],
    kind: str,
    exc: BaseException,
) -> None:
    if not runtime.env.alert_chat_ids:
        return
    label = "视觉模型" if kind == "vision" else "文本模型"
    details = [
        f"群：{chat_id}",
        f"{label}调用失败：{_error_text(exc)}",
        "本次失败不会删除消息，请检查 AI 供应商、路由配置与余额。",
    ]
    # The caller records ai_failures; sending must not block the message pipeline.
    # Strong refs keep fire-and-forget tasks alive; drop them on completion.
    async def send() -> None:
        try:
            await _send_admin_alert(
                context, runtime, chat_id=int(chat_id), settings=settings,
                title="模型调用失败", details=details,
            )
        except Exception:
            logger.exception("ai failure alert task failed chat=%s", chat_id)
    try:
        task = asyncio.create_task(send())
    except RuntimeError:
        # No running loop (e.g. a synchronous unit harness): log only.
        logger.info("AI failure alert skipped without running loop")
        return
    runtime._alert_tasks.add(task)
    task.add_done_callback(runtime._alert_tasks.discard)


def _muted_permissions() -> ChatPermissions:
    return ChatPermissions(
        can_send_messages=False,
        can_send_audios=False,
        can_send_documents=False,
        can_send_photos=False,
        can_send_videos=False,
        can_send_video_notes=False,
        can_send_voice_notes=False,
        can_send_polls=False,
        can_send_other_messages=False,
        can_add_web_page_previews=False,
        can_edit_tag=False,
        can_react_to_messages=False,
    )


def _display_user(user: User) -> str:
    return user.full_name or (f"@{user.username}" if user.username else str(user.id))


def _actor_from_message(message: Message) -> tuple[Actor, int | None, str | None] | None:
    if message.sender_chat and message.sender_chat.id != message.chat_id:
        sender_chat = message.sender_chat
        return (
            Actor(
                id=int(sender_chat.id),
                type="channel",
                username=sender_chat.username,
                display_name=sender_chat.title or str(sender_chat.id),
            ),
            int(sender_chat.id),
            sender_chat.title,
        )
    if message.from_user is None:
        return None
    user = message.from_user
    return Actor(
        id=int(user.id),
        type="user",
        username=user.username,
        display_name=_display_user(user),
    ), None, None


def _describe_forward(message: Message) -> str | None:
    origin = message.forward_origin
    if origin is None:
        return None
    kind = getattr(origin, "type", None)
    kind_text = getattr(kind, "value", kind) or "forward"
    detail = ""
    sender_user = getattr(origin, "sender_user", None)
    chat = getattr(origin, "chat", None)
    sender_name = getattr(origin, "sender_user_name", None)
    if sender_user is not None:
        detail = f"@{sender_user.username}" if sender_user.username else _display_user(sender_user)
    elif chat is not None:
        detail = chat.title or (f"@{chat.username}" if chat.username else str(chat.id))
    elif sender_name:
        detail = sender_name
    return truncate(f"{kind_text}:{detail}".strip(":"), 300)


def _is_new_member(member: dict[str, Any] | None, settings: dict[str, Any], now: datetime) -> bool:
    if not member:
        return True
    hours = int(settings.get("new_member_hours", 0))
    limit = int(settings.get("new_member_messages", 0))
    joined = parse_ts(member.get("joined_at"))
    by_time = bool(hours > 0 and joined is not None and now - joined < timedelta(hours=hours))
    by_count = bool(limit > 0 and int(member.get("message_count", 0)) <= limit)
    return by_time or by_count


def _vision_available(runtime: Runtime, settings: dict[str, Any]) -> bool:
    checker = getattr(runtime.ai, "vision_available", None)
    if callable(checker):
        try:
            return bool(checker(settings))
        except Exception:
            logger.exception("failed to check vision route availability")
            return False
    return bool(runtime.env.vision_configured)


async def _admin_status(
    bot: Bot,
    runtime: Runtime,
    chat_id: int,
    user_id: int,
    *,
    force: bool = False,
) -> bool | None:
    cache_key = (chat_id, user_id)
    now = time.monotonic()
    cached = runtime.admin_cache.get(cache_key)
    if not force and cached and cached[1] > now:
        return cached[0]
    try:
        member = await bot.get_chat_member(chat_id, user_id)
    except TelegramError as exc:
        logger.warning("get_chat_member failed for admin check: %s", truncate(str(exc), 150))
        return None
    result = member.status in {"administrator", "creator"}
    runtime.admin_cache[cache_key] = (result, time.monotonic() + ADMIN_CACHE_TTL)
    if len(runtime.admin_cache) > 3000:
        expired = [key for key, value in runtime.admin_cache.items() if value[1] <= now]
        for key in expired:
            runtime.admin_cache.pop(key, None)
    return result


async def _require_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    message = update.effective_message
    chat = update.effective_chat
    if message is None or chat is None:
        return False
    if message.sender_chat is not None and message.sender_chat.id == chat.id:
        return True
    user = update.effective_user
    if user is None:
        return False
    runtime = _runtime(context)
    status = await _admin_status(context.bot, runtime, int(chat.id), int(user.id), force=True)
    if status is True:
        return True
    if status is None:
        await _safe_reply(message, "无法确认管理员身份，请稍后再试。")
    else:
        await _safe_reply(message, "⛔ 只有群管理员可以使用此命令。")
    return False


async def _safe_reply(message: Message, text: str) -> None:
    try:
        await message.reply_text(text)
    except TelegramError as exc:
        logger.warning("failed to send reply: %s", truncate(str(exc), 150))


async def _safe_reply_markup(
    message: Message, text: str, reply_markup: InlineKeyboardMarkup | None = None
) -> None:
    try:
        await message.reply_text(text, reply_markup=reply_markup)
    except TelegramError as exc:
        logger.warning("failed to send reply: %s", truncate(str(exc), 150))


async def _resolve_target(
    update: Update, context: ContextTypes.DEFAULT_TYPE, tokens: list[str]
) -> tuple[Target | None, list[str]]:
    message = update.effective_message
    chat = update.effective_chat
    if message is None or chat is None:
        return None, tokens
    reply = message.reply_to_message
    if reply is not None:
        if reply.sender_chat is not None and reply.sender_chat.id != chat.id:
            sender_chat = reply.sender_chat
            return Target(
                id=int(sender_chat.id),
                username=sender_chat.username,
                display_name=sender_chat.title or str(sender_chat.id),
                from_reply=True,
            ), tokens
        if reply.from_user is not None:
            user = reply.from_user
            return Target(
                id=int(user.id), username=user.username, display_name=_display_user(user), from_reply=True
            ), tokens
    if not tokens:
        await _safe_reply(message, "请指定用户 ID / 用户名，或回复目标消息。")
        return None, tokens
    token = tokens[0].strip()
    rest = tokens[1:]
    if re.fullmatch(r"-?\d+", token):
        target_id = int(token)
        return Target(id=target_id, username=None, display_name=str(target_id)), rest
    if token.startswith("@") and len(token) > 1:
        try:
            target_chat = await context.bot.get_chat(token)
        except TelegramError as exc:
            await _safe_reply(message, f"找不到目标 {token}: {_error_text(exc)}")
            return None, rest
        return Target(
            id=int(target_chat.id),
            username=target_chat.username,
            display_name=target_chat.title or target_chat.full_name or token,
        ), rest
    await _safe_reply(message, "目标格式应为数字 ID 或 @username，或直接回复目标消息。")
    return None, rest
