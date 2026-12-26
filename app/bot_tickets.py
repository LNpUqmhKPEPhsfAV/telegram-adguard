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


from .bot_admin import _command_tail
from .bot_runtime import ALLOWED_GROUP_TYPES, _admin_status, _display_user, _runtime, _safe_reply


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
