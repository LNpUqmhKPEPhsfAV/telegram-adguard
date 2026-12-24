from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .normalize import compact_text, emoji_stats, normalize_for_match, normalize_text, strip_emoji


STRONG_KEYWORDS = (
    "加微信", "加v", "兼职", "刷单", "返利", "日赚", "日结", "代理加盟", "招商加盟",
    "稳定货源", "一手货源", "低价代充", "博彩", "下注", "彩金", "首存", "充值优惠",
    "免费领取", "领福利", "裸聊", "约炮", "同城约", "楼凤", "空降", "办证", "代开发票",
    "无抵押贷款", "贷款秒下", "刷粉", "引流", "接码", "跑分", "洗钱", "私服", "外挂",
    "高价回收", "稳赚", "躺赚", "包赢", "内部渠道", "福利群", "资源群", "进群领取",
    "扫码领取", "注册送", "棋牌", "体育投注", "电子游艺", "真人在线", "催情", "迷药",
    "刷量", "点赞任务", "关注任务", "抢单", "返佣", "发展下线", "拉人头", "原始股",
    "虚拟币投资", "带单", "老师带单", "稳赚不赔", "高回报", "内部消息", "荐股",
    "telegram群组", "电报群", "纸飞机", "飞机号", "引流推广", "广告位", "出售账号",
    "接码平台", "色情", "裸照", "约妹", "空降服务", "黄色网站", "成人视频", "迷奸",
    "办假证", "代考", "改分", "黑客", "查开房", "定位找人", "私家侦探", "刷单群",
    "兼职群", "美工兼职", "打字兼职", "配音兼职", "手工活", "串珠", "点赞赚钱",
)

WEAK_KEYWORDS = (
    "优惠", "折扣", "低价", "免费", "赚钱", "收入", "合作", "渠道", "资源", "代理",
    "推广", "福利", "红包", "活动", "限时", "名额", "咨询", "私聊", "联系", "客服",
    "老师", "项目", "平台", "注册", "下载", "充值", "提现", "返现", "佣金", "点赞",
    "关注", "拉新", "秒到", "保底", "教程", "带飞", "上车", "薅羊毛", "口令", "兑换码",
    "优惠券", "会员", "接单", "下单", "收徒", "教学", "资料", "接码", "代充", "代购",
    "返点", "分成", "名额有限", "先到先得", "仅限今天", "最后一次", "内部价",
)

SAFE_GREETINGS = {
    "你好", "您好", "大家好", "新人报到", "新人报道", "报到", "报道", "嗨", "hi", "hello",
    "在吗", "早上好", "上午好", "中午好", "下午好", "晚上好", "晚安", "谢谢", "感谢",
    "多谢", "哈哈", "哈哈哈", "嗯", "好的", "可以", "没问题", "支持", "点赞", "学习了",
    "收到", "来了", "ok", "okk", "666", "打卡", "冒泡", "沙发", "顶", "马克", "收藏",
    "看看", "了解一下", "请问", "请教", "求助", "谢谢大家", "辛苦了", "欢迎", "欢迎欢迎",
    "很高兴认识大家", "请多关照", "新人", "新人入群", "签到", "谢谢老板", "感谢分享",
    "学习了谢谢", "有用", "不错", "厉害", "牛", "加油", "早", "早啊", "晚上好呀",
}

URL_RE = re.compile(
    r"(?:https?://|www\.)[^\s]+|(?:t\.me|telegram\.me|wa\.me|t\.cn)/[^\s]+|"
    r"\b[a-z0-9][a-z0-9-]{0,62}\.(?:com|net|org|cn|io|me|cc|top|xyz|vip|app|link|site|shop|club|info)\b",
    re.I,
)
MENTION_RE = re.compile(r"(?<![\w.+-])@[A-Za-z][A-Za-z0-9_]{4,31}")
EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b", re.I)
PHONE_RE = re.compile(r"(?<!\d)(?:\+?86[-\s]?)?1[3-9]\d[-\s]?\d{4}[-\s]?\d{4}(?!\d)")
QQ_RE = re.compile(r"(?i)(?:qq|扣扣|企鹅)\s*(?:号|群)?\s*[:：]?\s*[1-9]\d{5,10}")
TELEGRAM_ID_RE = re.compile(r"(?i)(?:tg|telegram|纸飞机|电报|飞机)\s*(?:号|群|频道)?\s*[:：]?\s*[a-z][a-z0-9_]{4,31}")
PRICE_RE = re.compile(r"(?i)(?:[¥￥$€£]\s*\d+(?:\.\d+)?|\d+(?:\.\d+)?\s*(?:元|块|usd|usdt|rmb|刀))")
MONEY_PROMISE_RE = re.compile(r"(?i)(?:日入|月入|日赚|月赚|每天赚|轻松赚|收益|回报率|年化)\s*[:：]?\s*\d+")


@dataclass
class PrefilterResult:
    suspicious: bool
    risk: int
    strict: bool
    reasons: list[str] = field(default_factory=list)
    strong_hits: list[str] = field(default_factory=list)
    weak_hits: list[str] = field(default_factory=list)
    safe_greeting: bool = False
    custom_hits: list[str] = field(default_factory=list)


def _has_obfuscation(raw: str, normalized: str) -> tuple[bool, bool]:
    zero_width = any(
        ch in "\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2060\ufeff\u00ad"
        or (ord(ch) < 32 and ch not in "\n\r\t")
        for ch in raw
    )
    folded = normalize_for_match(normalized) != normalized.casefold()
    return zero_width, folded


def _is_safe_greeting(normalized: str) -> bool:
    text = strip_emoji(normalized).casefold()
    text = re.sub(r"[\s\W_]+", "", text)
    if not text or len(text) > 24:
        return False
    return text in {re.sub(r"[\s\W_]+", "", item.casefold()) for item in SAFE_GREETINGS}


def _custom_rule_hits(
    raw: str, normalized: str, matter: str, compact: str, rules: list[dict[str, Any]]
) -> tuple[int, list[str], list[str]]:
    """Match admin-defined rules against normalized text. Returns (risk, names, labels)."""
    risk = 0
    names: list[str] = []
    labels: list[str] = []
    for rule in rules:
        if not rule.get("enabled", 1):
            continue
        pattern = str(rule.get("pattern") or "").strip()
        if not pattern:
            continue
        match_type = str(rule.get("match_type") or "keyword")
        name = str(rule.get("name") or "自定义规则")
        matched = False
        if match_type == "regex":
            try:
                rx = re.compile(pattern, re.IGNORECASE)
            except re.error:
                continue
            matched = any(rx.search(value) for value in (raw, normalized, matter, compact))
        else:
            terms = [normalize_text(part).casefold() for part in pattern.split("|") if part.strip()]
            folded_matter = normalize_for_match(normalized).casefold()
            folded_compact = compact.casefold()
            matched = any(term and (term in folded_matter or term in folded_compact) for term in terms)
        if matched:
            weight = max(1, min(int(rule.get("risk") or 1), 10))
            risk += weight
            names.append(name)
            labels.append(f"自定义规则: {name} (+{weight})")
    return risk, names, labels


def evaluate_prefilter(
    raw_text: str | None,
    *,
    strict: bool = False,
    force: bool = False,
    enabled: bool = True,
    custom_rules: list[dict[str, Any]] | None = None,
) -> PrefilterResult:
    """Return whether the message should go to the model. This function never decides to delete."""
    raw = raw_text or ""
    normalized = normalize_text(raw)
    if not normalized.strip():
        return PrefilterResult(suspicious=False, risk=0, strict=strict, reasons=["empty"])
    matter = normalize_for_match(normalized)
    compact = compact_text(normalized)
    reasons: list[str] = []
    risk = 0

    if not enabled:
        return PrefilterResult(True, 99, strict, ["prefilter_disabled"])

    safe_greeting = _is_safe_greeting(normalized)
    strong = [kw for kw in STRONG_KEYWORDS if kw.casefold() in matter or kw.casefold() in compact]
    weak = [kw for kw in WEAK_KEYWORDS if kw.casefold() in matter]
    strong = list(dict.fromkeys(strong))
    weak = list(dict.fromkeys(weak))

    if strong:
        risk += 3
        reasons.append("强关键词: " + "、".join(strong[:4]))
    if weak:
        risk += min(2, len(weak))
        reasons.append("弱关键词: " + "、".join(weak[:5]))

    if URL_RE.search(matter) or "http://" in matter or "https://" in matter:
        risk += 2
        reasons.append("包含链接")
    mentions = MENTION_RE.findall(normalized)
    if mentions:
        risk += 1
        reasons.append("包含 @ 提及")
    if EMAIL_RE.search(matter):
        risk += 2
        reasons.append("包含邮箱")
    if PHONE_RE.search(matter) or PHONE_RE.search(re.sub(r"[ \t]", "", normalized)):
        risk += 2
        reasons.append("包含手机号")
    if QQ_RE.search(matter) or TELEGRAM_ID_RE.search(matter):
        risk += 2
        reasons.append("包含联系方式")
    if PRICE_RE.search(matter) or MONEY_PROMISE_RE.search(matter):
        risk += 1
        reasons.append("包含价格/收益数字")

    emoji_count, emoji_ratio = emoji_stats(normalized)
    text_without_emoji = strip_emoji(normalized)
    visible_text_len = len(re.sub(r"\s", "", text_without_emoji))
    if emoji_count >= 3 and visible_text_len <= 30:
        risk += 1
        reasons.append("表情+短文案")
    if emoji_count >= 5 and emoji_ratio >= 0.3:
        risk += 1
        reasons.append(f"高表情密度 {emoji_ratio:.0%}")
    if emoji_count >= 6 and visible_text_len <= 2:
        risk += 1
        reasons.append("纯表情刷屏")
    elif emoji_count >= 10:
        risk += 1
        reasons.append("大量表情")

    zero_width, folded = _has_obfuscation(raw, normalized)
    if zero_width:
        risk += 1
        reasons.append("含零宽/控制字符")
    if folded:
        risk += 1
        reasons.append("含谐音/同形字变体")
    if re.search(r"[\u4e00-\u9fff][\s\-_.·|/\\]+[\u4e00-\u9fff]", normalized):
        risk += 1
        reasons.append("汉字间插入分隔符")

    custom_risk, custom_hits, custom_labels = _custom_rule_hits(
        raw, normalized, matter, compact, custom_rules or []
    )
    if custom_risk:
        risk += custom_risk
        reasons.extend(custom_labels)

    if strict:
        if (
            not force
            and safe_greeting
            and not strong
            and not custom_risk
            and not URL_RE.search(matter)
            and not PHONE_RE.search(matter)
        ):
            return PrefilterResult(
                suspicious=False, risk=0, strict=True, reasons=["新成员安全寒暄"],
                strong_hits=strong, weak_hits=weak, safe_greeting=True, custom_hits=custom_hits,
            )
        risk += 1
        reasons.append("新成员观察期严查")
        if safe_greeting:
            # A greeting plus a link/contact/keyword is not a harmless greeting.
            reasons.append("寒暄含推广特征")
        return PrefilterResult(
            suspicious=True, risk=risk, strict=True, reasons=reasons,
            strong_hits=strong, weak_hits=weak, safe_greeting=safe_greeting, custom_hits=custom_hits,
        )

    if force:
        risk += 1
        reasons.append("转发或频道马甲")
        return PrefilterResult(
            suspicious=True, risk=risk, strict=False, reasons=reasons,
            strong_hits=strong, weak_hits=weak, safe_greeting=safe_greeting, custom_hits=custom_hits,
        )

    return PrefilterResult(
        suspicious=risk >= 2, risk=risk, strict=False, reasons=reasons,
        strong_hits=strong, weak_hits=weak, safe_greeting=safe_greeting, custom_hits=custom_hits,
    )
