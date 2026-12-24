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
from .repository import Database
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
FORWARD_SOURCES = {"channel", "forward"}
MODEL_SOURCES = {"text", "image", "text+image", "profile_bio", "profile_avatar"}
PANEL_TOGGLES = (
    ("ai_enabled", "AI 审核"),
    ("prefilter_enabled", "本地预过滤"),
    ("profile_check_enabled", "资料检查"),
)
IMAGE_MODE_LABELS = {"off": "关闭", "suspicious": "仅可疑", "all": "全部"}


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


_PUNISHMENT_ALERT_LABELS = {
    "mute": "已禁言", "ban": "已封禁", "ban_channel": "已封禁频道身份",
    "decline_join": "已拒绝入群", "delete_only": "仅删除消息",
}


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


def _extract_days(tokens: list[str], default_days: int) -> tuple[int, str]:
    if tokens and re.fullmatch(r"\d{1,4}", tokens[0]):
        days = int(tokens[0])
        if 0 <= days <= 3650:
            return days, " ".join(tokens[1:]).strip()
    return default_days, " ".join(tokens).strip()


# ---------------------------------------------------------------------- commands
async def cmd_ban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _require_admin(update, context):
        return
    message = update.effective_message
    chat = update.effective_chat
    if message is None or chat is None:
        return
    target, rest = await _resolve_target(update, context, list(context.args or []))
    if target is None:
        await _safe_reply(message, "用法：/ban [用户ID或@username] [原因]；或回复目标消息后发送 /ban。")
        return
    if target.id == context.bot.id:
        await _safe_reply(message, "不能对 bot 自身执行该操作。")
        return
    reason = truncate(" ".join(rest), 200)
    runtime = _runtime(context)
    try:
        if target.id < 0:
            await context.bot.ban_chat_sender_chat(chat.id, sender_chat_id=target.id)
        else:
            member = await context.bot.get_chat_member(chat.id, target.id)
            if member.status in {"administrator", "creator"}:
                await _safe_reply(message, "不能封禁群管理员或群主。")
                return
            await context.bot.ban_chat_member(chat.id, target.id)
    except TelegramError as exc:
        await _safe_reply(message, f"封禁失败：{_error_text(exc)}")
        return
    runtime.repo.add_audit(_actor_label(update), "command.ban", str(target.id), reason)
    suffix = f"\n原因：{reason}" if reason else ""
    await _safe_reply(message, f"已封禁 {target.display_name}（ID: {target.id}）。{suffix}")


async def cmd_unban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _require_admin(update, context):
        return
    message = update.effective_message
    chat = update.effective_chat
    if message is None or chat is None:
        return
    target, rest = await _resolve_target(update, context, list(context.args or []))
    if target is None:
        await _safe_reply(message, "用法：/unban [用户ID或@username] [加白天数] [原因]；或回复目标消息后发送 /unban。")
        return
    runtime = _runtime(context)
    settings = runtime.repo.get_settings(chat_id=int(chat.id))
    days, reason = _extract_days(rest, int(settings.get("appeal_whitelist_days", 7)))
    if not reason:
        reason = f"管理员 {_actor_label(update)} 解封"
    try:
        outcome = await release_account(
            runtime.repo,
            runtime.env,
            user_id=target.id,
            username=target.username,
            chat_id=int(chat.id),
            actor=_actor_label(update),
            reason=reason,
            whitelist_days=days,
        )
    except Exception as exc:
        logger.exception("unban command failed")
        await _safe_reply(message, f"解封失败：{_error_text(exc)}")
        return
    lines = [
        f"已解除 {target.display_name}（ID: {target.id}）的封禁/禁言，本群 strikes 与全局账号池记录已清零。"
    ]
    if days > 0:
        lines.append(f"已加入本群白名单 {days} 天。")
    else:
        lines.append("本次未添加白名单。")
    lines.extend(f"⚠️ {item}" for item in outcome.warnings[:3])
    await _safe_reply(message, "\n".join(lines))


async def cmd_whitelist(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _require_admin(update, context):
        return
    message = update.effective_message
    chat = update.effective_chat
    if message is None or chat is None:
        return
    target, rest = await _resolve_target(update, context, list(context.args or []))
    if target is None:
        await _safe_reply(message, "用法：/whitelist [用户ID或@username] [天数，0=永久] [原因]；也可回复目标消息后发送。")
        return
    runtime = _runtime(context)
    days, reason = _extract_days(rest, 0)
    expires_at = utcnow() + timedelta(days=days) if days > 0 else None
    runtime.repo.add_whitelist(
        chat_id=int(chat.id),
        user_id=target.id,
        username=target.username,
        reason=reason or f"管理员 {_actor_label(update)} 手动加白",
        added_by=_actor_label(update),
        expires_at=expires_at,
    )
    until = f"{days} 天后到期" if days > 0 else "永久有效"
    await _safe_reply(
        message,
        f"已将 {target.display_name}（ID: {target.id}）加入本群白名单，{until}。\n"
        "白名单只跳过自动审核；如需解除已有封禁/禁言和 strikes，请使用 /unban。",
    )


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _require_admin(update, context):
        return
    chat = update.effective_chat
    message = update.effective_message
    if chat is None or message is None:
        return
    runtime = _runtime(context)
    now = utcnow()
    local_today = now.astimezone(runtime.tz).date()
    days = [(local_today - timedelta(days=offset)).isoformat() for offset in range(6, -1, -1)]
    overview = runtime.repo.stats_overview(
        days=days, today=local_today.isoformat(), chat_id=int(chat.id), tz=runtime.tz
    )
    today = overview["today"]
    categories = overview["categories"]
    cat_text = "、".join(
        f"{CATEGORY_LABELS.get(item['category'], item['category'])} {item['count']}" for item in categories[:5]
    ) or "无"
    trend = " → ".join(f"{item['day'][5:]}:{item['ads_detected']}" for item in overview["trend"])
    await _safe_reply(
        message,
        "\n".join(
            [
                "📊 本群今日统计",
                f"消息 {today['total_messages']} · 预过滤跳过 {today['prefilter_skipped']} · 模型调用 {today['model_calls']} · 缓存命中 {today['cache_hits']} · AI失败 {today['ai_failures']}",
                f"广告判定 {today['ads_detected']} · 删除 {today['deleted']} · 禁言 {today['muted']} · 封禁 {today['banned']} · 账号池拦截 {today['pool_restricted']} · 恢复 {today['restored']}",
                f"分类：{cat_text}",
                f"近7日拦截：{trend}",
            ]
        ),
    )


async def cmd_restore(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _require_admin(update, context):
        return
    message = update.effective_message
    chat = update.effective_chat
    if message is None or chat is None:
        return
    args = list(context.args or [])
    if not args or not re.fullmatch(r"#?\d+", args[0].strip()):
        await _safe_reply(message, "用法：/restore <拦截日志ID>。日志 ID 可在 WebUI 的拦截日志页查看。")
        return
    log_id = int(args[0].strip().lstrip("#"))
    runtime = _runtime(context)
    log = runtime.repo.get_log(log_id)
    if log is None or int(log["chat_id"]) != int(chat.id):
        await _safe_reply(message, "本群没有找到该拦截日志，请确认日志 ID 属于当前群。")
        return
    try:
        outcome = await restore_log_entry(
            runtime.repo, runtime.env, log_id, actor=_actor_label(update), note="管理员命令 /restore"
        )
    except AdminActionError as exc:
        await _safe_reply(message, f"恢复失败：{exc}")
        return
    except Exception as exc:
        logger.exception("restore command failed")
        await _safe_reply(message, f"恢复失败：{_error_text(exc)}")
        return
    lines = ["已恢复该误杀记录，并回滚对应 strikes、账号池计数并把原文回喂为误杀样本。"]
    if outcome.log.get("punishment") == "decline_join":
        lines = ["已标记该入群拦截为误杀，并回滚账号池计数。"]
    lines.extend(f"⚠️ {item}" for item in outcome.warnings[:3])
    await _safe_reply(message, "\n".join(lines))


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None:
        return
    await _safe_reply(
        message,
        "群广告管理 bot 管理员命令：\n"
        "/ban [ID/@用户|回复] [原因] — 封禁用户/频道马甲\n"
        "/unban [ID/@用户|回复] [加白天数] [原因] — 解封、解除禁言、清 strikes 与账号池，并临时加白\n"
        "/whitelist [ID/@用户|回复] [天数|0=永久] [原因] — 加入本群白名单\n"
        "/restore <日志ID> — 误杀恢复：重发消息、回滚计数、回喂误杀样本\n"
        "/stats — 本群今日与近 7 日统计\n"
        "/panel — 打开本群设置面板（AI、图片、资料、阈值、模型路线）\n"
        "/id — 查看当前群 ID（可配合 WebUI 分群授权）\n"
        "私聊 /login — 获取 WebUI 一次性登录码\n"
        "/ticket 标题 | 正文 — 提交工单（申诉/误杀/加白等）；/ticket <ID> 查看进度\n"
        "/tickets — 查看我的工单（管理员可查看授权群组工单）\n"
        "/reply <工单ID> 内容 — 管理员在 Telegram 回复工单\n"
        "群主专属：/grant <用户ID> [权限]（省略用户ID即授权自己全部权限）、/revoke <用户ID>、/grants",
    )


# ---------------------------------------------------- delegated admins & panel
def _command_tail(message: Message) -> str:
    parts = (message.text or "").split(None, 1)
    return parts[1].strip() if len(parts) > 1 else ""


def _parse_permission_args(tokens: list[str]) -> tuple[list[str], list[str]]:
    raw = " ".join(tokens).replace("，", ",").strip().lower()
    if not raw:
        return list(DELEGATE_PERMISSIONS), []
    requested = [part.strip() for part in raw.split(",") if part.strip()]
    if "all" in requested or "全部" in requested:
        return list(DELEGATE_PERMISSIONS), []
    invalid = [part for part in requested if part not in DELEGATE_PERMISSIONS]
    valid = sorted({part for part in requested if part in DELEGATE_PERMISSIONS})
    return valid, invalid


def _permissions_text(permissions: list[str]) -> str:
    return "、".join(PERMISSION_LABELS.get(item, item) for item in permissions)


async def _require_owner(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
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
    if runtime.env.is_super_admin(int(user.id)):
        return True
    try:
        member = await context.bot.get_chat_member(chat.id, user.id)
    except TelegramError as exc:
        await _safe_reply(message, f"无法确认群主身份：{_error_text(exc)}")
        return False
    if member.status == "creator":
        return True
    await _safe_reply(message, "⛔ 只有群主或环境变量配置的超级管理员可以使用此命令。")
    return False


async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    if message is None or chat is None:
        return
    lines: list[str] = []
    if chat.type in ALLOWED_GROUP_TYPES:
        lines.append(f"本群 ID：{chat.id}")
    else:
        lines.append(f"当前会话 ID：{chat.id}")
    user = update.effective_user
    if user is not None:
        lines.append(f"你的用户 ID：{user.id}")
    if chat.type in ALLOWED_GROUP_TYPES:
        lines.append("WebUI 登录码请在私聊 bot 中发送 /login 获取。")
    await _safe_reply(message, "\n".join(lines))


async def cmd_login(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if message is None or chat is None:
        return
    if chat.type != "private":
        await _safe_reply(message, "安全原因，请在私聊 bot 中发送 /login 获取 WebUI 登录码。")
        return
    if user is None or user.is_bot:
        return
    runtime = _runtime(context)
    code = runtime.repo.create_login_code(
        user_id=int(user.id), username=user.username, display_name=_display_user(user)
    )
    await _safe_reply(
        message,
        f"WebUI 一次性登录码：{code}\n"
        "5 分钟内有效，仅可使用一次。\n"
        "打开 WebUI 登录页，切到「Telegram 登录码」，输入上面的 8 位码即可。不要把登录码转发给他人。",
    )


async def cmd_grant(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    if message is None or chat is None or chat.type not in ALLOWED_GROUP_TYPES:
        if message:
            await _safe_reply(message, "请在群组内使用 /grant。")
        return
    if not await _require_owner(update, context):
        return
    runtime = _runtime(context)
    args = list(context.args or [])
    user = update.effective_user
    if not args:
        if user is None:
            await _safe_reply(message, "用法：/grant <用户ID> [权限，逗号分隔，默认全部]；群主直接发送 /grant 授权自己。")
            return
        target_id = int(user.id)
        username = user.username
        display_name = _display_user(user)
        permissions = list(DELEGATE_PERMISSIONS)
    else:
        token = args[0].strip().lstrip("@")
        if not re.fullmatch(r"\d+", token):
            await _safe_reply(message, "用法：/grant <数字用户ID> [权限，逗号分隔，默认全部]；群主可省略参数直接授权自己。")
            return
        target_id = int(token)
        permissions, invalid = _parse_permission_args(args[1:])
        if invalid:
            await _safe_reply(
                message, f"未知权限：{', '.join(invalid)}。可用权限：{', '.join(DELEGATE_PERMISSIONS)}，或直接不填表示全部。"
            )
            return
        if not permissions:
            await _safe_reply(message, "请至少指定一个有效权限，或直接不填表示全部权限。")
            return
        username = None
        display_name = str(target_id)
        try:
            member = await context.bot.get_chat_member(chat.id, target_id)
        except TelegramError:
            member = None
        if member is not None and getattr(member, "user", None) is not None:
            target_user = member.user
            username = target_user.username
            display_name = _display_user(target_user)
    runtime.repo.upsert_group_admin(
        chat_id=int(chat.id),
        user_id=target_id,
        username=username,
        display_name=display_name,
        permissions=permissions,
        created_by=_actor_label(update),
    )
    await _safe_reply(
        message,
        f"已授权 {display_name}（ID: {target_id}）使用本群 WebUI 管理功能：{_permissions_text(permissions)}。\n"
        "对方需私聊 bot 发送 /login 获取 WebUI 一次性登录码。",
    )


async def cmd_revoke(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    if message is None or chat is None or chat.type not in ALLOWED_GROUP_TYPES:
        if message:
            await _safe_reply(message, "请在群组内使用 /revoke。")
        return
    if not await _require_owner(update, context):
        return
    args = list(context.args or [])
    if not args or not re.fullmatch(r"\d+", args[0].strip()):
        await _safe_reply(message, "用法：/revoke <数字用户ID>")
        return
    runtime = _runtime(context)
    target_id = int(args[0].strip())
    removed = runtime.repo.delete_group_admin(int(chat.id), target_id, _actor_label(update))
    await _safe_reply(
        message,
        f"已撤销用户 {target_id} 在本群的 WebUI 管理授权。" if removed else "未找到该用户在本群的 WebUI 管理授权。",
    )


async def cmd_grants(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    if message is None or chat is None or chat.type not in ALLOWED_GROUP_TYPES:
        if message:
            await _safe_reply(message, "请在群组内使用 /grants。")
        return
    if not await _require_owner(update, context):
        return
    runtime = _runtime(context)
    rows = runtime.repo.list_group_admins(chat_id=int(chat.id))
    if not rows:
        await _safe_reply(message, "本群尚未授予任何 WebUI 管理权限。群主发送 /grant 可授权自己或他人。")
        return
    lines = ["本群已授权的 WebUI 管理员："]
    for row in rows[:25]:
        who = row.get("display_name") or row.get("username") or str(row.get("user_id"))
        permissions = parse_permissions(row.get("permissions"))
        expiration = f"，到期 {row.get('expires_at')}" if row.get("expires_at") else ""
        lines.append(f"• {who}（ID: {row.get('user_id')}）— {_permissions_text(permissions)}{expiration}")
    lines.append("撤销授权：/revoke <用户ID>")
    await _safe_reply(message, "\n".join(lines)[:3900])


def _route_label(repo: Database, route_id: Any, kind: str) -> str:
    try:
        wanted = int(route_id or 0)
    except (TypeError, ValueError):
        wanted = 0
    if not wanted:
        return "自动选择（按优先级 + 环境变量兜底）"
    for row in repo.list_ai_routes(kind=kind):
        if int(row["id"]) == wanted:
            status = "启用" if int(row.get("enabled", 1)) else "停用"
            return f"#{wanted} {row.get('provider_name') or '供应商'}/{row.get('model')}（{status}）"
    return f"#{wanted}（已不存在，自动回退）"


def _panel_text(chat_id: int, settings: dict[str, Any], repo: Database) -> str:
    def state(key: str) -> str:
        return "开" if bool(settings.get(key, True)) else "关"

    image_mode = str(settings.get("image_scan_mode", "suspicious"))
    lines = [
        f"⚙️ 本群广告审核设置（群 {chat_id}）",
        f"AI 审核：{state('ai_enabled')} · 本地预过滤：{state('prefilter_enabled')} · 入群资料检查：{state('profile_check_enabled')}",
        f"图片识别：{IMAGE_MODE_LABELS.get(image_mode, image_mode)} · 删除阈值：{float(settings.get('threshold', 0.75)):.2f}",
        f"文本模型：{_route_label(repo, settings.get('text_route_id'), 'text')}",
        f"视觉模型：{_route_label(repo, settings.get('vision_route_id'), 'vision')}",
        "",
        "点击按钮立即生效，改动会写入审计日志；只影响本群。",
    ]
    return "\n".join(lines)


def _panel_keyboard(chat_id: int, settings: dict[str, Any]) -> InlineKeyboardMarkup:
    def button(text: str, action: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(text, callback_data=f"st:{chat_id}:{action}")

    rows: list[list[InlineKeyboardButton]] = []
    for index in range(0, len(PANEL_TOGGLES), 2):
        row = []
        for key, label in PANEL_TOGGLES[index : index + 2]:
            enabled = bool(settings.get(key, True))
            row.append(button(f"{'✅' if enabled else '⬜'} {label}", key))
        rows.append(row)
    image_mode = str(settings.get("image_scan_mode", "suspicious"))
    rows.append([button(f"🖼 图片识别：{IMAGE_MODE_LABELS.get(image_mode, image_mode)}", "image_mode")])
    rows.append(
        [
            button("阈值 −0.05", "th_down"),
            button(f"阈值 {float(settings.get('threshold', 0.75)):.2f}", "noop"),
            button("阈值 +0.05", "th_up"),
        ]
    )
    rows.append([button("切换文本模型路线", "route_text"), button("切换视觉模型路线", "route_vision")])
    rows.append([button("恢复全局默认", "reset")])
    return InlineKeyboardMarkup(rows)


async def cmd_panel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _require_admin(update, context):
        return
    message = update.effective_message
    chat = update.effective_chat
    if message is None or chat is None:
        return
    runtime = _runtime(context)
    settings = runtime.repo.get_settings(chat_id=int(chat.id))
    await _safe_reply_markup(
        message, _panel_text(int(chat.id), settings, runtime.repo), _panel_keyboard(int(chat.id), settings)
    )


async def on_settings_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or not query.data:
        return
    parts = query.data.split(":", 2)
    if len(parts) != 3 or parts[0] != "st":
        return
    try:
        chat_id = int(parts[1])
    except ValueError:
        return
    action = parts[2]
    chat = update.effective_chat
    if chat is None or int(chat.id) != chat_id:
        await query.answer("该设置按钮不属于当前会话。", show_alert=True)
        return
    runtime = _runtime(context)
    allowed = False
    user = update.effective_user
    if user is not None:
        if runtime.env.is_super_admin(int(user.id)):
            allowed = True
        else:
            allowed = await _admin_status(context.bot, runtime, chat_id, int(user.id), force=True) is True
    if not allowed and query.message is not None:
        sender_chat = getattr(query.message, "sender_chat", None)
        if sender_chat is not None and int(sender_chat.id) == chat_id:
            allowed = True
    if not allowed:
        await query.answer("⛔ 只有群管理员可以修改设置。", show_alert=True)
        return
    try:
        settings = runtime.repo.get_settings(chat_id=chat_id)
        if action == "noop":
            await query.answer("阈值调整步长为 0.05，范围 0.50–0.99。")
            return
        patch: dict[str, Any] | None = None
        note = "已更新"
        if action in {key for key, _ in PANEL_TOGGLES}:
            patch = {action: not bool(settings.get(action, True))}
        elif action == "image_mode":
            modes = ["off", "suspicious", "all"]
            current = str(settings.get("image_scan_mode", "suspicious"))
            nxt = modes[(modes.index(current) + 1) % len(modes)] if current in modes else "suspicious"
            patch = {"image_scan_mode": nxt}
            note = f"图片识别已切换为：{IMAGE_MODE_LABELS[nxt]}"
        elif action in {"th_down", "th_up"}:
            current_threshold = float(settings.get("threshold", 0.75))
            current_threshold += 0.05 if action == "th_up" else -0.05
            patch = {"threshold": round(max(0.5, min(0.99, current_threshold)), 2)}
        elif action in {"route_text", "route_vision"}:
            kind = "text" if action == "route_text" else "vision"
            key = "text_route_id" if kind == "text" else "vision_route_id"
            ids = [int(row["id"]) for row in runtime.repo.list_ai_routes(kind=kind)]
            options = [0, *ids]
            try:
                current_route = int(settings.get(key) or 0)
            except (TypeError, ValueError):
                current_route = 0
            nxt = options[(options.index(current_route) + 1) % len(options)] if current_route in options else 0
            patch = {key: nxt}
            note = f"{'文本' if kind == 'text' else '视觉'}模型路线：" + (
                "自动选择" if nxt == 0 else f"#{nxt}"
            )
        elif action == "reset":
            runtime.repo.reset_group_settings(chat_id, _actor_label(update))
            note = "已恢复全局默认设置"
        else:
            await query.answer("未知按钮。", show_alert=True)
            return
        if patch is not None:
            runtime.repo.update_settings(patch, _actor_label(update), chat_id=chat_id)
        settings = runtime.repo.get_settings(chat_id=chat_id)
        await query.answer(note)
        try:
            await query.edit_message_text(
                _panel_text(chat_id, settings, runtime.repo), reply_markup=_panel_keyboard(chat_id, settings)
            )
        except TelegramError as exc:
            logger.warning("failed to edit settings panel: %s", truncate(str(exc), 150))
    except Exception as exc:  # noqa: BLE001 - Telegram callbacks must always be answered
        logger.exception("settings callback failed")
        try:
            await query.answer(f"更新失败：{_error_text(exc)}", show_alert=True)
        except TelegramError:
            pass


# --------------------------------------------------------------------- tickets
def _ticket_quality_text(ticket: dict[str, Any]) -> str:
    quality = str(ticket.get("ai_quality") or "")
    if not quality:
        return "未研判"
    label = TICKET_QUALITY_LABELS.get(quality, quality)
    score = ticket.get("ai_quality_score")
    if score is None:
        return label
    try:
        return f"{label}（{float(score):.2f}）"
    except (TypeError, ValueError):
        return label


async def _can_staff_ticket(
    context: ContextTypes.DEFAULT_TYPE,
    runtime: Runtime,
    ticket: dict[str, Any],
    user_id: int,
) -> bool:
    if runtime.env.is_super_admin(int(user_id)):
        return True
    raw_chat_id = ticket.get("chat_id")
    if raw_chat_id is None:
        return False
    chat_id = int(raw_chat_id)
    grant = runtime.repo.get_group_admin(chat_id, int(user_id))
    if grant is not None and "tickets" in parse_permissions(grant.get("permissions")):
        return True
    return await _admin_status(context.bot, runtime, chat_id, int(user_id)) is True


def _ticket_detail_text(
    ticket: dict[str, Any], messages: list[dict[str, Any]], *, staff: bool
) -> str:
    status = str(ticket.get("status") or "")
    category = str(ticket.get("category") or "")
    priority = str(ticket.get("priority") or "")
    lines = [
        f"🎫 工单 #{ticket.get('id')} · {TICKET_STATUS_LABELS.get(status, status)}",
        f"标题：{ticket.get('subject')}",
        f"分类：{TICKET_CATEGORY_LABELS.get(category, category)} · 优先级：{TICKET_PRIORITY_LABELS.get(priority, priority)}",
        f"用户：{ticket.get('display_name') or ticket.get('username') or ticket.get('user_id')}（ID: {ticket.get('user_id')}）",
    ]
    if ticket.get("chat_id"):
        lines.append(f"相关群：{ticket.get('chat_id')}")
    if staff:
        lines.append(f"AI 初筛：{_ticket_quality_text(ticket)}")
        if ticket.get("ai_quality_reason"):
            lines.append(f"AI 理由：{ticket.get('ai_quality_reason')}")
        if ticket.get("ai_suggestion"):
            lines.append(f"AI 建议：{ticket.get('ai_suggestion')}")
    lines.extend(["", "正文：", str(ticket.get("body") or "")[:2500]])
    for msg in messages:
        author_type = str(msg.get("author_type") or "")
        prefix = {"user": "👤 用户", "staff": "🛡 管理员", "system": "⚙️ 系统"}.get(author_type, author_type)
        internal_mark = "（内部备注）" if int(msg.get("is_internal") or 0) else ""
        lines.append("")
        lines.append(f"{prefix} {msg.get('author_name') or msg.get('author_id') or ''}{internal_mark}：")
        lines.append(str(msg.get("body") or "")[:1200])
    return "\n".join(lines)[:3900]


async def cmd_ticket(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if message is None or chat is None or user is None:
        return
    runtime = _runtime(context)
    if chat.type in {"private", "channel"}:
        await _safe_reply(message, "群内工单需要关联一个已记录的群组；请在当前群提交工单或联系群管理员。")
        return
    tail = _command_tail(message)
    if not tail:
        await _safe_reply(
            message,
            "工单命令：\n"
            "/ticket 标题 | 正文 — 新建工单（申诉、误杀、加白、Bug、滥用举报等）\n"
            "/ticket <ID> — 查看工单进度\n"
            "/ticket reply <ID> 内容 — 追加回复\n"
            "/tickets — 查看工单列表",
        )
        return
    lower = tail.lower()
    if lower.startswith("reply "):
        parts = tail.split(None, 2)
        if len(parts) < 3 or not parts[1].isdigit():
            await _safe_reply(message, "用法：/ticket reply <工单ID> 内容")
            return
        ticket_id = int(parts[1])
        ticket = runtime.repo.get_ticket(ticket_id)
        if ticket is None or int(ticket.get("user_id") or 0) != int(user.id):
            await _safe_reply(message, "未找到你的工单。")
            return
        if ticket.get("status") == "closed":
            await _safe_reply(message, "该工单已关闭，请新建工单。")
            return
        runtime.repo.add_ticket_message(
            ticket_id,
            author_type="user",
            author_id=str(user.id),
            author_name=_display_user(user),
            body=parts[2],
        )
        await _safe_reply(message, f"已追加到工单 #{ticket_id}。")
        return
    if tail.isdigit():
        ticket = runtime.repo.get_ticket(int(tail))
        if ticket is None:
            await _safe_reply(message, "未找到该工单。")
            return
        staff = await _can_staff_ticket(context, runtime, ticket, int(user.id))
        if not staff and int(ticket.get("user_id") or 0) != int(user.id):
            await _safe_reply(message, "未找到该工单，或你无权查看。")
            return
        messages = runtime.repo.list_ticket_messages(int(ticket["id"]), include_internal=staff)
        await _safe_reply(message, _ticket_detail_text(ticket, messages, staff=staff))
        return
    if "|" in tail:
        subject, body = tail.split("|", 1)
        subject = subject.strip() or "未命名工单"
        body = body.strip()
    else:
        subject = tail[:60]
        body = tail
    if not body:
        await _safe_reply(message, "请在工单中填写正文，例如：/ticket 加白申请 | 我在群里被误杀，请恢复。")
        return
    chat_id_arg = int(chat.id) if chat.type in ALLOWED_GROUP_TYPES else None
    ticket_settings = runtime.repo.get_settings(chat_id=chat_id_arg)
    ticket_id = runtime.repo.create_ticket(
        user_id=int(user.id),
        username=user.username,
        display_name=_display_user(user),
        chat_id=chat_id_arg,
        subject=subject[:200],
        body=body[:5000],
        source="telegram",
        auto_ai_review=bool(ticket_settings.get("ticket_auto_ai_review", True)),
    )
    await _safe_reply(
        message,
        f"已创建工单 #{ticket_id}（{subject[:40]}）。\n"
        f"可在 WebUI 查看进度，或发送 /ticket {ticket_id} 查看。",
    )
    quality = ""
    if ticket_settings.get("ticket_auto_ai_review", True):
        quality = await assess_ticket_with_ai(runtime.repo, runtime.ai, ticket_id)
    await alert_ticket(
        context.bot, runtime.repo, ticket_id=ticket_id, settings=ticket_settings,
        alert_chat_ids=runtime.env.alert_chat_ids, ai_quality=quality or "",
    )


async def cmd_tickets(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None:
        return
    runtime = _runtime(context)
    staff = runtime.env.is_super_admin(int(user.id))
    grants = runtime.repo.get_delegated_admin_for_user(int(user.id))
    if staff:
        page = runtime.repo.list_tickets(page=1, page_size=10)
        scope_note = "全部工单"
    else:
        chat_ids = [
            int(row["chat_id"]) for row in grants if "tickets" in parse_permissions(row.get("permissions"))
        ]
        if chat_ids:
            page = runtime.repo.list_tickets(page=1, page_size=10, chat_ids=chat_ids)
            scope_note = "我获授权的群组工单"
            staff = True
        else:
            page = runtime.repo.list_tickets(page=1, page_size=10, user_id=int(user.id))
            scope_note = "我的工单"
    rows = page["items"]
    if not rows:
        await _safe_reply(message, f"{scope_note}：暂无工单。\n发送 /ticket 标题 | 正文 可新建工单。")
        return
    lines = [f"{scope_note}（最新 10 条）："]
    for row in rows:
        status = str(row.get("status") or "")
        lines.append(
            f"#{row.get('id')} [{TICKET_STATUS_LABELS.get(status, status)}] {str(row.get('subject') or '')[:36]}"
            + (f" · AI：{_ticket_quality_text(row)}" if staff else "")
        )
    lines.append("详情：/ticket <ID>；回复：/reply <ID> 内容（管理员）")
    await _safe_reply(message, "\n".join(lines)[:3900])


async def cmd_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if message is None or chat is None or user is None:
        return
    tail = _command_tail(message)
    parts = tail.split(None, 1)
    if len(parts) < 2 or not parts[0].isdigit():
        await _safe_reply(message, "用法：/reply <工单ID> <回复内容>（内部备注在 WebUI 工单页填写）")
        return
    runtime = _runtime(context)
    ticket_id = int(parts[0])
    ticket = runtime.repo.get_ticket(ticket_id)
    if ticket is None:
        await _safe_reply(message, "未找到该工单。")
        return
    if not await _can_staff_ticket(context, runtime, ticket, int(user.id)):
        await _safe_reply(message, "⛔ 你无权回复该工单。")
        return
    runtime.repo.add_ticket_message(
        ticket_id,
        author_type="staff",
        author_id=str(user.id),
        author_name=_display_user(user),
        body=parts[1],
    )
    await _safe_reply(message, f"已回复工单 #{ticket_id}。")
    try:
        await context.bot.send_message(
            chat_id=int(ticket["user_id"]),
            text=f"🛡 管理员回复了你的工单 #{ticket_id}：\n{parts[1][:3000]}",
        )
    except TelegramError:
        pass


# ------------------------------------------------------------------ message handling
async def _judge_photo(
    message: Message,
    context: ContextTypes.DEFAULT_TYPE,
    runtime: Runtime,
    *,
    text: str,
    strict: bool,
    feedback: list[str],
    settings: dict[str, Any],
    now: datetime,
) -> JudgeOutcome:
    photo = message.photo[-1]
    file = await context.bot.get_file(photo.file_id)
    if file.file_size is not None and file.file_size > runtime.env.vision_max_image_bytes:
        raise AIError("图片超过视觉模型大小上限")
    data = await file.download_as_bytearray()
    if len(data) > runtime.env.vision_max_image_bytes:
        raise AIError("图片超过视觉模型大小上限")
    outcome = await runtime.ai.judge_image(
        bytes(data),
        mime_type="image/jpeg",
        caption=text,
        strict=strict,
        feedback=feedback,
        file_unique_id=photo.file_unique_id,
        settings=settings,
        now=now,
    )
    return outcome


async def _execute_actions(
    context: ContextTypes.DEFAULT_TYPE,
    runtime: Runtime,
    *,
    chat_id: int,
    message_id: int | None,
    actor: Actor,
    punishment: str,
    settings: dict[str, Any],
    now: datetime,
) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "delete_ok": 0,
        "delete_error": None,
        "punishment_ok": 0,
        "punishment_error": None,
    }
    bot = context.bot
    if message_id is not None:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=message_id)
            fields["delete_ok"] = 1
        except TelegramError as exc:
            fields["delete_error"] = _error_text(exc)
            logger.warning("delete_message failed chat=%s msg=%s: %s", chat_id, message_id, fields["delete_error"])
    if punishment == "delete_only":
        fields["punishment_ok"] = 1
        return fields
    try:
        if punishment == "ban":
            if actor.id < 0:
                await bot.ban_chat_sender_chat(chat_id=chat_id, sender_chat_id=actor.id)
            else:
                await bot.ban_chat_member(chat_id=chat_id, user_id=actor.id)
        elif punishment == "ban_channel":
            await bot.ban_chat_sender_chat(chat_id=chat_id, sender_chat_id=actor.id)
        elif punishment == "mute":
            until = now + timedelta(minutes=int(settings["mute_minutes"]))
            await bot.restrict_chat_member(
                chat_id=chat_id,
                user_id=actor.id,
                permissions=_muted_permissions(),
                until_date=until,
                use_independent_chat_permissions=True,
            )
        elif punishment == "decline_join":
            await bot.decline_chat_join_request(chat_id=chat_id, user_id=actor.id)
        else:
            raise TelegramError(f"未知处罚类型: {punishment}")
        fields["punishment_ok"] = 1
    except TelegramError as exc:
        fields["punishment_error"] = _error_text(exc)
        logger.warning("punishment %s failed chat=%s actor=%s: %s", punishment, chat_id, actor.id, fields["punishment_error"])
    return fields


async def _handle_pool_hit(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    runtime: Runtime,
    *,
    chat: Chat,
    message: Message | None,
    actor: Actor,
    hit: dict[str, Any],
    text: str,
    settings: dict[str, Any],
    now: datetime,
    source: str,
) -> None:
    punishment: str
    if source == "account_pool_join_request":
        punishment = "decline_join"
    elif actor.type == "channel":
        punishment = "ban_channel"
    elif int(hit["strikes"]) >= int(settings["ban_after_strikes"]):
        punishment = "ban"
    else:
        punishment = "mute"
    reason = f"账号池命中（{hit['strikes']} 次广告记录）：{truncate(str(hit.get('last_reason') or '历史广告样本'), 160)}"
    log_data: dict[str, Any] = {
        "created_at": to_iso(now),
        "chat_id": int(chat.id),
        "chat_title": chat.title,
        "message_id": int(message.message_id) if message is not None else None,
        "user_id": actor.id,
        "username": actor.username,
        "display_name": actor.display_name,
        "actor_type": actor.type,
        "sender_chat_id": actor.id if actor.type == "channel" else None,
        "sender_chat_title": actor.display_name if actor.type == "channel" else None,
        "forward_origin": _describe_forward(message) if message is not None else None,
        "source": source,
        "original_text": text or "",
        "normalized_text": normalize_text(text),
        "is_ad": 1,
        "score": None,
        "threshold": float(settings["threshold"]),
        "category": hit.get("last_category") or "other",
        "reason": reason,
        "model": None,
        "cached": 0,
        "prefilter_reason": "账号池命中",
        "media_type": "photo" if message is not None and message.photo else None,
        "media_file_id": message.photo[-1].file_id if message is not None and message.photo else None,
        "media_file_unique_id": message.photo[-1].file_unique_id if message is not None and message.photo else None,
        "punishment": punishment,
        "strike_applied": 0,
    }
    log_id = runtime.repo.create_log(log_data)
    fields = await _execute_actions(
        context, runtime, chat_id=int(chat.id),
        message_id=int(message.message_id) if message is not None else None,
        actor=actor, punishment=punishment, settings=settings, now=now,
    )
    runtime.repo.update_log(log_id, **fields)
    local_day = day_key(now, runtime.tz)
    runtime.repo.bump_metric(local_day, int(chat.id), "ads_detected")
    runtime.repo.bump_metric(local_day, int(chat.id), "pool_restricted")
    if fields["delete_ok"]:
        runtime.repo.bump_metric(local_day, int(chat.id), "deleted")
    if fields["punishment_ok"]:
        if punishment == "mute":
            runtime.repo.bump_metric(local_day, int(chat.id), "muted")
        elif punishment in {"ban", "ban_channel"}:
            runtime.repo.bump_metric(local_day, int(chat.id), "banned")
    await _alert_moderation_result(
        context, runtime, chat=chat, actor=actor, settings=settings, log_id=log_id,
        reason=reason, punishment=punishment, fields=fields,
        category=hit.get("last_category") or "other", now=now,
    )


async def _handle_detection(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    runtime: Runtime,
    *,
    chat: Chat,
    message: Message,
    actor: Actor,
    actor_sender_chat_id: int | None,
    actor_sender_chat_title: str | None,
    text: str,
    normalized_text: str,
    strict: bool,
    prefilter: PrefilterResult,
    outcome: JudgeOutcome,
    source: str,
    model: str,
    settings: dict[str, Any],
    now: datetime,
) -> None:
    result = outcome.result
    punishment: str
    log_data: dict[str, Any] = {
        "created_at": to_iso(now),
        "chat_id": int(chat.id),
        "chat_title": chat.title,
        "message_id": int(message.message_id),
        "user_id": actor.id,
        "username": actor.username,
        "display_name": actor.display_name,
        "actor_type": actor.type,
        "sender_chat_id": actor_sender_chat_id,
        "sender_chat_title": actor_sender_chat_title,
        "forward_origin": _describe_forward(message),
        "source": source,
        "original_text": text or "",
        "normalized_text": normalized_text,
        "is_ad": 1 if result.is_ad else 0,
        "score": float(result.score),
        "threshold": float(settings["threshold"]),
        "category": result.category,
        "reason": result.reason,
        "model": model,
        "cached": 1 if outcome.cached else 0,
        "prefilter_reason": "；".join(prefilter.reasons)[:500],
        "media_type": "photo" if message.photo else None,
        "media_file_id": message.photo[-1].file_id if message.photo else None,
        "media_file_unique_id": message.photo[-1].file_unique_id if message.photo else None,
        "punishment": "delete_only",
        "strike_applied": 0,
    }
    log_id = runtime.repo.create_log(log_data)
    strike_info = runtime.repo.apply_strike_and_pool(
        log_id=log_id,
        chat_id=int(chat.id),
        chat_title=chat.title,
        user_id=actor.id,
        username=actor.username,
        display_name=actor.display_name,
        category=result.category,
        reason=result.reason,
        text=text,
        score=float(result.score),
        pool_ttl_days=int(settings["pool_ttl_days"]),
        now=now,
    )
    runtime.repo.update_log(log_id, strike_applied=1)
    if actor.type == "channel":
        punishment = "ban_channel"
    else:
        strikes = strike_info["member_strikes"]
        if strikes >= int(settings["ban_after_strikes"]):
            punishment = "ban"
        elif strikes >= int(settings["mute_after_strikes"]):
            punishment = "mute"
        else:
            punishment = "delete_only"
    runtime.repo.update_log(log_id, punishment=punishment)
    fields = await _execute_actions(
        context, runtime, chat_id=int(chat.id), message_id=int(message.message_id),
        actor=actor, punishment=punishment, settings=settings, now=now,
    )
    runtime.repo.update_log(log_id, **fields)
    local_day = day_key(now, runtime.tz)
    runtime.repo.bump_metric(local_day, int(chat.id), "ads_detected")
    if fields["delete_ok"]:
        runtime.repo.bump_metric(local_day, int(chat.id), "deleted")
    if fields["punishment_ok"]:
        if punishment == "mute":
            runtime.repo.bump_metric(local_day, int(chat.id), "muted")
        elif punishment in {"ban", "ban_channel"}:
            runtime.repo.bump_metric(local_day, int(chat.id), "banned")
    await _alert_moderation_result(
        context, runtime, chat=chat, actor=actor, settings=settings, log_id=log_id,
        reason=result.reason, punishment=punishment, fields=fields, score=float(result.score),
        category=result.category, now=now,
    )


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    if message is None or chat is None or chat.type not in ALLOWED_GROUP_TYPES:
        return
    if message.is_automatic_forward:
        return
    text = message.text or message.caption or ""
    photo = message.photo[-1] if message.photo else None
    if not text.strip() and photo is None:
        return
    if message.sender_chat is not None and message.sender_chat.id == chat.id:
        return  # anonymous group admin
    if message.message_id <= 0:
        return
    runtime = _runtime(context)
    settings = runtime.repo.get_settings(chat_id=int(chat.id))
    now = utcnow()
    actor_result = _actor_from_message(message)
    if actor_result is None:
        return
    actor, sender_chat_id, sender_chat_title = actor_result
    if actor.type == "user":
        # A message sent on behalf of a channel carries a fake bot sender user
        # (Channel_Bot) for backward compatibility. Those messages must reach
        # moderation; only real bot senders are skipped.
        if message.from_user is not None and message.from_user.is_bot:
            return
        admin = await _admin_status(context.bot, runtime, int(chat.id), actor.id)
        if admin is not False:
            return  # admins and unconfirmed admin statuses are exempt / skipped safely

    # Only one concurrent handler may moderate a given message. Edits arriving
    # while the original AI call is in flight must not create a second strike.
    claim_token = runtime.repo.claim_message(int(chat.id), int(message.message_id), now=now)
    if claim_token is None:
        return
    try:
        if runtime.repo.active_log_for_message(int(chat.id), int(message.message_id)):
            return
        is_edit = message.edit_date is not None
        source = "channel" if actor.type == "channel" else ("forward" if message.forward_origin else "user")
        member = runtime.repo.register_message(
            chat_id=int(chat.id),
            chat_title=chat.title,
            chat_username=chat.username,
            user_id=actor.id,
            username=actor.username,
            display_name=actor.display_name,
            now=now,
            count_message=not is_edit,
        )
        local_day = day_key(now, runtime.tz)
        if not is_edit:
            runtime.repo.bump_metric(local_day, int(chat.id), "total_messages")
        if runtime.repo.is_whitelisted(int(chat.id), actor.id, now):
            return
        strict = _is_new_member(member, settings, now)
        force = source in FORWARD_SOURCES
        prefilter = evaluate_prefilter(
            text,
            strict=strict,
            force=force,
            enabled=bool(settings.get("prefilter_enabled", True)),
            custom_rules=runtime.repo.list_custom_rules(int(chat.id), only_enabled=True),
        )
        pool_hit = runtime.repo.pool_hit(actor.id, now)
        if pool_hit is not None:
            await _handle_pool_hit(
                update, context, runtime, chat=chat, message=message, actor=actor,
                hit=pool_hit, text=text, settings=settings, now=now, source="account_pool",
            )
            return

        image_mode = str(settings.get("image_scan_mode", "suspicious"))
        vision_configured = _vision_available(runtime, settings)
        if photo is not None and image_mode != "off" and not vision_configured and not runtime.warned_no_vision:
            runtime.warned_no_vision = True
            logger.info("image scanning is enabled but no vision route is configured; image checks skipped")
        photo_scan = bool(
            photo is not None
            and vision_configured
            and settings.get("ai_enabled", True)
            and (image_mode == "all" or (image_mode == "suspicious" and (strict or force or prefilter.suspicious)))
        )
        if not prefilter.suspicious and not photo_scan:
            runtime.repo.bump_metric(local_day, int(chat.id), "prefilter_skipped")
            return
        feedback = runtime.repo.recent_feedback(int(chat.id))
        image_checked = False
        chosen: JudgeOutcome | None = None
        chosen_source = ""
        chosen_model = ""

        if photo_scan:
            try:
                image_outcome = await _judge_photo(
                    message, context, runtime, text=text, strict=strict,
                    feedback=feedback, settings=settings, now=now,
                )
            except (AIError, TelegramError) as exc:
                logger.warning("vision judge failed: %s", _error_text(exc))
                runtime.repo.bump_metric(local_day, int(chat.id), "ai_failures")
                _alert_ai_failure(
                    context, runtime, chat_id=int(chat.id), settings=settings,
                    kind="vision", exc=exc,
                )
            else:
                image_checked = True
                runtime.repo.bump_metric(
                    local_day, int(chat.id), "cache_hits" if image_outcome.cached else "model_calls"
                )
                if image_outcome.result.is_ad and image_outcome.result.score >= float(settings["threshold"]):
                    chosen = image_outcome
                    chosen_source = "image"
                    chosen_model = image_outcome.model or ""

        if (
            chosen is None
            and prefilter.suspicious
            and text.strip()
            and settings.get("ai_enabled", True)
        ):
            normalized = normalize_text(text)
            try:
                text_outcome = await runtime.ai.judge_text(
                    normalized, strict=strict, feedback=feedback, settings=settings, now=now
                )
            except AIError as exc:
                logger.warning("text judge failed: %s", _error_text(exc))
                runtime.repo.bump_metric(local_day, int(chat.id), "ai_failures")
                _alert_ai_failure(
                    context, runtime, chat_id=int(chat.id), settings=settings,
                    kind="text", exc=exc,
                )
            else:
                runtime.repo.bump_metric(
                    local_day, int(chat.id), "cache_hits" if text_outcome.cached else "model_calls"
                )
                if text_outcome.result.is_ad and text_outcome.result.score >= float(settings["threshold"]):
                    chosen = text_outcome
                    chosen_source = "text+image" if image_checked else "text"
                    chosen_model = text_outcome.model or ""

        if chosen is None:
            return
        await _handle_detection(
            update, context, runtime, chat=chat, message=message, actor=actor,
            actor_sender_chat_id=sender_chat_id, actor_sender_chat_title=sender_chat_title,
            text=text, normalized_text=normalize_text(text), strict=strict,
            prefilter=prefilter, outcome=chosen, source=chosen_source,
            model=chosen_model, settings=settings, now=now,
        )
    finally:
        try:
            runtime.repo.release_message_claim(int(chat.id), int(message.message_id), claim_token)
        except Exception:
            logger.exception("failed to release message claim chat=%s message=%s", chat.id, message.message_id)


# ------------------------------------------------------------------- joins & profiles
async def on_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    change = update.chat_member
    if change is None:
        return
    chat = change.chat
    if chat.type not in ALLOWED_GROUP_TYPES:
        return
    old_status = change.old_chat_member.status
    new_status = change.new_chat_member.status
    if old_status not in {"left", "kicked"} or new_status not in {"member", "restricted"}:
        return
    user = change.new_chat_member.user
    if user.is_bot:
        return
    runtime = _runtime(context)
    settings = runtime.repo.get_settings(chat_id=int(chat.id))
    now = utcnow()
    runtime.repo.record_member_join(
        chat_id=int(chat.id), chat_title=chat.title, chat_username=chat.username,
        user_id=int(user.id), username=user.username, display_name=_display_user(user),
        joined_at=change.date or now,
    )
    if runtime.repo.is_whitelisted(int(chat.id), int(user.id), now):
        return
    admin = await _admin_status(context.bot, runtime, int(chat.id), int(user.id), force=True)
    if admin is not False:
        return
    pool_hit = runtime.repo.pool_hit(int(user.id), now)
    if pool_hit is None:
        return
    actor = Actor(id=int(user.id), type="user", username=user.username, display_name=_display_user(user))
    await _handle_pool_hit(
        update, context, runtime, chat=chat, message=None, actor=actor,
        hit=pool_hit, text="", settings=settings, now=now, source="account_pool_join",
    )


async def _handle_join_profile_detection(
    context: ContextTypes.DEFAULT_TYPE,
    runtime: Runtime,
    *,
    chat: Chat,
    user: User,
    source: str,
    text: str,
    media_file_id: str | None,
    outcome: JudgeOutcome,
    model: str,
    settings: dict[str, Any],
    now: datetime,
) -> None:
    result = outcome.result
    actor = Actor(id=int(user.id), type="user", username=user.username, display_name=_display_user(user))
    log_id = runtime.repo.create_log(
        {
            "created_at": to_iso(now),
            "chat_id": int(chat.id),
            "chat_title": chat.title,
            "message_id": None,
            "user_id": actor.id,
            "username": actor.username,
            "display_name": actor.display_name,
            "actor_type": "user",
            "source": source,
            "original_text": text or "",
            "normalized_text": normalize_text(text),
            "is_ad": 1,
            "score": float(result.score),
            "threshold": float(settings["threshold"]),
            "category": result.category,
            "reason": result.reason,
            "model": model,
            "cached": 1 if outcome.cached else 0,
            "prefilter_reason": "入群申请资料检查",
            "media_type": "profile_avatar" if source == "profile_avatar" else None,
            "media_file_id": media_file_id,
            "punishment": "decline_join",
            "strike_applied": 0,
        }
    )
    fields = await _execute_actions(
        context, runtime, chat_id=int(chat.id), message_id=None, actor=actor,
        punishment="decline_join", settings=settings, now=now,
    )
    runtime.repo.update_log(log_id, **fields)
    runtime.repo.record_pool_sample(
        log_id=log_id, user_id=actor.id, username=actor.username, display_name=actor.display_name,
        category=result.category, reason=result.reason, text=text, score=float(result.score),
        pool_ttl_days=int(settings["pool_ttl_days"]), chat_id=int(chat.id), chat_title=chat.title, now=now,
    )
    local_day = day_key(now, runtime.tz)
    runtime.repo.bump_metric(local_day, int(chat.id), "ads_detected")
    await _alert_moderation_result(
        context, runtime, chat=chat, actor=actor, settings=settings, log_id=log_id,
        reason=result.reason, punishment="decline_join", fields=fields,
        score=float(result.score), category=result.category, now=now, join_profile=True,
    )


async def on_join_request(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    request = update.chat_join_request
    if request is None:
        return
    chat = request.chat
    if chat.type not in ALLOWED_GROUP_TYPES:
        return
    user = request.user
    if user.is_bot:
        return
    runtime = _runtime(context)
    settings = runtime.repo.get_settings(chat_id=int(chat.id))
    now = utcnow()
    runtime.repo.register_group(int(chat.id), chat.title, chat.username, now=now)
    if runtime.repo.is_whitelisted(int(chat.id), int(user.id), now):
        return
    bio = request.bio or ""
    actor = Actor(id=int(user.id), type="user", username=user.username, display_name=_display_user(user))
    pool_hit = runtime.repo.pool_hit(int(user.id), now)
    if pool_hit is not None:
        await _handle_pool_hit(
            update, context, runtime, chat=chat, message=None, actor=actor,
            hit=pool_hit, text=bio, settings=settings, now=now, source="account_pool_join_request",
        )
        return
    if not settings.get("profile_check_enabled", True) or not settings.get("ai_enabled", True):
        return
    feedback = runtime.repo.recent_feedback(int(chat.id))
    local_day = day_key(now, runtime.tz)
    if bio.strip():
        prefilter = evaluate_prefilter(
            bio,
            strict=True,
            force=False,
            enabled=bool(settings.get("prefilter_enabled", True)),
            custom_rules=runtime.repo.list_custom_rules(int(chat.id), only_enabled=True),
        )
        if prefilter.suspicious:
            try:
                outcome = await runtime.ai.judge_text(
                    normalize_text(bio), strict=True, feedback=feedback, settings=settings, now=now
                )
            except AIError as exc:
                logger.warning("join request bio judge failed: %s", _error_text(exc))
                runtime.repo.bump_metric(local_day, int(chat.id), "ai_failures")
                _alert_ai_failure(
                    context, runtime, chat_id=int(chat.id), settings=settings,
                    kind="text", exc=exc,
                )
            else:
                runtime.repo.bump_metric(
                    local_day, int(chat.id), "cache_hits" if outcome.cached else "model_calls"
                )
                if outcome.result.is_ad and outcome.result.score >= float(settings["threshold"]):
                    await _handle_join_profile_detection(
                        context, runtime, chat=chat, user=user, source="profile_bio", text=bio,
                        media_file_id=None, outcome=outcome, model=outcome.model or "",
                        settings=settings, now=now,
                    )
                    return
    if (
        settings.get("image_scan_mode", "suspicious") != "off"
        and _vision_available(runtime, settings)
    ):
        try:
            photos = await context.bot.get_user_profile_photos(user.id, limit=1)
        except TelegramError as exc:
            logger.info("profile photos unavailable: %s", truncate(str(exc), 150))
            photos = None
        if photos is not None and photos.total_count > 0 and photos.photos:
            largest = photos.photos[0][-1]
            try:
                file = await context.bot.get_file(largest.file_id)
                if file.file_size is not None and file.file_size > runtime.env.vision_max_image_bytes:
                    raise AIError("头像超过视觉模型大小上限")
                data = await file.download_as_bytearray()
                if len(data) > runtime.env.vision_max_image_bytes:
                    raise AIError("头像超过视觉模型大小上限")
                outcome = await runtime.ai.judge_image(
                    bytes(data), mime_type="image/jpeg", caption=bio,
                    strict=True, feedback=feedback, file_unique_id=largest.file_unique_id,
                    settings=settings, now=now,
                )
            except (AIError, TelegramError) as exc:
                logger.warning("profile avatar judge failed: %s", _error_text(exc))
                runtime.repo.bump_metric(local_day, int(chat.id), "ai_failures")
                _alert_ai_failure(
                    context, runtime, chat_id=int(chat.id), settings=settings,
                    kind="vision", exc=exc,
                )
            else:
                runtime.repo.bump_metric(
                    local_day, int(chat.id), "cache_hits" if outcome.cached else "model_calls"
                )
                if outcome.result.is_ad and outcome.result.score >= float(settings["threshold"]):
                    await _handle_join_profile_detection(
                        context, runtime, chat=chat, user=user, source="profile_avatar",
                        text=f"[头像广告] {bio}".strip(), media_file_id=largest.file_id,
                        outcome=outcome, model=outcome.model or "", settings=settings, now=now,
                    )


# --------------------------------------------------------------------- runtime wiring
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


def main() -> None:
    env = EnvConfig.from_env()
    logging.basicConfig(
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        level=getattr(logging, env.log_level, logging.INFO),
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    env.validate_for_bot()
    repo = Database(env.database_path, defaults=env.defaults)
    runtime = Runtime(env=env, repo=repo, ai=AIJudge(env, repo), tz=load_tz(env.timezone))
    try:
        removed = runtime.repo.cleanup_expired()
        logger.info("startup cleanup: %s", removed)
    except Exception:
        logger.exception("startup cleanup failed")
    application = build_application(env, runtime)
    logger.info("starting adguard bot (model=%s, vision=%s)", env.ai_model, env.vision_model or "disabled")
    if env.alert_chat_ids:
        try:
            from .webui import create_app
            import uvicorn
            import asyncio
            async def run_services() -> None:
                await application.initialize()
                await application.start()
                await application.updater.start_polling(allowed_updates=Update.ALL_TYPES)
                webui = create_app(env)
                webui.state.repo = runtime.repo
                webui.state.notify_bot = application.bot
                config = uvicorn.Config(webui, host=env.webui_host, port=env.webui_port, log_level=env.log_level.lower())
                server = uvicorn.Server(config)
                await server.serve()
                await application.updater.stop()
                await application.stop()
                await application.shutdown()
            asyncio.run(run_services())
            return
        except (ImportError, OSError, RuntimeError):
            logger.exception("integrated WebUI unavailable; keeping Telegram polling")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
