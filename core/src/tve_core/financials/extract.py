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
from itertools import combinations

from pydantic import BaseModel, ConfigDict, Field
from tve_engine.models import CurrencyUnit

from ..documents.models import Anchor, Block, Document
from ..evidence.verify import normalize
from .accounts import ACCOUNT_LABELS, match_account, plain
from .captions import name_year
from .dating import year_finder
from .periods import (
    Period,
    latest_full_year,
    one_period,
    period_namer,
    period_warnings,
)
from .primary import is_part
from .reader import StatementReader
from .state import Dropped, Row, Source
from .vocabulary import different_names, strange_words

# models.HIDDEN_SHEET_MARK와 같은 표시. 숨은 시트에서 읽은 블록의 시트 이름 끝에 붙는다
_HIDDEN_SHEET = re.compile(r"^sheet:.*\(숨은 시트\)!")
_MANY = 5  # 같은 두 표에서 이만큼 다르면 한 줄로 묶어 알린다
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
    source: int | None = None  # 이 값이 적힌 표. FinancialExtract.sources의 순서


class ValueSource(BaseModel):
    """값이 적힌 표와 그 위아래의 글. 누구의 어느 기간 값인지 평가자가 견주어 본다."""

    model_config = ConfigDict(frozen=True)

    document_id: str
    where: str = ""  # 시트나 재무제표 이름
    caption: list[str] = Field(default_factory=list)  # 표 위에 적힌 글
    heading: str = ""  # 기간 제목
    unit: str = ""  # 단위 표시
    notes: list[str] = Field(default_factory=list)  # 각주


class FinancialExtract(BaseModel):
    document_id: str
    unit: CurrencyUnit | None  # 모든 값이 같은 단위일 때만. 섞여 있으면 값마다의 unit을 쓴다
    periods: list[str] = Field(default_factory=list)
    values: list[FinancialValue] = Field(default_factory=list)
    unmatched_rows: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    columns: dict[str, Period] = Field(default_factory=dict)  # 기간 이름 → 제목에서 읽은 내용
    sources: list[ValueSource] = Field(default_factory=list)  # 값을 읽은 표
    name_year: int | None = None  # 파일 이름에 적힌 해
    company: str = ""  # 문서에 적힌 회사 이름
    name_word: str = ""  # 파일 이름에서 뜻을 모르는 말. 회사 이름일 수 있다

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
        name = period_namer(columns.values())(period)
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
    reader = StatementReader(visible, document.filename)
    reader.read()
    if hidden:
        _add_hidden_sheets(reader, StatementReader(hidden, document.filename).read())

    warnings = [*document.warnings, *reader.warnings]
    rows = _apply_only_unit(reader, warnings)
    columns = _named(reader.periods)
    name = period_namer(reader.periods)
    values, conflicts = _first_values(
        (
            FinancialValue(
                account=r.account,
                period=name(r.period),
                value=r.value,
                label=r.label,
                row_text=r.block.text,
                document_id=document.id,
                anchor=r.block.anchor,
                unit=r.unit,
                source=r.source if r.source >= 0 else None,
            )
            for r in rows
        ),
        reader.main,
    )
    warnings.extend(conflicts)
    for d in reader.dropped:
        if not _is_read(d, values, name(d.period) if d.period else None):
            warnings.append(
                f"'{d.text[:60]}' 행은 {d.reason} 값을 쓰지 않았습니다. 원문을 보고 직접 입력하세요"
            )
    if not values:
        if not reader.dropped:
            warnings.append(_nothing_read(document))
    else:
        warnings.extend(period_warnings(list(columns), columns))
    units = {v.unit for v in values.values()} or set(reader.units)
    sources = [_value_source(document.id, s) for s in reader.sources]
    kept, sources = _used_sources(list(values.values()), sources)
    return FinancialExtract(
        document_id=document.id,
        unit=next(iter(units)) if len(units) == 1 else None,
        periods=list(columns),
        values=kept,
        sources=sources,
        unmatched_rows=reader.unmatched,
        warnings=list(dict.fromkeys(warnings)),
        columns=columns,
        name_year=name_year(document.filename.rpartition(".")[0]),
        company=reader.company,
        name_word=strange_words(document.filename.rpartition(".")[0].replace("_", " "), above=True),
    )


def _value_source(document_id: str, source: Source) -> ValueSource:
    return ValueSource(
        document_id=document_id,
        where=source.where,
        caption=list(source.caption),
        heading=source.heading,
        unit=source.unit,
        notes=source.notes,
    )


def _used_sources(
    values: Sequence[FinancialValue], sources: Sequence[ValueSource]
) -> tuple[list[FinancialValue], list[ValueSource]]:
    """값을 쓴 표만 남기고 번호를 다시 붙인다."""
    used = sorted({v.source for v in values if v.source is not None})
    at = {old: new for new, old in enumerate(used)}
    renumbered = [
        v if v.source is None else v.model_copy(update={"source": at[v.source]}) for v in values
    ]
    return renumbered, [sources[n] for n in used]


def _first_values(
    found: Iterable[FinancialValue], main: set[int]
) -> tuple[dict[tuple[str, str], FinancialValue], list[str]]:
    """같은 계정·기간의 값은 먼저 나온 것을 쓴다. 뒤의 값이 다르면 어느 표가 맞는지 묻는다."""
    values: dict[tuple[str, str], FinancialValue] = {}
    others: dict[tuple[str, str], FinancialValue] = {}
    for v in found:
        first = values.setdefault((v.account, v.period), v)
        if not _is_same(first, v) and not is_part(v.account, first.source, v.source, main):
            others.setdefault((v.account, v.period), v)
    warnings = []
    pairs: dict[tuple[int | None, int | None], list[FinancialValue]] = {}
    for key, other in others.items():
        pairs.setdefault((values[key].source, other.source), []).append(values[key])
    for (source, _), several in pairs.items():
        if source is not None and len(several) >= _MANY:
            named = ", ".join(f"{v.period} {ACCOUNT_LABELS[v.account]}" for v in several)
            other = others[several[0].account, several[0].period]
            warnings.append(
                f"{named} 금액이 두 표에서 다릅니다: 뒤의 표에는 '{other.row_text[:50]}'처럼 적혀 "
                "있습니다. 앞의 값을 썼으니 회사 전체의 값이 맞는지 확인하세요"
            )
    for key, other in others.items():
        first = values[key]
        if first.source is not None and len(pairs[first.source, other.source]) >= _MANY:
            continue
        warnings.append(
            f"{first.period} {ACCOUNT_LABELS[first.account]} 금액이 두 곳에서 다릅니다: "
            f"'{first.row_text[:50]}'의 {plain(first.value)}{_unit_name(first)}, "
            f"'{other.row_text[:50]}'의 {plain(other.value)}{_unit_name(other)}. "
            "앞의 값을 썼으니 회사 전체의 값이 맞는지 확인하세요"
        )
    return values, warnings


def _unit_name(v: FinancialValue) -> str:
    return v.unit.value if v.unit else ""


def _is_same(a: FinancialValue, b: FinancialValue) -> bool:
    """단위를 맞추어 같은 금액인가. 큰 단위로 반올림한 차이는 같은 것으로 본다."""
    if a.unit is None or b.unit is None or a.unit == b.unit:
        return abs(a.value - b.value) <= 1e-6 * max(1.0, abs(a.value))
    scales = a.unit.won_multiplier, b.unit.won_multiplier
    return abs(a.value * scales[0] - b.value * scales[1]) <= max(scales)


def _is_read(d: Dropped, values: dict[tuple[str, str], FinancialValue], period: str | None) -> bool:
    """버린 행의 값을 다른 곳에서 읽었는가. 숫자가 다르면 다른 표의 값이므로 따로 알린다."""
    if period is not None:
        return (d.account, period) in values
    found = {abs(v.value) for (account, _), v in values.items() if account == d.account}
    return bool(found) and (d.quiet or not d.numbers or bool(found & d.numbers))


def _nothing_read(document: Document) -> str:
    """값을 하나도 읽지 못한 까닭. 계정 이름이 있는데 못 읽었으면 그렇게 적는다."""
    for b in document.blocks:
        words = normalize(b.text).split()
        if any(match_account(w) for w in [*(b.cells or ()), *words]) and re.search(r"\d", b.text):
            return (
                f"'{b.text[:60]}'처럼 재무제표 계정은 있지만 금액을 읽을 수 없는 표 모양입니다. "
                "원문을 보고 직접 입력하세요"
            )
    for b in document.blocks:
        if any(match_account(c) for c in b.cells or ()):
            return (
                f"'{b.text[:60]}'처럼 재무제표 계정은 있지만 그 금액을 찾지 못했습니다. "
                "원문을 보고 직접 입력하세요"
            )
    return "재무제표 계정을 찾지 못했습니다"


def _named(periods: Iterable[Period]) -> dict[str, Period]:
    """기간 이름 → 기간. '2025'와 '2025.12.31'처럼 같은 이름이면 한쪽만 아는 월을 채워 둔다."""
    distinct = list(dict.fromkeys(periods))
    name_of = period_namer(distinct)
    out: dict[str, Period] = {}
    for p in distinct:
        old = out.setdefault(name_of(p), p)
        known = {"month": old.month or p.month, "basis": old.basis or p.basis}
        out[name_of(p)] = old.model_copy(update=known)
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
        first = len(reader.sources)
        reader.sources.extend(hidden.sources)
        reader.rows.extend(
            replace(r, source=r.source + first) if r.source >= 0 else r for r in used
        )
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
    if (
        len(mixed := list(dict.fromkeys(r.unit for r in reader.rows if r.unit))) > 1
        and not reader.annotated
    ):
        warnings.append(
            f"한 문서에 금액 단위가 섞여 있습니다: {', '.join(mixed)}. "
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


def _with_years(
    documents: Sequence[dict[str, Period]], warnings: list[str]
) -> list[dict[str, Period]]:
    """해 없이 '당기'로만 적힌 문서에, 다른 문서들에서 하나로 정해지는 해를 붙인다."""
    settled = year_finder(p for columns in documents for p in columns.values())
    out = [{n: settled(p) for n, p in columns.items()} for columns in documents]
    changed = [
        f"{n} → {p.year}"
        for before, after in zip(documents, out, strict=True)
        for n, p in after.items()
        if p.year != before[n].year and p.term is None
    ]
    if changed:
        warnings.append(
            f"해가 적혀 있지 않은 문서의 기간을 다른 문서에 맞추었습니다: {', '.join(changed)}. "
            "같은 해의 자료인지 확인하세요"
        )
    dated = any(p.year for columns in out for p in columns.values())
    left = [n for columns in out for n, p in columns.items() if p.year is None and not p.column]
    if dated and left:
        warnings.append(
            f"어느 해인지 알 수 없는 기간이 있습니다: {', '.join(dict.fromkeys(left))}. "
            "그 값은 다른 기간의 값과 함께 계산하지 않았으니 해를 확인하세요"
        )
    return out


def _years_from_names(
    extracts: Sequence[FinancialExtract],
    documents: Sequence[dict[str, Period]],
    warnings: list[str],
) -> list[dict[str, Period]]:
    """'당기 | 전기'로만 적힌 파일들의 이름에 서로 다른 해가 있으면 같은 해로 합치지 않는다."""

    def undated(columns: dict[str, Period]) -> bool:
        periods = [p for p in columns.values() if not p.column]
        return bool(periods) and all(p.year is None and p.relative is not None for p in periods)

    known = [e.name_year if undated(c) else None for e, c in zip(extracts, documents, strict=True)]
    if len({y for y in known if y}) < 2:
        return list(documents)
    warnings.append(
        "기간이 '당기', '전기'로만 적힌 파일들의 이름에 적힌 해가 서로 다릅니다: "
        f"{', '.join(str(y) for y in sorted({y for y in known if y}))}. "
        "파일 이름의 해를 당기로 보고 나누었으니 해를 확인하세요"
    )
    return [
        {
            n: p.model_copy(update={"year": year - p.relative})
            if year and p.relative is not None
            else p
            for n, p in columns.items()
        }
        for year, columns in zip(known, documents, strict=True)
    ]


def _compare_companies(extracts: Sequence[FinancialExtract], warnings: list[str]) -> bool:
    """문서마다 적힌 회사 이름이 다르면 알리고 True."""
    names = list(dict.fromkeys(e.company for e in extracts if e.company and e.values))
    different = any(a not in b and b not in a for a, b in combinations(names, 2))
    if different:
        warnings.append(
            f"문서마다 적힌 회사 이름이 다릅니다: {', '.join(names)}. "
            "같은 회사의 재무제표가 아니면 함께 계산할 수 없으니 확인하세요"
        )
    return different


def _compare_file_names(extracts: Sequence[FinancialExtract], warnings: list[str]) -> None:
    words = [e.name_word for e in extracts if e.values]
    if different_names(words):
        named = "', '".join(dict.fromkeys(w for w in words if w))
        warnings.append(
            f"파일 이름에 적힌 말이 서로 다릅니다: '{named}'. 같은 회사의 재무제표가 아니면 "
            "함께 계산할 수 없으니 확인하세요"
        )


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
    warnings: list[str] = []
    per_document = _years_from_names(extracts, per_document, warnings)
    per_document = _with_years(per_document, warnings)
    if not _compare_companies(extracts, warnings):
        _compare_file_names(extracts, warnings)
    every = [p for c in per_document for p in c.values()]
    columns, name = _named(every), period_namer(every)
    found: list[FinancialValue] = []
    sources: list[ValueSource] = []
    for e, own in zip(extracts, per_document, strict=True):
        stale = period_warnings(e.periods, e.named_columns())
        warnings.extend(w for w in e.warnings if w not in stale)
        for v in e.values:
            period = name(own[v.period]) if v.period in own else v.period
            source = None if v.source is None else v.source + len(sources)
            update = {"period": period, "unit": v.unit or e.unit, "source": source}
            found.append(v.model_copy(update=update))
        sources.extend(e.sources)
    values, conflicts = _first_values(found, set())
    warnings.extend(conflicts)
    if values:
        warnings.extend(period_warnings(list(columns), columns))
    units = {v.unit for v in values.values()} or {e.unit for e in extracts}
    kept, sources = _used_sources(list(values.values()), sources)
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
        values=kept,
        sources=sources,
        unmatched_rows=[r for e in extracts for r in e.unmatched_rows],
        warnings=list(dict.fromkeys(warnings)),
        columns=columns,
    )
