from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from telegram import Bot, BotCommand, Chat, ChatPermissions, Message, Update, User
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    ChatJoinRequestHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from .admin_actions import AdminActionError, release_account, restore_log_entry
from .ai import AIError, AIJudge, AIResult, CATEGORY_LABELS, JudgeOutcome
from .config import EnvConfig
from .normalize import normalize_text
from .prefilter import PrefilterResult, evaluate_prefilter
from .repository import Database
from .utils import day_key, load_tz, parse_ts, to_iso, truncate, utcnow

logger = logging.getLogger(__name__)

ADMIN_CACHE_TTL = 300.0
ALLOWED_GROUP_TYPES = {"group", "supergroup"}
FORWARD_SOURCES = {"channel", "forward"}
MODEL_SOURCES = {"text", "image", "text+image", "profile_bio", "profile_avatar"}


@dataclass
class Runtime:
    env: EnvConfig
    repo: Database
    ai: AIJudge
    tz: ZoneInfo
    admin_cache: dict[tuple[int, int], tuple[bool, float]] = field(default_factory=dict)
    warned_no_vision: bool = False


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
    settings = runtime.repo.get_settings()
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
        "/stats — 本群今日与近 7 日统计",
    )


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
) -> tuple[AIResult, bool]:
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
    return outcome.result, outcome.cached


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
    settings = runtime.repo.get_settings()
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
            text, strict=strict, force=force, enabled=bool(settings.get("prefilter_enabled", True))
        )
        pool_hit = runtime.repo.pool_hit(actor.id, now)
        if pool_hit is not None:
            await _handle_pool_hit(
                update, context, runtime, chat=chat, message=message, actor=actor,
                hit=pool_hit, text=text, settings=settings, now=now, source="account_pool",
            )
            return

        image_mode = str(settings.get("image_scan_mode", "suspicious"))
        vision_configured = runtime.env.vision_configured
        if photo is not None and image_mode != "off" and not vision_configured and not runtime.warned_no_vision:
            runtime.warned_no_vision = True
            logger.info("image scanning is enabled but AI_VISION_MODEL is not configured; image checks skipped")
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
                image_result, image_cached = await _judge_photo(
                    message, context, runtime, text=text, strict=strict,
                    feedback=feedback, settings=settings, now=now,
                )
            except (AIError, TelegramError) as exc:
                logger.warning("vision judge failed: %s", _error_text(exc))
                runtime.repo.bump_metric(local_day, int(chat.id), "ai_failures")
            else:
                image_checked = True
                runtime.repo.bump_metric(local_day, int(chat.id), "cache_hits" if image_cached else "model_calls")
                if image_result.is_ad and image_result.score >= float(settings["threshold"]):
                    chosen = JudgeOutcome(image_result, image_cached)
                    chosen_source = "image"
                    chosen_model = runtime.env.vision_model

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
            else:
                runtime.repo.bump_metric(
                    local_day, int(chat.id), "cache_hits" if text_outcome.cached else "model_calls"
                )
                if text_outcome.result.is_ad and text_outcome.result.score >= float(settings["threshold"]):
                    chosen = text_outcome
                    chosen_source = "text+image" if image_checked else "text"
                    chosen_model = runtime.env.ai_model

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
    settings = runtime.repo.get_settings()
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
    settings = runtime.repo.get_settings()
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
            bio, strict=True, force=False, enabled=bool(settings.get("prefilter_enabled", True))
        )
        if prefilter.suspicious:
            try:
                outcome = await runtime.ai.judge_text(
                    normalize_text(bio), strict=True, feedback=feedback, settings=settings, now=now
                )
            except AIError as exc:
                logger.warning("join request bio judge failed: %s", _error_text(exc))
                runtime.repo.bump_metric(local_day, int(chat.id), "ai_failures")
            else:
                runtime.repo.bump_metric(
                    local_day, int(chat.id), "cache_hits" if outcome.cached else "model_calls"
                )
                if outcome.result.is_ad and outcome.result.score >= float(settings["threshold"]):
                    await _handle_join_profile_detection(
                        context, runtime, chat=chat, user=user, source="profile_bio", text=bio,
                        media_file_id=None, outcome=outcome, model=runtime.env.ai_model,
                        settings=settings, now=now,
                    )
                    return
    if (
        settings.get("image_scan_mode", "suspicious") != "off"
        and runtime.env.vision_configured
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
            else:
                runtime.repo.bump_metric(
                    local_day, int(chat.id), "cache_hits" if outcome.cached else "model_calls"
                )
                if outcome.result.is_ad and outcome.result.score >= float(settings["threshold"]):
                    await _handle_join_profile_detection(
                        context, runtime, chat=chat, user=user, source="profile_avatar",
                        text=f"[头像广告] {bio}".strip(), media_file_id=largest.file_id,
                        outcome=outcome, model=runtime.env.vision_model, settings=settings, now=now,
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
                BotCommand("help", "查看管理员命令说明"),
            ]
        )
    except TelegramError as exc:
        logger.warning("set_my_commands failed: %s", truncate(str(exc), 150))


async def _post_shutdown(application: Application) -> None:
    runtime: Runtime | None = application.bot_data.get("runtime")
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
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
