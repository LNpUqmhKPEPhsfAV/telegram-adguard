"""Shared constants and pure helpers for WebUI pages and route modules."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from .ai import TICKET_QUALITY_LABELS

PUNISHMENT_LABELS = {
    "delete_only": "仅删除",
    "mute": "禁言",
    "ban": "封禁",
    "ban_channel": "封禁频道",
    "decline_join": "拒绝入群",
}
PUNISHMENT_TONES = {
    "delete_only": "neutral",
    "mute": "warn",
    "ban": "danger",
    "ban_channel": "danger",
    "decline_join": "warn",
}
SOURCE_LABELS = {
    "text": "文本",
    "image": "图片",
    "text+image": "文本+图片",
    "profile_bio": "入群简介",
    "profile_avatar": "入群头像",
    "account_pool": "账号池",
    "account_pool_join": "账号池·入群",
    "account_pool_join_request": "账号池·入群申请",
}
SOURCE_TONES = {
    "text": "neutral",
    "image": "neutral",
    "text+image": "neutral",
    "profile_bio": "info",
    "profile_avatar": "info",
    "account_pool": "warn",
    "account_pool_join": "warn",
    "account_pool_join_request": "warn",
}
IMAGE_MODE_LABELS = {"off": "关闭", "suspicious": "仅可疑图片", "all": "所有图片"}
ROLE_LABELS = {"super_admin": "超级管理员", "group_admin": "群管理员", "user": "普通用户"}
RESTORED_OPTIONS = [("", "全部状态"), ("no", "未恢复"), ("yes", "已恢复")]
QUALITY_OPTIONS = [("", "全部初筛"), ("unreviewed", "未研判")] + [
    (key, label) for key, label in TICKET_QUALITY_LABELS.items()
]
LOGIN_MAX_FAILURES = 8
LOGIN_WINDOW_SECONDS = 300
LOG_PAGE_SIZE = 20


def _parse_iso(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _format_dt(value: Any, tz: Any, fmt: str) -> str:
    parsed = _parse_iso(value)
    if parsed is None:
        return "—"
    return parsed.astimezone(tz).strftime(fmt)


def _safe_next(value: Any, default: str = "/") -> str:
    """Only allow same-site absolute paths, never protocol-relative or external URLs."""
    if not isinstance(value, str) or not value.startswith("/") or value.startswith("//"):
        return default
    if "\\" in value or any(ord(ch) < 32 for ch in value):
        return default
    try:
        parsed = urlsplit(value)
    except ValueError:
        return default
    if parsed.scheme or parsed.netloc:
        return default
    return value


def _clamp_page(raw: Any) -> int:
    try:
        page = int(str(raw))
    except (TypeError, ValueError):
        return 1
    return min(max(page, 1), 1_000_000)


def _clean_date(raw: Any) -> str:
    value = str(raw or "").strip()
    if not value:
        return ""
    try:
        return datetime.strptime(value, "%Y-%m-%d").date().isoformat()
    except ValueError:
        return ""


def _page_url(path: str, page: int, base_qs: str) -> str:
    query = f"page={page}" + (f"&{base_qs}" if base_qs else "")
    return f"{path}?{query}"
