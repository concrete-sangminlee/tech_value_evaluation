"""재무제표 구조화 (규칙 기반).

표 행(XLSX·DOCX·HWPX·PDF 표)과 PDF 텍스트 줄에서 계정과목과 기간별 값을 찾는다.
모든 값은 원문 위치(앵커)와 행 원문을 함께 가진다. 규칙으로 못 찾은 숫자 행은
``unmatched_rows``에 남겨 평가자나 M4의 LLM 추출이 보완하게 한다.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict, Field
from tve_engine.models import CurrencyUnit

from ..documents.models import Anchor, Block, Document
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
_LOSS_LABELS = {"영업손실", "당기순손실", "매출총손실"}

_ALIAS_INDEX = {compact(alias): key for key, aliases in ACCOUNTS.items() for alias in aliases}
_ENUM_PREFIX = re.compile(r"^(?:[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+|[IVX]+|\d{1,2}|[가-하])[.)]")
_NOTE_REF = re.compile(r"\(주(?:석)?[\d,\s]*\)")
_UNIT = re.compile(r"단위\s*[:：]?\s*(원|천원|백만원|억원)")
_YEAR = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
_PERIOD = re.compile(
    r"^(?:(?:19|20)\d{2}(?:년|\.\d{1,2}(?:\.\d{1,2})?)?|제\s*\d+\s*기.*|당기|전기|전전기)$"
)
_NUMBER = re.compile(r"^[(（]?[△▲−\-]?\s*[\d,]+(?:\.\d+)?[)）]?$")


class FinancialValue(BaseModel):
    model_config = ConfigDict(frozen=True)

    account: str
    period: str
    value: float
    label: str
    row_text: str
    document_id: str
    anchor: Anchor


class FinancialExtract(BaseModel):
    document_id: str
    unit: CurrencyUnit | None
    periods: list[str] = Field(default_factory=list)
    values: list[FinancialValue] = Field(default_factory=list)
    unmatched_rows: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)

    def get(self, account: str, period: str) -> FinancialValue | None:
        for v in self.values:
            if v.account == account and v.period == period:
                return v
        return None

    def latest_period(self) -> str | None:
        if not self.periods:
            return None
        dated = [(int(m.group(1)), p) for p in self.periods if (m := _YEAR.search(p))]
        if dated:
            return max(dated)[1]
        return self.periods[0]  # 국내 재무제표는 보통 당기를 먼저 적는다


def normalize_label(label: str) -> str:
    s = compact(label)
    s = _ENUM_PREFIX.sub("", s)
    return _NOTE_REF.sub("", s)


def match_account(label: str) -> str | None:
    s = normalize_label(label)
    if s in _ALIAS_INDEX:
        return _ALIAS_INDEX[s]
    stripped = re.sub(r"\(.*?\)", "", s)
    return _ALIAS_INDEX.get(stripped)


def parse_number(token: str) -> float | None:
    t = token.strip()
    if t in {"-", "−", "–"}:
        return 0.0
    if not _NUMBER.match(t):
        return None
    negative = t.startswith(("(", "（", "△", "▲", "-", "−"))
    digits = re.sub(r"[^\d.]", "", t)
    if not digits or digits == ".":
        return None
    value = float(digits)
    return -value if negative else value


def _period_label(token: str) -> str:
    m = _YEAR.search(token)
    return m.group(1) if m and token.strip()[:4].isdigit() else token.strip()


def _split_row(block: Block) -> tuple[str, list[str]]:
    """(라벨, 라벨 뒤 토큰들). 표 행은 셀, 텍스트 줄은 공백 기준."""
    if block.cells is not None:
        cells = [c for c in block.cells if c.strip()]
        label_parts: list[str] = []
        rest: list[str] = []
        for c in cells:
            if not rest and parse_number(c) is None and not _PERIOD.match(compact(c)):
                label_parts.append(c)
            else:
                rest.append(c)
        return " ".join(label_parts), rest
    tokens = block.text.split()
    label_parts = []
    i = 0
    while i < len(tokens) and parse_number(tokens[i]) is None and not _PERIOD.match(tokens[i]):
        label_parts.append(tokens[i])
        i += 1
    return " ".join(label_parts), tokens[i:]


def extract_financials(document: Document) -> FinancialExtract:
    text = document.text()
    unit_match = _UNIT.search(text)
    unit = CurrencyUnit(unit_match.group(1)) if unit_match else None
    warnings: list[str] = []
    if unit is None:
        warnings.append("금액 단위(예: '단위: 천원')를 찾지 못했습니다")

    periods: list[str] = []
    all_periods: list[str] = []
    values: list[FinancialValue] = []
    unmatched: list[str] = []
    seen: set[tuple[str, str]] = set()

    for block in document.blocks:
        label, rest = _split_row(block)
        if not rest:
            continue
        account = match_account(label) if label else None
        if account is None and rest and all(_PERIOD.match(compact(t)) for t in rest):
            periods = [_period_label(t) for t in rest]
            all_periods.extend(p for p in periods if p not in all_periods)
            continue
        numbers = [n for t in rest if (n := parse_number(t)) is not None]
        if not numbers:
            continue
        if account is None:
            if label:
                unmatched.append(block.text)
            continue
        cols = periods or [f"열{i + 1}" for i in range(len(numbers))]
        if not periods:
            all_periods.extend(c for c in cols if c not in all_periods)
        # 주석 번호 열이 있으면 값이 기간보다 많다 → 뒤에서부터 맞춘다
        aligned = numbers[-len(cols) :] if len(numbers) > len(cols) else numbers
        loss_label = normalize_label(label) in _LOSS_LABELS
        for period, number in zip(cols, aligned, strict=False):
            key = (account, period)
            if key in seen:
                continue  # 같은 문서에 같은 값이 표와 텍스트로 두 번 나오는 경우
            seen.add(key)
            value = -abs(number) if loss_label and number > 0 else number
            values.append(
                FinancialValue(
                    account=account,
                    period=period,
                    value=value,
                    label=label,
                    row_text=block.text,
                    document_id=document.id,
                    anchor=block.anchor,
                )
            )

    if not values:
        warnings.append("재무제표 계정을 찾지 못했습니다")
    return FinancialExtract(
        document_id=document.id,
        unit=unit,
        periods=all_periods,
        values=values,
        unmatched_rows=unmatched,
        warnings=warnings,
    )


def merge_extracts(extracts: Sequence[FinancialExtract]) -> FinancialExtract:
    """여러 문서(재무상태표·손익계산서가 나뉜 경우)를 합친다. 먼저 나온 값이 우선."""
    if not extracts:
        raise ValueError("합칠 재무제표가 없습니다")
    units = {e.unit for e in extracts if e.unit is not None}
    warnings = [w for e in extracts for w in e.warnings]
    if len(units) > 1:
        warnings.append(f"문서마다 금액 단위가 다릅니다: {sorted(u.value for u in units)}")
    seen: set[tuple[str, str]] = set()
    values = []
    for e in extracts:
        for v in e.values:
            if (v.account, v.period) not in seen:
                seen.add((v.account, v.period))
                values.append(v)
    periods: list[str] = []
    for e in extracts:
        periods.extend(p for p in e.periods if p not in periods)
    return FinancialExtract(
        document_id=",".join(e.document_id for e in extracts),
        unit=next(iter(units)) if len(units) == 1 else None,
        periods=periods,
        values=values,
        unmatched_rows=[r for e in extracts for r in e.unmatched_rows],
        warnings=warnings,
    )
