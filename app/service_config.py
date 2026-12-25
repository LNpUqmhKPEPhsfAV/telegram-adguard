from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any

from .config import EnvConfig, is_placeholder_secret
from .crypto import decrypt_secret
from .repository import Database

logger = logging.getLogger(__name__)


def load_effective_env(base_env: EnvConfig, repo: Database) -> EnvConfig:
    """Overlay WebUI-saved connection settings on the environment.

    The base environment is kept intact so clearing a WebUI field can fall back
    to it. A saved value that cannot be decrypted (for example after changing
    WEBUI_SECRET_KEY) is skipped and the environment value stays effective.
    """
    row = repo.get_service_config()
    updates: dict[str, Any] = {}
    for encrypted_field, config_field, label in (
        ("bot_token_enc", "bot_token", "BOT_TOKEN"),
        ("ai_api_key_enc", "ai_api_key", "AI_API_KEY"),
    ):
        ciphertext = str(row.get(encrypted_field) or "")
        if not ciphertext:
            continue
        try:
            saved = decrypt_secret(ciphertext, base_env.webui_secret_key)
        except ValueError:
            logger.warning("WebUI 已保存的 %s 无法解密；暂用环境变量回退", label)
            continue
        if saved and not is_placeholder_secret(saved):
            updates[config_field] = saved

    new_ai_key = updates.get("ai_api_key", "")
    if new_ai_key:
        # AI_VISION_* normally falls back to the text-model values. Follow the
        # WebUI key unless the deployment explicitly supplied a separate one.
        if (
            not base_env.vision_api_key
            or base_env.vision_api_key == base_env.ai_api_key
            or is_placeholder_secret(base_env.vision_api_key)
        ):
            updates["vision_api_key"] = new_ai_key

    ai_base_url = str(row.get("ai_base_url") or "").strip().rstrip("/")
    if ai_base_url:
        updates["ai_base_url"] = ai_base_url
        if base_env.vision_base_url == base_env.ai_base_url:
            updates["vision_base_url"] = ai_base_url
    ai_model = str(row.get("ai_model") or "").strip()
    if ai_model:
        updates["ai_model"] = ai_model

    return replace(base_env, **updates) if updates else base_env


def connection_state(env: EnvConfig, saved: dict[str, Any]) -> dict[str, str]:
    """Describing labels for the WebUI (never include a token or key itself)."""
    def uses_saved(encrypted_field: str, config_field: str) -> bool:
        ciphertext = str(saved.get(encrypted_field) or "")
        if not ciphertext:
            return False
        try:
            value = decrypt_secret(ciphertext, env.webui_secret_key)
        except ValueError:
            return False
        return bool(value and value == getattr(env, config_field))

    def source(encrypted_field: str, config_field: str, configured: bool) -> str:
        if uses_saved(encrypted_field, config_field):
            return "webui"
        return "env" if configured else "missing"

    def hint(encrypted_field: str, config_field: str, configured: bool) -> str:
        if uses_saved(encrypted_field, config_field):
            return str(saved.get(f"{encrypted_field.removesuffix('_enc')}_hint") or "已保存")
        if configured:
            value = str(getattr(env, config_field))
            return f"…{value[-4:]}" if len(value) > 4 else "••••"
        return ""

    return {
        "bot_source": source("bot_token_enc", "bot_token", env.bot_configured),
        "bot_hint": hint("bot_token_enc", "bot_token", env.bot_configured),
        "ai_source": source("ai_api_key_enc", "ai_api_key", env.ai_configured),
        "ai_hint": hint("ai_api_key_enc", "ai_api_key", env.ai_configured),
    }
