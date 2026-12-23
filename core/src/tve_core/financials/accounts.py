"""재무제표 계정과목 이름과 숫자 표기."""

from __future__ import annotations

import re

from ..evidence.verify import compact

# 표준 계정 → 별칭 (공백 제거 후 비교)
ACCOUNTS: dict[str, tuple[str, ...]] = {
    "revenue": ("매출액", "매출", "영업수익", "수익(매출액)", "매출수익"),
    "cogs": ("매출원가", "영업원가"),
    "gross_profit": ("매출총이익", "매출총이익(손실)", "매출총손실"),
    "sga": ("판매비와관리비", "판매비및관리비", "판매관리비", "판관비"),
    "operating_income": ("영업이익", "영업이익(손실)", "영업손실"),
    "net_income": ("당기순이익", "당기순이익(손실)", "당기순손실"),
    "depreciation": ("감가상각비",),
    "amortization": ("무형자산상각비",),
    "interest_expense": ("이자비용",),
    "total_assets": ("자산총계",),
    "total_liabilities": ("부채총계",),
    "total_equity": ("자본총계",),
    "current_assets": ("유동자산",),
    "current_liabilities": ("유동부채",),
    "receivables": ("매출채권", "매출채권및기타채권", "매출채권및기타유동채권"),
    "inventories": ("재고자산",),
    "payables": ("매입채무", "매입채무및기타채무", "매입채무및기타유동채무"),
}

ACCOUNT_LABELS = {
    "revenue": "매출액",
    "cogs": "매출원가",
    "gross_profit": "매출총이익",
    "sga": "판매비와관리비",
    "operating_income": "영업이익",
    "net_income": "당기순이익",
    "depreciation": "감가상각비",
    "amortization": "무형자산상각비",
    "interest_expense": "이자비용",
    "total_assets": "자산총계",
    "total_liabilities": "부채총계",
    "total_equity": "자본총계",
    "current_assets": "유동자산",
    "current_liabilities": "유동부채",
    "receivables": "매출채권",
    "inventories": "재고자산",
    "payables": "매입채무",
}

# 이름 자체가 손실을 뜻하면 양수 값을 음수로 본다
LOSS_LABELS = {"영업손실", "당기순손실", "매출총손실"}

_ALIAS_INDEX = {compact(alias): key for key, aliases in ACCOUNTS.items() for alias in aliases}
ENUM_PREFIX = re.compile(r"^(?:[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+|[IVX]+|\d{1,2}|[가-하])[.)]")
_NOTE_REF = re.compile(r"\(주(?:석)?[\d,\s]*\)")
_NUMBER = re.compile(r"^[(]?[△▲−\-]?\s*(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?[)]?$")


def normalize_label(label: str) -> str:
    s = compact(label)
    s = ENUM_PREFIX.sub("", s)
    s = _NOTE_REF.sub("", s)
    return re.sub(r"[\d,]+$", "", s)  # '매출액 5,6'처럼 붙어 온 주석 번호


def match_account(label: str) -> str | None:
    s = normalize_label(label)
    if s in _ALIAS_INDEX:
        return _ALIAS_INDEX[s]
    stripped = re.sub(r"\(.*?\)", "", s)
    return _ALIAS_INDEX.get(stripped)


def join_signs(text: str) -> str:
    """'△ 50', '( 120 )'의 띄어쓰기를 없앤다. 홀로 쓴 '-'는 0이므로 붙이지 않는다."""
    text = re.sub(r"([△▲(])\s+(?=[△▲\d])", r"\1", text)
    return re.sub(r"(?<=\d)\s+\)", ")", text)


def parse_number(token: str) -> float | None:
    t = join_signs(token.strip().replace("（", "(").replace("）", ")"))
    if t in {"-", "−", "–"}:
        return 0.0
    if not _NUMBER.match(t):
        return None
    negative = t.startswith(("(", "△", "▲", "-", "−"))
    digits = re.sub(r"[^\d.]", "", t)
    if not digits or digits == ".":
        return None
    value = float(digits)
    return -value if negative else value
