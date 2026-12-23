from __future__ import annotations

import logging
from typing import Any

import httpx
from telegram import ChatPermissions

logger = logging.getLogger(__name__)


class TelegramAPIError(RuntimeError):
    pass


def _lift_permissions() -> dict[str, Any]:
    permissions = ChatPermissions.all_permissions().to_dict()
    return {key: value for key, value in permissions.items() if value is not None}


def build_restore_text(log: dict[str, Any]) -> tuple[str, bool]:
    """Return (text, was_truncated_for_caption)."""
    display = log.get("display_name") or log.get("username") or str(log.get("user_id"))
    if log.get("actor_type") == "channel":
        origin = f"原发送者：频道「{display}」（ID: {log.get('user_id')}）"
    else:
        origin = f"原发送者：{display}（ID: {log.get('user_id')}）"
    prefix = f"♻️ 误杀恢复\n{origin}\n\n"
    body = log.get("original_text") or ""
    combined = prefix + body
    if log.get("media_file_id"):
        limit = 1024
        if len(combined) > limit:
            return combined[: limit - 1] + "…", True
        return combined, False
    if len(combined) > 4096:
        return combined[:4095] + "…", True
    return combined, False


class TelegramAPI:
    """Small raw Bot API client used by the shared restore/release actions (bot and WebUI)."""

    def __init__(self, bot_token: str, *, client: httpx.AsyncClient | None = None, timeout: float = 20.0) -> None:
        self._base_url = f"https://api.telegram.org/bot{bot_token}"
        self._client = client
        self._timeout = timeout

    async def call(self, method: str, payload: dict[str, Any] | None = None) -> Any:
        if self._client is not None:
            return await self._call(self._client, method, payload or {})
        async with httpx.AsyncClient() as client:
            return await self._call(client, method, payload or {})

    async def _call(self, client: httpx.AsyncClient, method: str, payload: dict[str, Any]) -> Any:
        try:
            response = await client.post(
                f"{self._base_url}/{method}", json=payload, timeout=self._timeout
            )
        except httpx.TimeoutException as exc:
            raise TelegramAPIError(f"Telegram API 超时 ({method})") from exc
        except httpx.HTTPError as exc:
            raise TelegramAPIError(f"Telegram API 网络错误 ({method}): {type(exc).__name__}") from exc
        try:
            data = response.json()
        except ValueError as exc:
            raise TelegramAPIError(f"Telegram API 响应无法解析 ({method}, HTTP {response.status_code})") from exc
        if not isinstance(data, dict) or not data.get("ok"):
            description = data.get("description") if isinstance(data, dict) else "unknown error"
            raise TelegramAPIError(f"Telegram API {method} 失败: {description}")
        return data.get("result")

    async def send_restored_message(self, log: dict[str, Any]) -> int:
        text, truncated = build_restore_text(log)
        if log.get("media_file_id"):
            try:
                result = await self.call(
                    "sendPhoto",
                    {"chat_id": log["chat_id"], "photo": log["media_file_id"], "caption": text},
                )
                if isinstance(result, dict) and result.get("message_id"):
                    return int(result["message_id"])
            except TelegramAPIError as exc:
                logger.warning("sendPhoto restore failed, falling back to text: %s", exc)
                fallback = text + ("\n（原图片已失效，仅恢复文字）" if not truncated else "")
                result = await self.call("sendMessage", {"chat_id": log["chat_id"], "text": fallback[:4096]})
                if isinstance(result, dict) and result.get("message_id"):
                    return int(result["message_id"])
                raise TelegramAPIError("恢复消息后未获得 message_id")
        result = await self.call("sendMessage", {"chat_id": log["chat_id"], "text": text})
        if not isinstance(result, dict) or not result.get("message_id"):
            raise TelegramAPIError("恢复消息后未获得 message_id")
        return int(result["message_id"])

    async def lift_punishment(self, *, chat_id: int, user_id: int, punishment: str) -> None:
        if punishment == "mute":
            await self.call(
                "restrictChatMember",
                {
                    "chat_id": chat_id,
                    "user_id": user_id,
                    "permissions": _lift_permissions(),
                    "use_independent_chat_permissions": True,
                },
            )
        elif punishment == "ban":
            if user_id < 0:
                await self.call(
                    "unbanChatSenderChat", {"chat_id": chat_id, "sender_chat_id": user_id}
                )
            else:
                await self.call(
                    "unbanChatMember",
                    {"chat_id": chat_id, "user_id": user_id, "only_if_banned": True},
                )
        elif punishment == "ban_channel":
            await self.call(
                "unbanChatSenderChat", {"chat_id": chat_id, "sender_chat_id": user_id}
            )

    async def release_in_chat(self, *, chat_id: int, user_id: int) -> list[str]:
        """Remove a ban and lift media/chat restrictions. Returns non-benign warnings."""
        warnings: list[str] = []
        if user_id < 0:
            try:
                await self.call(
                    "unbanChatSenderChat", {"chat_id": chat_id, "sender_chat_id": user_id}
                )
            except TelegramAPIError as exc:
                warnings.append(f"{chat_id}: {exc}")
            return warnings
        for method, payload in (
            ("unbanChatMember", {"chat_id": chat_id, "user_id": user_id, "only_if_banned": True}),
            (
                "restrictChatMember",
                {
                    "chat_id": chat_id,
                    "user_id": user_id,
                    "permissions": _lift_permissions(),
                    "use_independent_chat_permissions": True,
                },
            ),
        ):
            try:
                await self.call(method, payload)
            except TelegramAPIError as exc:
                benign = ("USER_NOT_PARTICIPANT", "PARTICIPANT_ID_INVALID", "USER_NOT_FOUND")
                if not any(token in str(exc) for token in benign):
                    warnings.append(f"{chat_id}: {exc}")
        return warnings
