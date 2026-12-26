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

PANEL_TOGGLES = (
    ("ai_enabled", "AI 审核"),
    ("prefilter_enabled", "本地预过滤"),
    ("profile_check_enabled", "资料检查"),
)
IMAGE_MODE_LABELS = {"off": "关闭", "suspicious": "仅可疑", "all": "全部"}


from .bot_runtime import (
    ALLOWED_GROUP_TYPES,
    Runtime,
    _actor_label,
    _admin_status,
    _display_user,
    _error_text,
    _require_admin,
    _resolve_target,
    _runtime,
    _safe_reply,
    _safe_reply_markup,
)


def _extract_days(tokens: list[str], default_days: int) -> tuple[int, str]:
    if tokens and re.fullmatch(r"\d{1,4}", tokens[0]):
        days = int(tokens[0])
        if 0 <= days <= 3650:
            return days, " ".join(tokens[1:]).strip()
    return default_days, " ".join(tokens).strip()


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
