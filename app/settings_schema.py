from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from .utils import parse_bool


@dataclass(frozen=True)
class SettingSpec:
    key: str
    kind: str  # bool | int | float | select
    default: Any
    env: str
    label: str
    group: str
    help: str
    minimum: float | None = None
    maximum: float | None = None
    step: float | None = None
    choices: tuple[tuple[str, str], ...] = ()

    def coerce(self, raw: Any) -> Any:
        if self.kind == "bool":
            return parse_bool(raw)
        if self.kind == "int":
            if isinstance(raw, bool):
                raise ValueError("需要整数")
            number = int(str(raw).strip())
            if str(number) != str(raw).strip() and not str(raw).strip().lstrip("+").isdigit():
                raise ValueError("需要整数")
            return number
        if self.kind == "float":
            value = float(str(raw).strip())
            if value != value:  # NaN
                raise ValueError("需要数字")
            return value
        if self.kind == "select":
            value = str(raw).strip()
            if value not in {item[0] for item in self.choices}:
                raise ValueError("不在可选值内")
            return value
        raise ValueError("未知配置类型")

    def validate(self, value: Any) -> None:
        if self.kind in {"int", "float"}:
            if self.minimum is not None and value < self.minimum:
                raise ValueError(f"{self.label}不能小于 {self.minimum:g}")
            if self.maximum is not None and value > self.maximum:
                raise ValueError(f"{self.label}不能大于 {self.maximum:g}")

    def from_db(self, raw: str) -> Any:
        try:
            return self.coerce(json.loads(raw))
        except (ValueError, TypeError, json.JSONDecodeError):
            return self.default


SETTING_SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        "threshold", "float", 0.75, "THRESHOLD", "判定阈值", "判定",
        "仅当模型判为广告且 score 达到此值时拦截。", 0.50, 0.99, 0.01,
    ),
    SettingSpec(
        "ai_enabled", "bool", True, "AI_ENABLED", "启用 AI 判断", "判定",
        "关闭后不调用文本/视觉模型，只保留本地预过滤、账号池与指标统计；账号池命中仍会处置。",
    ),
    SettingSpec(
        "prefilter_enabled", "bool", True, "PREFILTER_ENABLED", "启用本地预过滤", "判定",
        "关闭后所有非空文本都会送去模型，调用量会明显增加。",
    ),
    SettingSpec(
        "text_route_id", "int", 0, "TEXT_ROUTE_ID", "文本模型路线", "AI 路由",
        "0 表示按优先级自动尝试所有文本路线；选择具体路线时优先使用它，失败后仍自动回退。", 0, 1_000_000,
    ),
    SettingSpec(
        "vision_route_id", "int", 0, "VISION_ROUTE_ID", "视觉模型路线", "AI 路由",
        "0 表示按优先级自动尝试所有视觉路线；选择具体路线时优先使用它，失败后仍自动回退。", 0, 1_000_000,
    ),
    SettingSpec(
        "image_scan_mode", "select", "suspicious", "IMAGE_SCAN_MODE", "图片识别范围", "判定",
        "suspicious：新成员、转发、频道马甲或有可疑文案的图片；all：所有图片；off：关闭。",
        choices=(("off", "关闭"), ("suspicious", "仅可疑图片"), ("all", "所有图片")),
    ),
    SettingSpec(
        "profile_check_enabled", "bool", True, "PROFILE_CHECK_ENABLED", "检查入群简介与头像", "判定",
        "有视觉模型时扫码头像，并审阅入群申请里可见的简介；无视觉模型时仅检查文字简介。",
    ),
    SettingSpec(
        "cache_ttl_minutes", "int", 1440, "CACHE_TTL_MINUTES", "文本结果缓存（分钟）", "判定",
        "相同归一化文本在有效期内复用模型结果，不重复计费。", 1, 43200,
    ),
    SettingSpec(
        "vision_cache_ttl_minutes", "int", 1440, "VISION_CACHE_TTL_MINUTES", "图片结果缓存（分钟）", "判定",
        "按图片唯一标识与文案复用视觉模型结果。", 1, 43200,
    ),
    SettingSpec(
        "mute_after_strikes", "int", 2, "MUTE_AFTER_STRIKES", "禁言所需 strikes", "处置",
        "同一成员在当前群的累计广告命中次数达到后禁言。", 1, 20,
    ),
    SettingSpec(
        "ban_after_strikes", "int", 3, "BAN_AFTER_STRIKES", "封禁所需 strikes", "处置",
        "累计命中达到后封禁；必须不小于禁言所需次数。", 2, 50,
    ),
    SettingSpec(
        "mute_minutes", "int", 1440, "MUTE_MINUTES", "禁言时长（分钟）", "处置",
        "新成员限制与禁言共用此默认时长。", 1, 525600,
    ),
    SettingSpec(
        "new_member_hours", "int", 24, "NEW_MEMBER_HOURS", "新成员观察期（小时）", "观察期",
        "入群未超过此时长时执行严格预过滤。", 0, 720,
    ),
    SettingSpec(
        "new_member_messages", "int", 5, "NEW_MEMBER_MESSAGES", "新成员严查消息数", "观察期",
        "入群后的前 N 条消息执行严格预过滤；两个观察期条件任一满足即视为新成员。", 0, 100,
    ),
    SettingSpec(
        "pool_ttl_days", "int", 30, "POOL_TTL_DAYS", "账号池保留（天）", "观察期",
        "每次广告命中会刷新账号池记录，过期后由后台清理。", 1, 3650,
    ),
    SettingSpec(
        "appeal_whitelist_days", "int", 7, "APPEAL_WHITELIST_DAYS", "申诉解封加白期（天）", "观察期",
        "管理员解封后可给予的临时免疫期；0 表示不解封加白。", 0, 365,
    ),
    SettingSpec(
        "alert_enabled", "bool", True, "ALERT_ENABLED", "启用管理员告警", "通知",
        "按群控制是否向 ALERT_CHAT_IDS 配置的管理员私聊或值班群发送告警；未配置接收方时不发送。",
    ),
    SettingSpec(
        "ticket_auto_ai_review", "bool", True, "TICKET_AUTO_AI_REVIEW", "新工单自动 AI 初筛", "通知",
        "关闭后新建工单不自动调用模型，管理员仍可在工单详情手动初筛。仅影响之后创建的工单。",
    ),
)

SETTING_BY_KEY: dict[str, SettingSpec] = {spec.key: spec for spec in SETTING_SPECS}


def default_settings() -> dict[str, Any]:
    return {spec.key: spec.default for spec in SETTING_SPECS}


def merge_stored_settings(defaults: dict[str, Any], stored_rows: dict[str, str]) -> dict[str, Any]:
    merged = dict(defaults)
    for key, raw in stored_rows.items():
        spec = SETTING_BY_KEY.get(key)
        if spec is None:
            continue
        value = spec.from_db(raw)
        try:
            spec.validate(value)
        except ValueError:
            value = defaults.get(key, spec.default)
        merged[key] = value
    if merged["mute_after_strikes"] > merged["ban_after_strikes"]:
        merged["mute_after_strikes"] = defaults.get("mute_after_strikes", SETTING_BY_KEY["mute_after_strikes"].default)
        merged["ban_after_strikes"] = defaults.get("ban_after_strikes", SETTING_BY_KEY["ban_after_strikes"].default)
    return merged


def validate_settings_patch(patch: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(patch, dict) or not patch:
        raise ValueError("没有需要保存的设置")
    merged = dict(current)
    unknown = sorted(set(patch) - set(SETTING_BY_KEY))
    if unknown:
        raise ValueError(f"未知设置项: {', '.join(unknown)}")
    for key, raw in patch.items():
        spec = SETTING_BY_KEY[key]
        try:
            value = spec.coerce(raw)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"{spec.label}格式不正确") from exc
        spec.validate(value)
        merged[key] = value
    if merged["mute_after_strikes"] > merged["ban_after_strikes"]:
        raise ValueError("禁言所需 strikes 不能大于封禁所需 strikes")
    return merged


def settings_groups(current: dict[str, Any]) -> list[dict[str, Any]]:
    groups: list[dict[str, Any]] = []
    for spec in SETTING_SPECS:
        if not groups or groups[-1]["name"] != spec.group:
            groups.append({"name": spec.group, "fields": []})
        groups[-1]["fields"].append(
            {
                "key": spec.key,
                "kind": spec.kind,
                "value": current[spec.key],
                "label": spec.label,
                "help": spec.help,
                "min": spec.minimum,
                "max": spec.maximum,
                "step": spec.step,
                "choices": spec.choices,
            }
        )
    return groups


def settings_to_json(current: dict[str, Any]) -> dict[str, Any]:
    return {key: current[key] for key in SETTING_BY_KEY}
