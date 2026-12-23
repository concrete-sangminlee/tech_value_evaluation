"""재무제표 구조화 (규칙 기반).

표 행(XLSX·DOCX·HWPX·PDF 표)과 PDF 텍스트 줄에서 계정과목과 기간별 값을 찾는다.
모든 값은 원문 위치(앵커)와 행 원문, 그 자리의 금액 단위를 함께 가진다. 규칙으로 못 찾은 숫자
행은 ``unmatched_rows``에 남겨 평가자나 M4의 LLM 추출이 보완하게 한다.

기간이나 단위를 확실히 정할 수 없는 값은 비율에 쓰지 않고 경고한다. 빠진 값이 틀린 값보다 낫다.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import replace

from pydantic import BaseModel, ConfigDict, Field
from tve_engine.models import CurrencyUnit

from ..documents.models import Anchor, Block, Document
from .periods import (
    Period,
    closing_month,
    latest_full_year,
    one_period,
    period_name,
    period_warnings,
)
from .reader import Row, StatementReader

# models.HIDDEN_SHEET_MARK와 같은 표시. 숨은 시트에서 읽은 블록의 시트 이름 끝에 붙는다
_HIDDEN_SHEET = re.compile(r"^sheet:.*\(숨은 시트\)!")
_BALANCE_ACCOUNTS = {
    "total_assets",
    "total_liabilities",
    "total_equity",
    "current_assets",
    "current_liabilities",
    "receivables",
    "inventories",
    "payables",
}


class FinancialValue(BaseModel):
    model_config = ConfigDict(frozen=True)

    account: str
    period: str
    value: float
    label: str
    row_text: str
    document_id: str
    anchor: Anchor
    unit: CurrencyUnit | None = None  # 이 값이 적힌 곳의 금액 단위


class FinancialExtract(BaseModel):
    document_id: str
    unit: CurrencyUnit | None  # 모든 값이 같은 단위일 때만. 섞여 있으면 값마다의 unit을 쓴다
    periods: list[str] = Field(default_factory=list)
    values: list[FinancialValue] = Field(default_factory=list)
    unmatched_rows: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    columns: dict[str, Period] = Field(default_factory=dict)  # 기간 이름 → 제목에서 읽은 내용

    def get(self, account: str, period: str) -> FinancialValue | None:
        for v in self.values:
            if v.account == account and v.period == period:
                return v
        return None

    def latest_period(self) -> str | None:
        """가장 최근 결산 기간. 반기·추정 열은 빼고, 어느 열이 최근인지 모르면 None."""
        return latest_full_year(self.periods, self.named_columns())

    def find_period(self, text: str) -> str:
        """'제 10 기', '2025.12.31'처럼 원문대로 적은 기간을 이 결과의 기간 이름으로 바꾼다."""
        if text in self.periods or (period := one_period(text)) is None:
            return text
        columns = self.named_columns()
        name = period_name(period, closing_month(columns.values()))
        if name in columns:
            return name
        # 기수와 날짜가 함께 적힌 열은 이름이 연도다. 적힌 항목이 모두 같은 열을 찾는다
        written = period.model_dump(exclude_defaults=True).items()
        same = [n for n, p in columns.items() if written <= p.model_dump().items()]
        return same[0] if len(same) == 1 else text

    def named_columns(self) -> dict[str, Period]:
        """기간 이름 → 기간. 직접 만든 결과처럼 columns가 비어 있으면 이름에서 읽는다."""
        return {p: self.columns.get(p) or one_period(p) or Period(column=p) for p in self.periods}


def extract_financials(document: Document) -> FinancialExtract:
    visible: list[Block] = []
    hidden: list[Block] = []
    for b in document.blocks:
        (hidden if _HIDDEN_SHEET.match(b.anchor.locator) else visible).append(b)
    reader = StatementReader(visible)
    reader.read()
    if hidden:
        _add_hidden_sheets(reader, StatementReader(hidden).read())

    warnings = list(reader.warnings)
    rows = _apply_only_unit(reader, warnings)
    columns = _named(reader.periods)
    closing = closing_month(columns.values())
    values: dict[tuple[str, str], FinancialValue] = {}
    for r in rows:
        period = period_name(r.period, closing)
        values.setdefault(  # 같은 값이 표와 글줄에 두 번 나오면 먼저 읽은 것을 쓴다
            (r.account, period),
            FinancialValue(
                account=r.account,
                period=period,
                value=r.value,
                label=r.label,
                row_text=r.block.text,
                document_id=document.id,
                anchor=r.block.anchor,
                unit=r.unit,
            ),
        )
    accounts = {account for account, _ in values}
    for d in reader.dropped:
        read = (
            (d.account, period_name(d.period, closing)) in values
            if d.period
            else (d.account in accounts)
        )
        if not read:
            warnings.append(
                f"'{d.text[:60]}' 행은 {d.reason} 값을 쓰지 않았습니다. 원문을 보고 직접 입력하세요"
            )
    if not values:
        warnings.append("재무제표 계정을 찾지 못했습니다")
    else:
        warnings.extend(period_warnings(list(columns), columns))
    units = {v.unit for v in values.values()} or set(reader.units)
    return FinancialExtract(
        document_id=document.id,
        unit=next(iter(units)) if len(units) == 1 else None,
        periods=list(columns),
        values=list(values.values()),
        unmatched_rows=reader.unmatched,
        warnings=list(dict.fromkeys(warnings)),
        columns=columns,
    )


def _named(periods: Iterable[Period]) -> dict[str, Period]:
    """기간 이름 → 기간. '2025'와 '2025.12.31'처럼 같은 이름이면 월을 아는 쪽을 남긴다."""
    distinct = list(dict.fromkeys(periods))
    closing = closing_month(distinct)
    out: dict[str, Period] = {}
    for p in distinct:
        name = period_name(p, closing)
        if name not in out or (out[name].month is None and p.month is not None):
            out[name] = p
    return out


def _add_hidden_sheets(reader: StatementReader, hidden: StatementReader) -> None:
    """숨은 시트는 옛 자료일 수 있다. 보이는 시트에 없는 재무제표일 때만 쓴다."""

    def statement(account: str) -> bool:
        return account in _BALANCE_ACCOUNTS

    visible = {statement(r.account) for r in reader.rows}
    used = [r for r in hidden.rows if statement(r.account) not in visible]
    if used:
        sheets = ", ".join(dict.fromkeys(r.where for r in used))
        reader.warnings.append(
            f"{sheets}의 값을 썼습니다. 화면에 보이지 않는 시트이니 옛 자료가 아닌지 확인하세요"
        )
        reader.rows.extend(used)
        reader.units.extend(r.unit for r in used if r.unit)
        kept = {r.period for r in used}
        reader.periods.extend(p for p in hidden.periods if p in kept)
    if len(used) < len(hidden.rows):
        reader.warnings.append(
            "숨은 시트에도 재무제표가 있지만 보이는 시트의 값을 썼습니다. "
            "숨은 시트가 최신이면 숨기기를 풀고 다시 올리세요"
        )


def _apply_only_unit(reader: StatementReader, warnings: list[str]) -> list[Row]:
    """단위 표시가 없는 자리의 값에, 문서에 적힌 단위가 하나뿐이면 그 단위를 준다."""
    units = list(dict.fromkeys(reader.units))
    unknown = [r for r in reader.rows if r.unit is None and not r.unit_blocked]
    where = ", ".join(dict.fromkeys(r.where or "일부 표" for r in unknown))
    if not units:
        warnings.append("금액 단위(예: '단위: 천원')를 찾지 못했습니다")
        return reader.rows
    if len({r.unit for r in reader.rows if r.unit}) > 1:
        warnings.append(
            f"한 문서에 금액 단위가 섞여 있습니다: {', '.join(units)}. "
            "각 표에 적힌 단위로 환산해 계산했으니 단위를 확인하세요"
        )
    if not unknown:
        return reader.rows
    if len(units) > 1:
        warnings.append(
            f"{where}에 금액 단위 표시가 없고 다른 곳의 단위가 서로 다릅니다. "
            "단위를 모르는 값은 다른 단위의 값과 함께 계산하지 않습니다"
        )
        return reader.rows
    warnings.append(
        f"{where}에 금액 단위 표시가 없어 문서의 다른 곳에 적힌 '{units[0]}'을 적용했습니다. "
        "단위가 맞는지 확인하세요"
    )
    return [
        replace(r, unit=units[0]) if r.unit is None and not r.unit_blocked else r
        for r in reader.rows
    ]


def merge_extracts(extracts: Sequence[FinancialExtract]) -> FinancialExtract:
    """여러 문서(재무상태표·손익계산서가 나뉜 경우)를 합친다. 먼저 나온 값이 우선.

    결산월은 문서를 모두 모아야 알 수 있는 경우가 있어 기간 이름을 다시 붙인다.
    """
    if not extracts:
        raise ValueError("합칠 재무제표가 없습니다")
    per_document = [e.named_columns() for e in extracts]
    if sum(any(p.column for p in columns.values()) for columns in per_document) > 1:
        # 제목 없는 열은 문서마다 다른 기간일 수 있으므로 같은 이름으로 합치지 않는다
        per_document = [
            {n: Period(column=f"문서{i} {n}") if p.column else p for n, p in columns.items()}
            for i, columns in enumerate(per_document, start=1)
        ]
    columns = _named(p for c in per_document for p in c.values())
    closing = closing_month(columns.values())
    values: dict[tuple[str, str], FinancialValue] = {}
    warnings: list[str] = []
    for e, own in zip(extracts, per_document, strict=True):
        stale = period_warnings(e.periods, e.named_columns())
        warnings.extend(w for w in e.warnings if w not in stale)
        for v in e.values:
            period = period_name(own[v.period], closing) if v.period in own else v.period
            renamed = v.model_copy(update={"period": period, "unit": v.unit or e.unit})
            values.setdefault((v.account, period), renamed)
    if values:
        warnings.extend(period_warnings(list(columns), columns))
    units = {v.unit for v in values.values()} or {e.unit for e in extracts}
    known = sorted({e.unit.value for e in extracts if e.unit is not None})
    if len(known) > 1:
        warnings.append(
            f"문서마다 금액 단위가 다릅니다: {', '.join(known)}. "
            "각 문서에 적힌 단위로 환산해 계산했으니 단위를 확인하세요"
        )
    return FinancialExtract(
        document_id=",".join(e.document_id for e in extracts),
        unit=next(iter(units)) if len(units) == 1 else None,
        periods=list(columns),
        values=list(values.values()),
        unmatched_rows=[r for e in extracts for r in e.unmatched_rows],
        warnings=list(dict.fromkeys(warnings)),
        columns=columns,
    )
