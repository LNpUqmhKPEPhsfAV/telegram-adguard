from __future__ import annotations

import json
import logging
from typing import Any

from .ai import AIError, AIJudge, TicketQuality
from .repository import Database

logger = logging.getLogger(__name__)

TICKET_CATEGORIES = ("appeal", "false_positive", "whitelist", "bug", "abuse_report", "billing", "other")
TICKET_CATEGORY_LABELS = {
    "appeal": "申诉解封",
    "false_positive": "误杀反馈",
    "whitelist": "白名单申请",
    "bug": "功能异常",
    "abuse_report": "举报",
    "billing": "计费/额度",
    "other": "其他",
}
TICKET_STATUSES = ("open", "in_progress", "resolved", "rejected", "closed")
TICKET_STATUS_LABELS = {
    "open": "待处理",
    "in_progress": "处理中",
    "resolved": "已解决",
    "rejected": "已驳回",
    "closed": "已关闭",
}
TICKET_PRIORITIES = ("low", "normal", "high", "urgent")
TICKET_PRIORITY_LABELS = {"low": "低", "normal": "普通", "high": "高", "urgent": "紧急"}

DELEGATE_PERMISSIONS = ("logs", "restore", "settings", "rules", "whitelist", "stats", "tickets")
PERMISSION_LABELS = {
    "logs": "查看本群拦截日志",
    "restore": "恢复误杀日志",
    "settings": "修改本群设置",
    "rules": "管理本群自定义规则",
    "whitelist": "管理本群白名单",
    "stats": "查看本群统计",
    "tickets": "处理本群工单",
}


def parse_permissions(value: str | list[str] | tuple[str, ...] | None) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        raw = value.strip()
        try:
            decoded = json.loads(raw) if raw.startswith("[") else None
        except (ValueError, TypeError):
            decoded = None
        if isinstance(decoded, list):
            parts = [str(part).strip().lower() for part in decoded]
        else:
            parts = [part.strip().lower() for part in raw.replace("，", ",").split(",")]
    else:
        parts = [str(part).strip().lower() for part in value]
    return sorted({part for part in parts if part in DELEGATE_PERMISSIONS})


async def assess_ticket_with_ai(
    repo: Database, ai: AIJudge, ticket_id: int
) -> TicketQuality | None:
    """Ask the configured text route to review a ticket; never raises AI errors."""
    ticket = repo.get_ticket(ticket_id)
    if ticket is None:
        return None
    settings = repo.get_settings(chat_id=ticket.get("chat_id"))
    try:
        outcome = await ai.assess_ticket(
            subject=str(ticket.get("subject") or ""),
            body=str(ticket.get("body") or ""),
            category=str(ticket.get("category") or "other"),
            settings=settings,
        )
    except AIError as exc:
        logger.warning("ticket #%s AI review failed: %s", ticket_id, exc)
        return None
    except Exception:
        logger.exception("ticket #%s AI review failed unexpectedly", ticket_id)
        return None
    result = outcome.result
    repo.set_ticket_ai_review(
        ticket_id,
        quality=result.quality,
        score=result.score,
        reason=result.reason,
        suggestion=result.suggestion,
        priority=result.priority,
        model=outcome.model or "",
    )
    return result


def ticket_quality_text(ticket: dict[str, Any]) -> str:
    quality = str(ticket.get("ai_quality") or "")
    if not quality:
        return "未研判"
    from .ai import TICKET_QUALITY_LABELS

    return TICKET_QUALITY_LABELS.get(quality, quality)
