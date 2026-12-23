from __future__ import annotations

import re
import unicodedata


ZERO_WIDTH_AND_CONTROLS = {
    "\u200b", "\u200c", "\u200d", "\u200e", "\u200f",
    "\u202a", "\u202b", "\u202c", "\u202d", "\u202e",
    "\u2060", "\u2061", "\u2062", "\u2063", "\u2064", "\u2066",
    "\u2067", "\u2068", "\u2069", "\ufeff", "\u00ad",
}

_CYRILLIC_TO_LATIN = str.maketrans(
    {
        "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H",
        "О": "O", "Р": "P", "С": "C", "Т": "T", "У": "Y", "Х": "X",
        "а": "a", "в": "b", "е": "e", "к": "k", "м": "m", "н": "h",
        "о": "o", "р": "p", "с": "c", "т": "t", "у": "y", "х": "x",
        "і": "i", "ј": "j", "ѕ": "s", "ԁ": "d",
        "Α": "A", "Β": "B", "Ε": "E", "Κ": "K", "Μ": "M", "Ν": "N",
        "Ο": "O", "Ρ": "P", "Τ": "T", "Χ": "X",
        "α": "a", "β": "b", "ε": "e", "κ": "k", "μ": "m", "ν": "n",
        "ο": "o", "ρ": "p", "τ": "t", "χ": "x",
    }
)

_SIMPLIFIED = str.maketrans(
    {
        "費": "费", "賺": "赚", "錢": "钱", "兼": "兼", "職": "职",
        "導": "导", "師": "师", "號": "号", "開": "开", "戶": "户",
        "聯": "联", "繫": "系", "繫": "系", "電": "电", "報": "报",
        "飛": "飞", "機": "机", "幣": "币", "幣": "币", "虛": "虚",
        "擬": "拟", "貨": "货", "幣": "币", "網": "网", "賭": "赌",
        "場": "场", "詐": "诈", "騙": "骗", "單": "单", "權": "权",
        "團": "团", "隊": "队", "專": "专", "業": "业", "穩": "稳",
        "包": "包", "賺": "赚", "錢": "钱", "題": "题", "額": "额",
        "資": "资", "銀": "银", "行": "行", "卡": "卡", "實": "实",
        "名": "名", "號": "号", "樓": "楼", "鳳": "凤", "約": "约",
        "砲": "炮", "裸": "裸", "聊": "聊", "視": "视", "頻": "频",
        "頻": "频", "違": "违", "槍": "枪", "藥": "药", "證": "证",
        "發": "发", "票": "票", "會": "会", "員": "员", "論": "论",
        "壇": "坛", "熱": "热", "線": "线", "電": "电", "話": "话",
    }
)

_KEYCAP_RE = re.compile(r"([0-9])\ufe0f?\u20e3")

_HOMOPHONES: tuple[tuple[str, str], ...] = (
    ("加薇信", "加微信"), ("加威信", "加微信"), ("加维信", "加微信"),
    ("加惟信", "加微信"), ("加微芯", "加微信"), ("加薇芯", "加微信"),
    ("薇信", "微信"), ("威信", "微信"), ("维信", "微信"), ("惟信", "微信"),
    ("微芯", "微信"), ("薇芯", "微信"), ("徽信", "微信"), ("徽芯", "微信"),
    ("v芯", "微信"), ("v信", "微信"), ("vx", "微信"), ("wx", "微信"),
    ("扣扣", "qq"), ("抠抠", "qq"), ("口口号", "qq号"),
    ("兼直", "兼职"), ("间职", "兼职"), ("煎职", "兼职"), ("建职", "兼职"),
    ("唰单", "刷单"), ("刷蛋", "刷单"), ("刷但", "刷单"),
    ("菠菜", "博彩"), ("博菜", "博彩"),
    ("赚米", "赚钱"), ("转米", "赚钱"), ("砖钱", "赚钱"),
    ("纸飞机", "telegram"), ("飞机号", "telegram"), ("电报号", "telegram"),
    ("飞机", "telegram"),
    ("茄微信", "加微信"), ("伽微信", "加微信"), ("珈微信", "加微信"),
)

_ASCII_HOMOPHONES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![a-z0-9])加\s*v(?![a-z0-9])", re.I), "加微信"),
    (re.compile(r"(?<![a-z0-9])v\s*x(?![a-z0-9])", re.I), "微信"),
    (re.compile(r"(?<![a-z0-9])w\s*x(?![a-z0-9])", re.I), "微信"),
    (re.compile(r"(?<![a-z0-9])v\s*信(?![a-z0-9])", re.I), "微信"),
    (re.compile(r"(?<![a-z0-9])q\s*q(?![a-z0-9])", re.I), "qq"),
)


def normalize_text(raw: str | None) -> str:
    """NFKC + confusable folding + zero-width / control stripping."""
    text = _KEYCAP_RE.sub(r"\1", raw or "")
    text = unicodedata.normalize("NFKC", text).translate(_CYRILLIC_TO_LATIN)
    cleaned: list[str] = []
    for char in text:
        category = unicodedata.category(char)
        if char in ZERO_WIDTH_AND_CONTROLS or category in {"Cf", "Cc", "Cs"}:
            continue
        if category in {"Mn", "Me"}:
            continue
        if char in {"\u00a0", "\u3000", "\u2000", "\u2001", "\u2002", "\u2003", "\u2004", "\u2005", "\u2006", "\u2007", "\u2008", "\u2009", "\u200a"}:
            cleaned.append(" ")
        else:
            cleaned.append(char)
    text = "".join(cleaned)
    text = re.sub(r"[ \t\f\v]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def normalize_for_match(normalized: str) -> str:
    """Fold common split-character / homophone / ASCII evasions before keyword matching."""
    text = normalized.casefold().translate(_SIMPLIFIED)
    for pattern, replacement in _ASCII_HOMOPHONES:
        text = pattern.sub(replacement, text)
    for variant, canonical in _HOMOPHONES:
        text = text.replace(variant.casefold(), canonical.casefold())
    return text


def compact_text(normalized: str) -> str:
    matter = normalize_for_match(normalized)
    chars: list[str] = []
    for char in matter:
        if char.isalnum():
            chars.append(char)
    return "".join(chars)


def is_emoji_char(char: str) -> bool:
    codepoint = ord(char)
    return (
        0x1F000 <= codepoint <= 0x1FAFF
        or 0x2600 <= codepoint <= 0x27BF
        or 0x2B00 <= codepoint <= 0x2BFF
        or 0x2300 <= codepoint <= 0x23FF
    )


def emoji_stats(normalized: str) -> tuple[int, float]:
    visible = [char for char in normalized if not char.isspace()]
    if not visible:
        return 0, 0.0
    count = sum(1 for char in visible if is_emoji_char(char))
    return count, count / len(visible)


def strip_emoji(normalized: str) -> str:
    return "".join(char for char in normalized if not is_emoji_char(char))
