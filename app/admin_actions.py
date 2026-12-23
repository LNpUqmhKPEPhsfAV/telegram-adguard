from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from .config import EnvConfig
from .repository import Database
from .telegram_api import TelegramAPI, TelegramAPIError
from .utils import day_key, load_tz, utcnow

logger = logging.getLogger(__name__)


class AdminActionError(RuntimeError):
    pass


@dataclass
class RestoreOutcome:
    log: dict[str, Any]
    warnings: list[str] = field(default_factory=list)


async def restore_log_entry(
    repo: Database,
    env: EnvConfig,
    log_id: int,
    *,
    actor: str,
    note: str = "",
    telegram: TelegramAPI | None = None,
) -> RestoreOutcome:
    """Repost a wrongly deleted message, lift the penalty, roll back strikes and feed the false-positive bank."""
    log = repo.get_log(log_id)
    if not log:
        raise AdminActionError("拦截记录不存在")
    if log.get("restored_at"):
        raise AdminActionError("这条记录已经恢复过了")
    claim_token = repo.claim_restore(log_id, actor)
    if claim_token is None:
        raise AdminActionError("这条记录正在被其他管理员恢复，请稍后刷新页面重试")
    try:
        tg = telegram or TelegramAPI(env.bot_token)
        warnings: list[str] = []
        restored_message_id: int | None = None
        punishment = log.get("punishment") or "delete_only"

        if punishment != "decline_join" and (log.get("original_text") or log.get("media_file_id")):
            try:
                restored_message_id = await tg.send_restored_message(log)
            except TelegramAPIError as exc:
                raise AdminActionError(f"恢复失败，消息未能重发：{exc}") from exc

        if punishment in {"mute", "ban", "ban_channel"}:
            try:
                await tg.lift_punishment(
                    chat_id=int(log["chat_id"]), user_id=int(log["user_id"]), punishment=punishment
                )
            except TelegramAPIError as exc:
                warnings.append(f"消息已恢复，但解除处罚失败，请使用 /unban：{exc}")

        feedback_text = log.get("original_text") or ""
        updated = repo.mark_restored(
            log_id,
            actor=actor,
            restored_message_id=restored_message_id,
            feedback_text=feedback_text,
            note=note or ("; ".join(warnings))[:300],
        )
        if updated is None:
            raise AdminActionError("这条记录已被其他管理员恢复，请刷新页面后查看")
        try:
            tz = load_tz(env.timezone)
            repo.bump_metric(day_key(utcnow(), tz), int(log["chat_id"]), "restored")
        except Exception:
            logger.exception("failed to bump restore metric")
        return RestoreOutcome(log=updated, warnings=warnings)
    finally:
        try:
            repo.release_restore_claim(log_id, claim_token)
        except Exception:
            logger.exception("failed to release restore claim log_id=%s", log_id)


@dataclass
class ReleaseOutcome:
    warnings: list[str]
    db_result: dict[str, Any]


async def release_account(
    repo: Database,
    env: EnvConfig,
    *,
    user_id: int,
    username: str | None,
    chat_id: int | None,
    actor: str,
    reason: str,
    whitelist_days: int,
    telegram: TelegramAPI | None = None,
) -> ReleaseOutcome:
    """Unban/unrestrict in one chat (chat_id given) or all known groups, clear strikes/pool, optionally whitelist."""
    tg = telegram or TelegramAPI(env.bot_token)
    warnings: list[str] = []
    if chat_id is None:
        targets = [int(group["chat_id"]) for group in repo.list_groups()]
    else:
        targets = [chat_id]
    for target_chat in targets:
        try:
            warnings.extend(await tg.release_in_chat(chat_id=target_chat, user_id=user_id))
        except Exception as exc:  # defensive: DB cleanup must still happen
            logger.exception("release_in_chat failed")
            warnings.append(f"{target_chat}: {exc}")
    db_result = repo.release_user(
        user_id=user_id,
        username=username,
        chat_id=chat_id,
        actor=actor,
        reason=reason,
        whitelist_days=whitelist_days,
    )
    return ReleaseOutcome(warnings=warnings, db_result=db_result)
