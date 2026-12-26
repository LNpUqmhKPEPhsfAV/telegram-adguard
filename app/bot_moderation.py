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

FORWARD_SOURCES = {"channel", "forward"}
MODEL_SOURCES = {"text", "image", "text+image", "profile_bio", "profile_avatar"}


from .bot_runtime import (
    ALLOWED_GROUP_TYPES,
    Actor,
    Runtime,
    _actor_from_message,
    _admin_status,
    _alert_ai_failure,
    _alert_moderation_result,
    _describe_forward,
    _display_user,
    _error_text,
    _is_new_member,
    _muted_permissions,
    _runtime,
    _safe_reply,
    _vision_available,
)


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
