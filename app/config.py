from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from .settings_schema import SETTING_BY_KEY, default_settings
from .utils import parse_bool


PLACEHOLDER_MARKERS = (
    "replace_with",
    "replace-with",
    "change_me",
    "change-me",
    "your_bot",
    "your token",
    "你的",
)


def is_placeholder_secret(value: str) -> bool:
    """Return True for an empty value or the examples shipped in .env.example."""
    normalized = value.strip().lower()
    return not normalized or any(marker in normalized for marker in PLACEHOLDER_MARKERS)


def validate_bot_token(value: str) -> str:
    """Validate a token entered in the WebUI and return its trimmed form."""
    token = value.strip()
    if is_placeholder_secret(token):
        raise ValueError("BOT_TOKEN 仍是示例占位符，请填写 BotFather 发放的真实 token")
    prefix, separator, secret = token.partition(":")
    if (
        not separator
        or not prefix.isascii()
        or not prefix.isdigit()
        or not secret
        or not secret.isascii()
        or not all(ch.isalnum() or ch in "_-" for ch in secret)
        or any(ch.isspace() for ch in token)
    ):
        raise ValueError("BOT_TOKEN 格式不正确（应为 123456789:AA...，来自 @BotFather）")
    return token


def validate_ai_api_key(value: str) -> str:
    """Validate an API key entered in the WebUI and return its trimmed form."""
    key = value.strip()
    if is_placeholder_secret(key):
        raise ValueError("AI_API_KEY 仍是示例占位符，请填写模型服务商发放的真实 key")
    if any(ch.isspace() for ch in key):
        raise ValueError("AI_API_KEY 不能包含空格或换行")
    return key


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _env_int(name: str, default: int) -> int:
    raw = _env(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"环境变量 {name} 必须是整数") from exc


def _env_float(name: str, default: float) -> float:
    raw = _env(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"环境变量 {name} 必须是数字") from exc


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name)
    if not raw:
        return default
    try:
        return parse_bool(raw)
    except ValueError as exc:
        raise ValueError(f"环境变量 {name} 必须是 true/false") from exc


def _env_ids(name: str) -> tuple[int, ...]:
    raw = _env(name)
    if not raw:
        return ()
    values: list[int] = []
    for part in raw.replace("，", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            values.append(int(part))
        except ValueError as exc:
            raise ValueError(f"环境变量 {name} 必须是逗号分隔的 Telegram 数字 ID") from exc
    return tuple(dict.fromkeys(values))


@dataclass(frozen=True)
class EnvConfig:
    bot_token: str
    ai_api_key: str
    ai_base_url: str
    ai_model: str
    ai_timeout_seconds: float
    ai_json_mode: bool
    vision_api_key: str
    vision_base_url: str
    vision_model: str
    vision_timeout_seconds: float
    vision_max_image_bytes: int
    database_path: str
    timezone: str
    log_level: str
    webui_username: str
    webui_password: str
    webui_secret_key: str
    webui_session_hours: int
    webui_cookie_secure: bool
    webui_host: str
    webui_port: int
    super_admin_ids: tuple[int, ...]
    alert_chat_ids: tuple[int, ...]
    defaults: dict[str, Any]

    @property
    def vision_configured(self) -> bool:
        return bool(
            self.vision_model and self.vision_base_url
            and self.vision_api_key and not is_placeholder_secret(self.vision_api_key)
        )

    @property
    def bot_configured(self) -> bool:
        try:
            validate_bot_token(self.bot_token)
        except ValueError:
            return False
        return True

    @property
    def ai_configured(self) -> bool:
        return bool(self.ai_api_key and not is_placeholder_secret(self.ai_api_key))

    @classmethod
    def from_env(cls, *, dotenv: bool = True) -> "EnvConfig":
        if dotenv:
            load_dotenv(override=False)
        ai_api_key = _env("AI_API_KEY")
        ai_base_url = _env("AI_BASE_URL", "https://api.deepseek.com").rstrip("/")
        ai_model = _env("AI_MODEL", "deepseek-chat")
        vision_model = _env("AI_VISION_MODEL")
        vision_api_key = _env("AI_VISION_API_KEY") or ai_api_key
        vision_base_url = (_env("AI_VISION_BASE_URL") or ai_base_url).rstrip("/")
        defaults = default_settings()
        for spec in SETTING_BY_KEY.values():
            raw = _env(spec.env)
            if raw == "":
                continue
            try:
                value = spec.coerce(raw)
                spec.validate(value)
            except (ValueError, TypeError) as exc:
                raise ValueError(f"环境变量 {spec.env} 无效: {exc}") from exc
            defaults[spec.key] = value
        if defaults["mute_after_strikes"] > defaults["ban_after_strikes"]:
            raise ValueError("MUTE_AFTER_STRIKES 不能大于 BAN_AFTER_STRIKES")
        return cls(
            bot_token=_env("BOT_TOKEN"),
            ai_api_key=ai_api_key,
            ai_base_url=ai_base_url,
            ai_model=ai_model,
            ai_timeout_seconds=_env_float("AI_TIMEOUT_SECONDS", 25.0),
            ai_json_mode=_env_bool("AI_JSON_MODE", True),
            vision_api_key=vision_api_key,
            vision_base_url=vision_base_url,
            vision_model=vision_model,
            vision_timeout_seconds=_env_float("AI_VISION_TIMEOUT_SECONDS", 45.0),
            vision_max_image_bytes=_env_int("VISION_MAX_IMAGE_BYTES", 5 * 1024 * 1024),
            database_path=_env("DATABASE_PATH", str(Path("data") / "adguard.db")),
            timezone=_env("TIMEZONE", "Asia/Shanghai"),
            log_level=_env("LOG_LEVEL", "INFO").upper(),
            webui_username=_env("WEBUI_USERNAME", "admin"),
            webui_password=_env("WEBUI_PASSWORD"),
            webui_secret_key=_env("WEBUI_SECRET_KEY"),
            webui_session_hours=_env_int("WEBUI_SESSION_HOURS", 12),
            webui_cookie_secure=_env_bool("WEBUI_COOKIE_SECURE", False),
            webui_host=_env("WEBUI_HOST", "127.0.0.1"),
            webui_port=_env_int("WEBUI_PORT", 8080),
            super_admin_ids=_env_ids("SUPER_ADMIN_IDS"),
            alert_chat_ids=_env_ids("ALERT_CHAT_IDS"),
            defaults=defaults,
        )

    def validate_for_bot(self) -> None:
        if not self.bot_token:
            raise ValueError("缺少 BOT_TOKEN")
        validate_bot_token(self.bot_token)
        if not self.ai_base_url.startswith(("http://", "https://")):
            raise ValueError("AI_BASE_URL 必须以 http:// 或 https:// 开头")
        if not self.ai_model:
            raise ValueError("缺少 AI_MODEL")
        if self.vision_model and not self.vision_base_url.startswith(("http://", "https://")):
            raise ValueError("AI_VISION_BASE_URL 必须以 http:// 或 https:// 开头")

    def validate_for_web(self) -> None:
        if not self.webui_username or not self.webui_password:
            raise ValueError("必须配置 WEBUI_USERNAME 和 WEBUI_PASSWORD")
        if not self.webui_secret_key or len(self.webui_secret_key) < 16:
            raise ValueError("WEBUI_SECRET_KEY 至少需要 16 个字符")
        if self.webui_session_hours < 1:
            raise ValueError("WEBUI_SESSION_HOURS 必须大于 0")

    def is_super_admin(self, user_id: int | None) -> bool:
        return user_id is not None and int(user_id) in set(self.super_admin_ids)
