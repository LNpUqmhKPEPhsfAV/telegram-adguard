"""Staff notifications for tickets, sent through Telegram and recorded in audit."""

from __future__ import annotations

import logging
from typing import Any

from telegram.error import TelegramError

from .repository import Database
from .tickets import ticket_quality_text
from .utils import to_iso, utcnow

logger = logging.getLogger(__name__)


async def alert_ticket(
    bot: Any, repo: Database, *, ticket_id: int, settings: dict[str, Any],
    alert_chat_ids: list[int] | tuple[int, ...], ai_quality: str = "",
) -> int:
    """Notify configured recipients once; never echo private staff notes."""
    if not alert_chat_ids or not repo.notify_staff_for_ticket(
        ticket_id, settings=settings, ai_quality=ai_quality,
    ):
        return 0
    ticket = repo.get_ticket(ticket_id)
    if ticket is None:
        return 0
    from .tickets import TICKET_CATEGORY_LABELS
    text = (
        f"🎫 新工单 #{ticket_id} · {TICKET_CATEGORY_LABELS.get(str(ticket.get('category') or ''), '其他')}\n"
        f"主题：{str(ticket.get('subject') or '')[:180]}\n"
        f"提交人：{ticket.get('display_name') or ticket.get('username') or ticket.get('user_id')}\n"
    )
    if ai_quality or ticket.get("ai_quality"):
        text += f"AI 初筛：{ticket_quality_text(dict(ticket, ai_quality=ai_quality or ticket.get('ai_quality')))}（仅供参考）\n"
    sent = 0
    for recipient in dict.fromkeys(int(x) for x in alert_chat_ids):
        try:
            await bot.send_message(chat_id=recipient, text=text)
            sent += 1
        except TelegramError as exc:
            logger.warning("ticket #%s notification to %s failed: %s", ticket_id, recipient, exc)
    return sent
