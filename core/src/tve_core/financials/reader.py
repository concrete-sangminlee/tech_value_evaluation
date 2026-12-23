"""재무제표 문서를 위에서 아래로 읽으며 행마다 기간과 금액 단위를 정한다.

표 행은 제목 행의 열 위치로 기간을 정한다. 빈 칸을 건너뛰고 순서로 맞추면 전기 값이 당기 값이
되기 때문이다. 기간을 확실히 정할 수 없는 값은 까닭과 함께 버린다.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from itertools import combinations, groupby, pairwise

from tve_engine.models import CurrencyUnit

from ..documents.models import Block
from ..evidence.verify import compact, normalize
from .accounts import (
    ENUM_PREFIX,
    LOSS_LABELS,
    join_signs,
    match_account,
    normalize_label,
    parse_number,
)
from .periods import (
    HeaderCell,
    Period,
    has_event_date,
    is_lead_word,
    looks_like_period,
    loose_period,
    one_period,
    scan_header,
)

_UNIT = re.compile(r"단위\s*[:：]?\s*(원|천\s*원|백만\s*원|억\s*원)")
_OTHER_UNIT = re.compile(
    r"단위\s*[:：]?\s*((?:십억|만|조)\s*원|[천백만십억\s]*(?:미국)?\s*(?:달러|불|엔|위안|유로)"
    r"|(?:천|백만)?\s*(?:USD|US\$|JPY|EUR|CNY))"
)
_CELL_UNIT = re.compile(r"[(\[]\s*(원|천원|백만원|억원)\s*[)\]]")
_PERCENT = re.compile(r"^[(]?[△▲−\-]?\s*[\d,.]+\s*%[)]?$")
_TEXT_NOTE = re.compile(r"\((?:주석|주)\s*[\d,\s]*\)|\(\s*\)")
_SMALL = re.compile(r"^\d{1,2}$")
_NOTE_DOT = re.compile(r"^\d{1,2}\.\d{1,2}$")  # 주석 번호 '3.1'
# 금액일 수도 있는 연도 표기: '2025', '20251231', '20년'
_BARE_YEAR = re.compile(r"'?\d{2}\s*년|\d{4}|\d{8}")
# CSV에서 따옴표 없이 쓴 '1,500,000'은 '1 | 500 | 000'으로 나뉜다. 0으로 시작하는 조각으로 알아본다
# 표 이름이 아니라 날짜나 기간을 적은 행의 이름. '결산일'만은 새 표의 제목일 수도 있다
_EVENT_LABEL = re.compile(
    r"(?:총회|확정|보고서?|작성|승인|발행|등록|취득|설립|시작|종료|만료|지급|상환|공시|배당|계약"
    r"|체결|출원|변제|납입|준공|완료|발생|기준|결산|마감)일$|(?:일자|날짜|만기|만료|기한|시기|시점)$"
)
_CLOSING_LABEL = re.compile(r"(?:결산|기준|마감)일자?$")
_SPAN_LABEL = re.compile(r"(?:기간|연도|년도)$")
_SPLIT_AMOUNT = re.compile(r"(?:^|\|)[(△▲\-]?\d{1,3}\|(?:\d{3}\|)*0\d\d\)?(?:\||$)")
# '손익 2025년 실적치 2024년 실적치': 연도마다 같은 말이 붙은 줄은 풀지 못해도 제목이다
_SAME_REMARK = re.compile(
    r"(?:19|20)\d{2}\s*년도?\s*(\S{1,8})(?:\s+\S{1,8})?\s+(?:19|20)\d{2}\s*년도?\s*\1(?:\s|$)"
)
_STATEMENT_TITLE = re.compile(
    r"(?:요약|연결|별도|개별|중간)*"
    r"(재무상태표|대차대조표|(?:포괄)?손익계산서|현금흐름표|자본변동표|제조원가명세서)"
)


def _amount_tokens(tokens: Iterable[str]) -> list[str]:
    """금액 자리에 오는 토큰 (숫자, '-', 백분율)."""
    return [t for t in tokens if parse_number(t) is not None or _PERCENT.match(t)]


# ---------------------------------------------------------------------------
# 읽는 중의 상태
# ---------------------------------------------------------------------------


_Cells = tuple[tuple[int, HeaderCell], ...]
_Columns = Sequence[tuple[int, Period]]


@dataclass(frozen=True)
class _Header:
    """기간 제목. 표에서 읽었으면 열 번호를 알고, 글줄에서 읽었으면 순서만 안다."""

    cells: tuple[tuple[int, HeaderCell], ...] = ()
    width: int = 0  # 제목 행의 칸 수. 0이면 글줄
    shifted: bool = False  # 제목이 합계 칸 위에만 있어 금액 칸과 위치가 어긋난다

    @property
    def known(self) -> bool:
        return any(c.period for _, c in self.cells)

    @property
    def has_note(self) -> bool:
        return any(c.kind == "note" for _, c in self.cells)

    def order(self) -> list[HeaderCell]:
        """왼쪽부터의 금액 열. 병합된 제목이 반복된 칸은 하나로 본다."""
        out: list[HeaderCell] = []
        for _, c in self.cells:
            if c.kind != "note" and not (out and c.period and out[-1] == c):
                out.append(c)
        return out

    def spans(self) -> list[tuple[Period, range]]:
        """기간마다 차지하는 열. 한 기간 아래에 세부·합계 두 열이 있을 수 있다."""
        cells = [c for i, c in enumerate(self.cells) if i == 0 or c[1] != self.cells[i - 1][1]]
        found: list[tuple[Period, int, int | None]] = []
        for n, (start, c) in enumerate(cells):
            # 같은 기간이 떨어져 또 나오면 옆에 놓인 다른 표다 (자산 | 부채)
            if c.period is not None and all(c.period != p for p, _, _ in found):
                found.append((c.period, start, cells[n + 1][0] if n + 1 < len(cells) else None))
        widths = [end - start for _, start, end in found if end is not None]
        # 마지막 기간의 끝은 적혀 있지 않다. 다른 기간보다 넓게 잡으면 제목 없는 증감 열이 섞인다
        last = max(widths, default=self.width + 8)
        return [(p, range(a, b if b is not None else a + last)) for p, a, b in found]


@dataclass
class _Section:
    """읽는 자리: 지금 적용되는 기간 제목과 금액 단위. 시트·표마다, 글줄은 문서 전체에 하나."""

    unit: CurrencyUnit | None = None
    unit_blocked: bool = False  # 다루지 않는 단위(십억원, 달러 등)가 적혀 있다
    header: _Header = field(default_factory=_Header)
    fresh: bool = False  # 제목을 읽은 뒤 아직 금액 행이 없다 (두 줄 제목인지 가린다)
    inherited: bool = False  # 앞 표에서 이어받은 제목
    prefix: str | None = None  # 제목 없는 열 이름 앞에 붙여 다른 표의 열과 섞이지 않게 한다
    count: int = 0  # 제목 없는 글줄 표의 열 수
    dates: tuple[Period, ...] = ()  # 제목 위에 따로 적힌 기수와 날짜
    where: str = ""  # 경고에 쓰는 시트·재무제표 이름
    sheet: bool = False  # 열 번호가 문서 끝까지 같은 뜻인 표 (엑셀 시트, CSV)
    csv: bool = False
    split_amounts: bool = False  # 금액의 쉼표에서 칸이 나뉜 CSV


@dataclass(frozen=True)
class Row:
    """기간이 정해진 값 하나."""

    account: str
    period: Period
    value: float
    label: str
    block: Block
    unit: CurrencyUnit | None
    unit_blocked: bool
    where: str


@dataclass(frozen=True)
class Dropped:
    """기간을 정하지 못해 버린 행."""

    account: str
    period: Period | None
    text: str
    reason: str


def _section_key(block: Block) -> str:
    """표·시트를 구분하는 위치. 글줄이면 빈 문자열."""
    if block.cells is None:
        return ""
    locator = block.anchor.locator
    if locator.startswith("sheet:"):
        return locator.rpartition("!")[0]
    if locator.startswith("line:"):
        return "csv"  # 행마다 다른 표가 아니라 파일 전체가 한 표다
    return re.sub(r"r\d+$", "", locator)


def _strip_unit(text: str) -> str:
    """단위 표시와 그것을 감싼 괄호를 뺀 글."""
    bare = _CELL_UNIT.sub("", _UNIT.sub("", _OTHER_UNIT.sub("", text)))
    return text if bare == text else re.sub(r"[(\[][\s,]*[)\]]", "", bare).strip()


def _row_label(cells: Iterable[str]) -> str:
    """숫자나 기간이 나오기 전까지의 글. 병합된 칸은 같은 글이 반복되므로 한 번만 쓴다."""
    parts: list[str] = []
    for c in cells:
        if not c.strip():
            continue
        if parse_number(c) is not None or one_period(c) is not None:
            break
        if c not in parts:
            parts.append(c)
    return " ".join(parts)


def _split_line(text: str) -> tuple[str, list[str]]:
    """글줄을 계정 이름과 금액 자리의 토큰으로 나눈다."""
    words = _TEXT_NOTE.sub(" ", join_signs(_strip_unit(normalize(text)))).split()
    start = next((n for n, w in enumerate(words) if _amount_tokens([w])), len(words))
    return " ".join(words[:start]), _amount_tokens(words[start:])


def _statement_title(text: str) -> str | None:
    bare = ENUM_PREFIX.sub("", compact(_strip_unit(text)).strip("()[]<>-."))
    m = _STATEMENT_TITLE.fullmatch(bare)
    return m.group(1) if m else None


def _as_period(cell: str) -> Period | None:
    if re.fullmatch(r"\(\s*\d+\s*\)", cell.strip()):
        return None  # '(2025)'는 음수다
    return one_period(_strip_unit(normalize(cell)))


# ---------------------------------------------------------------------------
# 행의 숫자를 기간에 맞추기
# ---------------------------------------------------------------------------

_Assigned = list[tuple[Period, float | None]]  # None이면 한 기간의 금액을 가리지 못했다


def _total(numbers: Sequence[float]) -> float | None:
    """세부·합계 열이 함께 채워진 행의 합계 (오른쪽). 세부보다 작으면 합계인지 알 수 없다."""
    last = numbers[-1]
    return last if all(abs(n) <= abs(last) for n in numbers) else None


def _by_column(spans: Sequence[tuple[Period, range]], cells: Sequence[str]) -> _Assigned:
    out: _Assigned = []
    for period, columns in spans:
        numbers = [
            v for n in columns if n < len(cells) and (v := parse_number(cells[n])) is not None
        ]
        if numbers:
            out.append((period, _total(numbers)))
    return out


def _spread(header: _Header, width: int) -> list[tuple[Period, range]]:
    """제목 칸만 병합되어 금액 행의 칸이 더 많은 표(HWPX): 기간마다 같은 수의 칸을 준다."""
    start = header.cells[0][0] + (1 if header.cells[0][1].kind == "note" else 0)
    periods = [c.period for n, c in header.cells if n >= start]
    each, rest = divmod(width - start, len(periods))
    if header.width - start != len(periods) or None in periods or rest or each < 1:
        return []
    return [
        (p, range(start + i * each, start + (i + 1) * each))
        for i, p in enumerate(periods)
        if p is not None
    ]


def _rate_among(tokens: Sequence[str]) -> bool:
    """'1,908,084 25.0'처럼 금액 사이에 소수로 적은 작은 수(증감률)가 섞였는가."""
    rates = [t for t in tokens if re.fullmatch(r"[(△▲\-]?\d{1,3}\.\d+\)?", t)]
    return 0 < len(rates) < len(tokens) or len(rates) == len(tokens) == 1


def _is_large(tokens: Sequence[str]) -> bool:
    return any(abs(parse_number(t) or 0) >= 10_000 for t in tokens)


def _maybe_note(tokens: Sequence[str]) -> bool:
    """첫 숫자가 주석 번호일 수 있는가: '4', 그리고 정수 금액 앞의 '3.1'."""
    amounts = [t for t in tokens[1:] if not _PERCENT.match(t)]
    whole = not amounts or any("." not in t and parse_number(t) for t in amounts)
    return bool(_SMALL.match(tokens[0]) or (_NOTE_DOT.match(tokens[0]) and whole))


def _by_order(header: _Header, tokens: Sequence[str], noted: bool = False) -> _Assigned | str:
    """열 위치를 모르는 행: 숫자를 순서대로 열에 맞춘다. 맞추는 방법이 하나일 때만 쓴다.

    noted는 주석 번호를 이미 떼어 냈다는 뜻이다.
    """
    written = header.order()
    columns = [c for c in written if c.holds != "text"]  # 비고에는 보통 숫자가 없다
    has_note = header.has_note or noted
    # 앞에서 떼어 볼 주석 번호의 수. 주석 열이 없으면 하나까지만 떼어 본다
    notes = [0]
    while len(notes) < len(tokens) and (has_note or notes == [0]):
        first = tokens[notes[-1]]
        dotted = header.has_note and notes == [0] and _NOTE_DOT.match(first)
        if not (_SMALL.match(first) or dotted):
            break
        notes.append(len(notes))
    unclear = header.has_note and not noted and _maybe_note(tokens)

    found = [
        (n, _in_columns(layout, tokens[n:]))
        for n in (notes if has_note else notes[:1])
        for layout in ([written, columns] if written != columns else [columns])
    ]
    fits = [(n, r) for n, r in found if r]
    if fits and fits[0][0] == 0 and unclear:
        # '4 1,200 1,500'에서 1,500이 4와 1,200의 증감액이 아니면 4는 주석 번호다
        two_years = [bool(c.period) for c in columns] == [True, True, False]
        if not (two_years and _has_change(columns) and "," in tokens[2] and not _is_change(tokens)):
            return "첫 숫자가 주석 번호인지 금액인지 알 수 없어"
        fits = fits[1:]
    if fits:
        same = all(r == fits[0][1] for _, r in fits)
        return fits[0][1] if same else "숫자를 기간에 맞추는 방법이 둘 이상이라"
    for n in notes:
        if n == 0 and unclear:
            continue
        rest = tokens[n:]
        if n and not has_note and (_rate_among(rest) or _is_change(tokens)):
            continue  # '12 15 25.0'의 12는 주석 번호가 아니라 금액이다
        fit = (_in_columns(columns, rest) if n else None) or _with_gaps(columns, rest)
        if fit is not None:
            return fit
    periods = sum(1 for c in columns if c.period)
    amounts = sum(1 for t in tokens if not _PERCENT.match(t))
    if amounts == periods:
        return "빈 칸이 있거나 금액이 아닌 숫자가 섞여 있어 어느 기간의 값인지 알 수 없어"
    kind = "백분율이 아닌 숫자는" if amounts < len(tokens) else "숫자는"
    return f"기간은 {periods}개인데 {kind} {amounts}개라 어느 기간의 값인지 알 수 없어"


def _in_columns(columns: Sequence[HeaderCell], tokens: Sequence[str]) -> _Assigned | None:
    """숫자 수가 제목의 열 수와 같고 열마다 올 수 있는 숫자가 왔을 때의 기간별 금액."""
    if len(tokens) != len(columns):
        return None
    for c, t in zip(columns, tokens, strict=True):
        if c.period and _PERCENT.match(t):
            return None
        if c.holds == "text" and not _SMALL.match(t):
            return None
        if c.holds == "rate" and "," in t and "." not in t and not _PERCENT.match(t):
            return None  # '1,200,000'은 증감률이 아니다. 비율이 빠진 행이다
    if all(c.period for c in columns) and _is_large(tokens) and _rate_among(tokens):
        return None  # 빠진 금액 자리에 비율이 왔을 수 있다
    pairs = zip(columns, tokens, strict=True)
    return [(c.period, n) for c, t in pairs if c.period and (n := parse_number(t)) is not None]


def _is_change(tokens: Sequence[str]) -> bool:
    """셋째 숫자가 앞 두 금액의 차이인가 (제목에 없는 증감액 열)."""
    a, b, c = (abs(parse_number(t) or 0) for t in (*tokens, "", "", "")[:3])
    return c > 0 and abs(abs(a - b) - c) <= 1


def _ends_with_change(tokens: Sequence[str]) -> bool:
    """마지막 숫자가 앞 금액들의 차이인가. 빈 칸은 0으로 보고 뺀 값도 살핀다."""
    if not tokens:
        return False
    *amounts, change = (parse_number(t) or 0 for t in tokens)
    pairs = combinations([*amounts, 0], 2)
    return any(abs(abs(a - b) - abs(change)) <= 1 for a, b in pairs)


def _with_gaps(columns: Sequence[HeaderCell], tokens: Sequence[str]) -> _Assigned | None:
    """비율 칸이 비었거나 제목에 없는 열이 있는 행. 금액이 기간마다 하나로 정해질 때만 준다."""
    periods = [HeaderCell(period=c.period) for c in columns if c.period]
    if any(_PERCENT.match(t) for t in tokens) and len(periods) > 1 and _SMALL.match(tokens[0]):
        return None  # 주석 번호일 수 있다
    if columns[: len(periods)] == periods:
        fit = _without_rates(columns, periods, tokens)
        if fit is None and len(columns) == len(periods) > 1 and len(tokens) == 2 * len(periods):
            return _in_pairs(columns, tokens)
        return fit
    # 금액과 구성비가 번갈아 온다. 끝의 증감 열만 비었거나 '흑자전환'처럼 글로 적힌 행은 읽는다
    end = max(n for n, c in enumerate(columns) if c.period) + (1 if columns[0].period else 0)
    if not end < len(tokens) < len(columns):
        return None
    amounts = [t for c, t in zip(columns, tokens, strict=False) if c.period]
    if _rate_among(amounts) or (_has_change(columns) and _ends_with_change(amounts)):
        return None  # 한 해가 비어 증감액이나 증감률이 그 자리에 왔다
    return _in_columns(columns[: len(tokens)], tokens)


def _has_change(columns: Sequence[HeaderCell]) -> bool:
    """금액일 수 있는 증감 열이 있는가."""
    return any(c.kind == "skip" and not c.holds for c in columns)


def _without_rates(
    columns: Sequence[HeaderCell], periods: Sequence[HeaderCell], tokens: Sequence[str]
) -> _Assigned | None:
    """기간 열 뒤에 증감 열이 오는 표에서 증감률이 빠졌거나 제목에 없는 백분율이 있는 행."""
    amounts = [t for t in tokens if not _PERCENT.match(t)]
    percent = len(amounts) < len(tokens)
    change = _has_change(columns)
    if len(amounts) == len(periods):
        if _rate_among(amounts) and (not percent or _is_large(amounts)):
            return None
        if change and _ends_with_change(amounts):
            return None  # 한 해의 금액이 비고 증감액이 그 자리에 왔다
        return _in_columns(periods, amounts)
    kept = [c for c in columns if c.holds != "rate"]
    if change and (not _ends_with_change(amounts) or _ends_with_change(amounts[:-1])):
        return None
    if change or percent:
        return _in_columns(kept, amounts)
    return None


def _in_pairs(columns: Sequence[HeaderCell], tokens: Sequence[str]) -> _Assigned | None:
    """제목에 없는 열이 기간마다 하나씩 더 있는 행: 금액과 구성비, 또는 세부와 합계."""
    if any(_PERCENT.match(t) for t in tokens):
        shares = {n % 2 for n, t in enumerate(tokens) if _PERCENT.match(t)}
        if len(shares) > 1 or not any(_PERCENT.match(t) for t in tokens[: len(columns)]):
            return None  # '전기, 당기, 증감액, 증감률%'일 수 있다
        return _in_columns(columns, [t for n, t in enumerate(tokens) if n % 2 not in shares])
    if _SMALL.match(tokens[0]) or _rate_among(tokens) or _is_change(tokens):
        return None
    numbers = [n for t in tokens if (n := parse_number(t)) is not None]
    totals = [_total(numbers[i : i + 2]) for i in range(0, len(numbers), 2)]
    if None in totals:
        return None
    return [(c.period, n) for c, n in zip(columns, totals, strict=True) if c.period]


class StatementReader:
    """문서를 위에서 아래로 읽으며 기간·단위를 적용한다."""

    def __init__(self, blocks: Sequence[Block]) -> None:
        self.blocks = blocks
        self.rows: list[Row] = []
        self.periods: list[Period] = []
        self.unmatched: list[str] = []
        self.dropped: list[Dropped] = []
        self.units: list[CurrencyUnit] = []
        self.warnings: list[str] = []
        self._flow = _Section()
        self._tables: dict[str, _Section] = {}
        self._last_table: _Section | None = None
        self._unnamed = 0
        self._title_years: list[int | None] | None = None  # 한 해만 적은 표들의 해

    def read(self) -> StatementReader:
        for page, group in groupby(range(len(self.blocks)), lambda i: self.blocks[i].anchor.page):
            if page is None:
                for i in group:
                    self._block(i)
            else:
                self._page(list(group))
        return self

    def _page(self, span: list[int]) -> None:
        """PDF 한 쪽. 같은 내용이 글줄과 표로 두 번 나오므로 칸 위치를 아는 표 값을 앞세운다."""
        before = len(self.rows)
        states: dict[str, list[_Section]] = {}
        tables: dict[str, list[int]] = {}
        for i in span:
            if self.blocks[i].cells is None:
                self._block(i)
                states.setdefault(compact(self.blocks[i].text), []).append(replace(self._flow))
            else:
                tables.setdefault(_section_key(self.blocks[i]), []).append(i)
        from_text = self.rows[before:]
        del self.rows[before:]
        after = self._flow
        for rows in tables.values():
            self._flow, self._last_table = self._state_of_table(rows, states, after), None
            for i in rows:
                self._block(i)
        self._flow = after
        # 표에서 기간까지 읽은 행은 글줄로 다시 읽지 않는다. 빈 칸 때문에 다른 해의 값이 될 수 있다
        read = {compact(r.block.text) for r in self.rows[before:] if not r.period.column}
        self.rows.extend(r for r in from_text if compact(r.block.text) not in read)

    def _state_of_table(
        self, rows: list[int], states: dict[str, list[_Section]], after: _Section
    ) -> _Section:
        """표의 금액 행과 같은 글줄을 찾아 그 자리의 단위·기간을 쓴다."""
        for i in rows:
            same = states.get(compact(self.blocks[i].text), [])
            if len(same) == 1 and _amount_tokens(self.blocks[i].cells or ()):
                return replace(same[0])
        every = [s for group in states.values() for s in group]
        if any((s.unit, s.header) != (after.unit, after.header) for s in every if s.unit):
            return _Section(where=after.where)
        return replace(after)

    def _block(self, i: int) -> None:
        block = self.blocks[i]
        section = self._enter(block)
        text = normalize(block.text)
        row_unit = self._read_unit(section, block, text)
        if (title := _statement_title(text)) is not None:
            self._start_statement(section, text, title)
        elif not self._read_header(section, i):
            self._read_amounts(row_unit or section, section, block)

    def _enter(self, block: Block) -> _Section:
        key = _section_key(block)
        if not key:
            return self._flow
        if key not in self._tables:
            if key == "csv":
                split = any(_SPLIT_AMOUNT.search("|".join(b.cells or ())) for b in self.blocks)
                self._tables[key] = _Section(sheet=True, csv=True, split_amounts=split)
            elif key.startswith("sheet:"):
                self._tables[key] = _Section(where=f"'{key[6:]}' 시트", sheet=True)
            else:
                section = replace(self._flow)
                last = self._last_table
                if (
                    last
                    and not section.header.known
                    and last.header.width == len(block.cells or ())
                ):
                    section.header, section.inherited = last.header, True  # 나뉜 표의 뒷부분
                self._tables[key] = section
        self._last_table = self._tables[key]
        return self._tables[key]

    def _start_statement(self, section: _Section, text: str, title: str) -> None:
        """재무제표 이름 줄. 앞 재무제표의 단위를 이어 쓰지 않는다."""
        has_unit = _UNIT.search(text) or _OTHER_UNIT.search(text)
        for s in (section,) if section.sheet else (section, self._flow):
            s.where = f"{s.where} {title}".strip() if s.sheet and title not in s.where else title
            if not has_unit:
                s.unit, s.unit_blocked = None, False
            s.dates = ()
        self._last_table = None

    # ----- 단위 ----------------------------------------------------------------

    def _read_unit(self, section: _Section, block: Block, text: str) -> _Section | None:
        """단위 표시를 적용한다. 금액 행에 적힌 단위는 그 행에만 쓰도록 따로 돌려준다."""
        m = _UNIT.search(text) or _OTHER_UNIT.search(text)
        if m is None:
            return None
        name = compact(m.group(1))
        unit = CurrencyUnit(name) if name in {u.value for u in CurrencyUnit} else None
        rest = block.cells if block.cells is not None else text[m.end() :].split()
        label = _strip_unit(_row_label(block.cells or [text[: m.start()] + ")"])).strip("() ")
        if label and any(parse_number(c) is not None and one_period(c) is None for c in rest):
            return replace(section, unit=unit, unit_blocked=unit is None)
        if "주당" in text:
            return None  # '주당순이익 (단위: 원)'은 표 전체의 단위가 아니다
        self._set_unit(section, unit)
        if unit is None:
            self.warnings.append(
                f"'{name}' 단위는 읽지 못합니다. 원, 천원, 백만원, 억원으로 적은 표를 쓰세요"
            )
        return None

    def _set_unit(self, section: _Section, unit: CurrencyUnit | None) -> None:
        for s in (section,) if section.sheet else (section, self._flow):
            s.unit, s.unit_blocked = unit, unit is None
        if unit is not None:
            self.units.append(unit)

    # ----- 기간 제목 -------------------------------------------------------------

    def _read_header(self, section: _Section, i: int) -> bool:
        block = self.blocks[i]
        text = normalize(block.text)
        found = (
            self._text_header(section, i, text)
            if block.cells is None
            else self._cell_header(section, i, block.cells)
        )
        if found and (m := _CELL_UNIT.search(_UNIT.sub("", text))):
            self._set_unit(section, CurrencyUnit(m.group(1)))
        return found

    def _forget_header(self, section: _Section, text: str) -> None:
        """기간을 알 수 없는 새 제목: 그 아래 값에 앞 표의 기간을 붙이지 않는다."""
        if section.header.known:
            self.warnings.append(
                f"'{text[:40]}' 행부터는 어느 기간의 값인지 알 수 없어 앞 표의 기간을 쓰지 "
                "않았습니다. 그 아래 값은 원문을 보고 직접 입력하세요"
            )
        self._set_header(section, _Header())

    def _bare_header(
        self, section: _Section, columns: _Columns, text: str, maybe_title: bool = True
    ) -> bool:
        """'손익 | 2024 | 2025'처럼 제목 낱말 없이 연도만 있는 행을 가린다.

        둘째 표의 제목일 수도, '종업원 | 2010 | 1995' 같은 금액 행일 수도 있다. 새 제목으로 써도
        되면 True. 앞 표의 기간을 계속 쓰면 틀린 해가 될 수 있을 때는 그 기간도 지운다.
        maybe_title이 False면 금액일 가능성이 커서 새 제목으로는 쓰지 않는다.
        """
        old = [(n, c.period) for n, c in section.header.cells if c.period]
        if [(n, p.year) for n, p in columns] == [(n, p.year) for n, p in old]:
            return maybe_title  # 같은 제목이 되풀이되었다
        years = [year for year, _ in groupby(p.year or 0 for _, p in columns)]
        steps = {b - a for a, b in pairwise(years)}
        known = [p.year for _, p in old if p.year]
        far = known and (min(years) < min(known) - 5 or max(years) > max(known) + 5)
        if steps in ({1}, {-1}) and not far:
            if not maybe_title:
                self._forget_header(section, text)
            elif old:
                self.warnings.append(
                    f"'{text[:40]}' 행을 새 기간 제목으로 보았습니다. 금액을 적은 행이면 그 아래 "
                    "값의 기간이 틀릴 수 있으니 확인하세요"
                )
            return maybe_title
        near = known and min(known) - 5 <= min(years) and max(years) <= max(known) + 1
        if near and all(abs(step) <= 3 for step in steps):
            self._forget_header(section, text)
        elif len(set(years)) > 1:
            self._keep_header(section, text)
        return False

    def _keep_header(self, section: _Section, text: str) -> None:
        if section.header.known:
            self.warnings.append(
                f"'{text[:40]}' 행은 기간 제목이 아니라고 보고 앞 표의 기간을 이어 썼습니다. "
                "새 표의 제목이면 그 아래 값의 기간을 확인하세요"
            )

    def _dated_row(
        self, section: _Section, label: str, columns: _Columns, text: str, only_periods: bool
    ) -> bool | None:
        """'결산일 2025.12.31 2024.12.31'처럼 제목 낱말 없이 연도나 날짜가 나란한 줄을 가린다.

        새 기간 제목이 아니면 True(앞 제목을 보충하는 줄) 또는 False(제목과 무관한 행),
        새 제목일 수 있으면 None.
        """
        if has_event_date(text):
            return False
        old = [(n, c.period) for n, c in section.header.cells if c.period]
        if any(p.year is None for _, p in columns):
            return None
        label = compact(label)
        dated = _EVENT_LABEL.search(label) or _SPAN_LABEL.search(label)
        pairs = list(zip([p for _, p in old], [p for _, p in columns], strict=False))
        # '당기 | 전기' 아래의 '회계기간 | 2025.1.1~12.31 | ...'도 같은 기간을 풀어 적은 것이다
        same = len(old) == len(columns) and all(
            a.year == b.year or (dated and a.year is None and not a.column) for a, b in pairs
        )
        alike = all((a.note, a.basis) == (b.note, b.basis) for a, b in pairs)
        if same and only_periods and (dated or (section.fresh and alike)):
            if not _EVENT_LABEL.search(label) or _CLOSING_LABEL.search(label):
                dates = iter([b for _, b in pairs])
                cells = tuple(
                    (n, _closed(c, next(dates), section.fresh) if c.period else c)
                    for n, c in section.header.cells
                )
                section.header = replace(section.header, cells=cells)
            return True
        if _EVENT_LABEL.search(label) and not _CLOSING_LABEL.search(label):
            self._keep_header(section, text)
            return False
        return None

    def _written_title(self, section: _Section, columns: _Columns, text: str) -> bool:
        """'손익 2024년 2025년'처럼 '년'이나 월을 적은 줄을 새 기간 제목으로 써도 되는가."""
        known = [c.period.year for _, c in section.header.cells if c.period and c.period.year]
        years = [p.year for _, p in columns if p.year]
        gap = max((abs(b - a) for a, b in pairwise(years)), default=0)
        if gap > 1 and len({p.month for _, p in columns}) > 1:
            self._keep_header(section, text)  # '과제 수행 2023.04 2025.03'
            return False
        if gap > 3 and section.header.known:
            self._forget_header(section, text)  # '시장 규모 전망 2024년 2028년'
            return False
        if known and years and max(years) > max(known):
            self.warnings.append(
                f"'{text[:40]}' 행을 새 기간 제목으로 보았습니다. 날짜를 적은 행이면 그 아래 "
                "값의 기간이 틀릴 수 있으니 확인하세요"
            )
        return True

    def _single_year(self, section: _Section, i: int, column: tuple[int, Period]) -> None:
        """'손익 | 2024년'처럼 연도 하나만 적힌 줄. 한 해만 적은 새 표의 제목이면 기간을 지운다.

        '작성일 | 2026.01.15' 같은 줄도 있으므로, 아래 행의 금액이 앞 표보다 적을 때만 새 표로 본다.
        """
        old = [(n, c.period) for n, c in section.header.cells if c.period]
        years = [p.year for _, p in old if p.year]
        year = column[1].year
        if not year or not years or not min(years) - 5 <= year <= max(years) + 5:
            return
        same = [(n, p.year) for n, p in old]
        if self.blocks[i].cells is not None and (column[0], year) in same:
            return  # 같은 열이 같은 해다
        if same != [(column[0], year)] and self._fewer_amounts_below(i, [n for n, _ in old]):
            self._forget_header(section, normalize(self.blocks[i].text))

    def _fewer_amounts_below(self, i: int, columns: list[int]) -> bool:
        """아래 첫 계정 행에 앞 표의 기간 열이 모두 채워져 있지는 않은가."""
        for block in self.blocks[i + 1 : i + 6]:
            if _section_key(block) != _section_key(self.blocks[i]):
                return False
            if block.cells is not None:
                cells = [normalize(c) for c in block.cells]
                label = _row_label(cells)
                count = sum(1 for n in columns if n < len(cells) and _amount_tokens([cells[n]]))
                titles = [scan_header(c) for c in cells if c]
            else:
                label, tokens = _split_line(block.text)
                while len(tokens) > 1 and _SMALL.match(tokens[0]):
                    tokens = tokens[1:]
                count, titles = len(tokens), [scan_header(normalize(block.text))]
            if match_account(label) is not None and count:
                return count < len(columns)
            if all(titles):
                return True  # '금액 | 구성비'처럼 제목이 한 줄 더 있다
        return False

    def _repeats_year(self, section: _Section, i: int) -> bool:
        """'주요 손익 | 2025.12.31': 한 해만 적은 표의 제목인가.

        '준공 | 2019년'일 수도 있으므로 앞 표나 다른 표의 제목에 같은 해가 있을 때만 믿는다.
        """
        known = section.header.known and not section.inherited
        if known or (period := self._one_period_title(i)) is None:
            return False
        if period.year is None or any(p.year == period.year for p in self.periods):
            return True
        if self._title_years is None:
            titles = (self._one_period_title(n) for n in range(len(self.blocks)))
            self._title_years = [p.year for p in titles if p]
        return self._title_years.count(period.year) > 1

    def _one_period_title(self, i: int) -> Period | None:
        """기간이 하나 적혀 있고 바로 아래에 그 열의 금액이 오는 표 행이면 그 기간."""
        block = self.blocks[i]
        cells = [normalize(c) for c in block.cells or ()]
        found = [(n, p) for n, c in enumerate(cells) if n and (p := _as_period(c))]
        label = compact(_row_label(cells))
        if len(found) != 1 or _EVENT_LABEL.search(label) or _SPAN_LABEL.search(label):
            return None
        if match_account(label) or has_event_date(block.text):
            return None
        for below in self.blocks[i + 1 : i + 3]:
            if below.cells is None or _section_key(below) != _section_key(block):
                break
            cells = [normalize(c) for c in below.cells]
            if match_account(_row_label(cells)) is not None:
                amounts = cells[found[0][0] :]
                return found[0][1] if any(parse_number(c) is not None for c in amounts) else None
            if not all(scan_header(c) for c in cells if c):
                break  # '금액 | 구성비' 줄이 아니다
        return None

    def _set_header(self, section: _Section, header: _Header) -> None:
        found = _with_years(_openings(header.cells), section.header.cells)
        cells = tuple((n, _dated(c, section.dates)) for n, c in found)
        section.header, section.fresh, section.inherited = replace(header, cells=cells), True, False
        section.prefix, section.count = None, 0

    @staticmethod
    def _keep_date(section: _Section, period: Period | None) -> bool:
        """'제 10 기 2025년 12월 31일 현재' 줄이면 뒤에 오는 '제 10 기' 열에 쓰려고 적어 둔다."""
        if period is None or period.year is None:
            return False
        if period.term is None and period.relative is None:
            return False
        section.dates = (*section.dates, period)
        return True

    def _text_header(self, section: _Section, i: int, text: str) -> bool:
        text = _strip_unit(text)
        lead = is_lead_word(text.split()[0]) if text else False
        scanned = scan_header(text)
        if scanned is None and lead:
            if looks_like_period(text) or not _amount_tokens(text.split()):
                self._forget_header(section, text)
                return True
            return False
        if scanned is None:
            prefix, scanned = _headed(text)
            if scanned is None:
                remark = loose_period(" ".join(text.split()[-2:]))
                if _SAME_REMARK.search(text):
                    self._forget_header(section, text)
                elif remark:  # '손익 2024년 비교분'
                    self._single_year(section, i, (0, remark))
                return False
            columns = [c for c in scanned if c.kind != "word"]
            years = [(n, c.period) for n, c in enumerate(columns) if c.period]
            if len(columns) == 1:
                self._single_year(section, i, years[0])
                return False
            only_periods = len(years) == len(columns)
            if (known := self._dated_row(section, prefix, years, text, only_periods)) is not None:
                return known
            numbers = [w for w in text[len(prefix) :].split() if re.search(r"\d", w)]
            if numbers and all(_BARE_YEAR.fullmatch(w.strip("()△▲-−")) for w in numbers):
                if match_account(prefix):
                    return False
                # '종업원 1인당 매출 2010 1995', '기타포괄손익 (2030) (1998)'은 금액이다
                amounts = re.search(r"\d", ENUM_PREFIX.sub("", prefix)) or any(
                    not _BARE_YEAR.fullmatch(w) for w in numbers
                )
                if not self._bare_header(section, years, text, not amounts):
                    return False
            elif not self._written_title(section, years, text):
                return False
        columns = [c for c in scanned if c.kind != "word"]
        periods = [c for c in columns if c.period]
        if not periods:
            if section.fresh and not section.header.width:
                self._text_shares(section, scanned, text)
            return bool(scanned)  # '과목 금액 금액'
        if all(c.period and c.period.only_basis for c in periods):
            if len(periods) == 1:
                return False
            if not section.fresh or len(periods) != len(section.header.order()):
                self._forget_header(section, text)  # 해마다 연결·별도 두 열이면 짝을 알 수 없다
                return True
            above = iter([c for _, c in section.header.cells if c.period])
            columns = [_noted(next(above), c) for c in periods]
        only = periods[0].period if len(columns) == 1 and not lead else None
        if only and self._keep_date(section, only):
            return False  # '제 10 기 2025년 12월 31일 현재'
        if only and has_event_date(text):
            return False  # 제목 앞에 홀로 적힌 작성일
        if only and section.header.known:
            if not re.fullmatch(r"\d{4}", text):  # 숫자만 있으면 쪽 번호일 수 있다
                self._single_year(section, i, (0, only))
            return False  # 표 사이에 홀로 적힌 날짜
        old = [c for _, c in section.header.cells]
        if section.fresh and len(periods) == sum(1 for c in old if c.period):
            # 둘째 제목 줄: 첫 줄에 적힌 주석 열과 반기 표시를 잇는다
            above = iter([c for c in old if c.period])
            columns = [_noted(c, next(above)) if c.period else c for c in columns]
            if columns == periods:
                below = iter(columns)  # 둘째 줄에 기간만 있으면 첫 줄의 증감률 열도 그대로 있다
                columns = [next(below) if c.period else c for c in old]
            if section.header.has_note and all(c.kind != "note" for c in columns):
                columns.insert(0, HeaderCell(kind="note"))
        self._set_header(section, _Header(cells=tuple(enumerate(columns))))
        return True

    def _text_shares(self, section: _Section, scanned: list[HeaderCell], text: str) -> None:
        """기간 제목 아래의 '금액 구성비 금액 구성비' 줄: 기간마다 구성비 열이 있다고 적어 둔다."""
        cells = [c for _, c in section.header.cells]
        if (count := sum(1 for c in cells if c.period)) == 0:
            return
        scanned = [c for c in scanned if c.holds != "label" and c.kind != "note"]
        kinds, more = [c.kind for c in scanned[: 2 * count]], scanned[2 * count :]
        share = HeaderCell(kind="skip", holds="rate")
        if kinds == ["word", "skip"] * count:
            pairs = [[c, share] if c.period else [c] for c in cells]
        elif kinds == ["skip", "word"] * count:
            pairs = [[share, c] if c.period else [c] for c in cells]
        else:
            return
        columns = [c for pair in pairs for c in pair]
        changes = any(c.kind == "skip" and c.holds != "text" for c in cells)
        if any(c.kind == "word" for c in more) and not changes:
            self._forget_header(section, text)  # 제목에 적힌 기간보다 '금액' 열이 많다
            return
        if more:  # '증감' 아래에 '금액 비율'처럼 다시 나뉜 열
            last = max(n for n, c in enumerate(columns) if c.period or c is share)
            remark = [c for c in columns[last + 1 :] if c.holds == "text"]
            below = [c if c.kind == "skip" else HeaderCell(kind="skip") for c in more]
            columns = columns[: last + 1] + [c for c in below if c.holds != "text"] + remark
        section.header = replace(section.header, cells=tuple(enumerate(columns)))

    def _cell_header(self, section: _Section, i: int, raw: tuple[str, ...]) -> bool:
        cells = [_strip_unit(normalize(c)) for c in raw]
        filled = [n for n, c in enumerate(cells) if c]
        if len(filled) == 1 and (p := _as_period(cells[filled[0]])) and self._keep_date(section, p):
            if filled[0]:
                self._single_year(section, i, (filled[0], p))
            return False
        read: Callable[[str], Period | None] = _as_period
        if is_lead_word(cells[0]) and all(
            re.fullmatch(r"\((?:19|20)\d\d\)|", c) for c in cells[1:]
        ):
            read = one_period  # '과목 | (2025) | (2024)'의 괄호는 음수 표시가 아니다
        periods = {n: p for n, c in enumerate(raw) if n and (p := read(c))}
        numbers = [n for n in filled if n not in periods and parse_number(raw[n]) is not None]
        label = _row_label(cells)
        if not filled or numbers or match_account(label) is not None:
            return False
        kinds_of = {n: {s.kind for s in scan_header(c) or []} for n, c in enumerate(cells)}
        titled = is_lead_word(cells[0]) or _statement_title(cells[0]) is not None
        loose = {
            n: p
            for n, c in enumerate(cells)
            if n and n not in periods and scan_header(c) is None and (p := loose_period(c))
        }
        dated = len(periods) + len(loose)
        if dated and not titled:
            # '손익 | 주석 | 2024년 | 구성비'는 제목이지만 '작성일 | 2026.01.15 | 비고'는 아니다
            titled = any(
                n and kinds & {"note", "skip"} and (dated > 1 or cells[n] != "비고")
                for n, kinds in kinds_of.items()
            )
        lead = filled[0] > 0 or titled
        if titled or dated > 1:
            periods |= loose
        if not periods and len(loose) == 1 and not titled and section.header.known:
            self._single_year(section, i, *loose.items())
            return False
        if not periods:
            return len(filled) > 1 and lead and self._sub_header(section, cells)
        text = " ".join(c for c in cells if c)
        bare = all(_BARE_YEAR.fullmatch(cells[n]) for n in periods)
        if not lead and len(periods) > 1:
            only_periods = len(filled) == len(periods) + 1
            years = sorted(periods.items())
            if (known := self._dated_row(section, label, years, text, only_periods)) is not None:
                return known
            if not bare and not self._written_title(section, years, text):
                return False
        if not lead and (len(periods) == 1 or bare):
            # '작성일 | 2026.01.15', '종업원 | 2010 | 1995'
            columns = sorted(periods.items())
            counted = re.search(r"\d", ENUM_PREFIX.sub("", label))  # '종업원 1인당 매출'
            if len(periods) == 1:
                if not self._repeats_year(section, i):
                    self._single_year(section, i, columns[0])
                    return False
                titled = True
            elif (
                section.header.known or (bare and len(cells[columns[0][0]]) != 4)
            ) and not self._bare_header(section, columns, text, not counted):
                return False
        if (
            not titled
            and len(periods) == 1
            and section.header.known
            and any(c and n not in periods and scan_header(c) is None for n, c in enumerate(cells))
        ):
            self._forget_header(section, text)  # '(빈칸) | 이하 재무상태 | 2025년 기준'
            return True
        old = dict(section.header.cells) if section.fresh and section.header.width else {}
        found: list[tuple[int, HeaderCell]] = []
        for n, c in enumerate(cells):
            kinds = kinds_of[n]
            if n in periods:
                column = HeaderCell(period=periods[n])
                if n in loose:
                    self.warnings.append(
                        f"'{c}' 열은 '{periods[n].note}'의 뜻을 알 수 없어 직전 연도 값으로 스스로 "
                        "고르지 않았습니다. 한 해 전체의 결산값이면 기간을 직접 지정하세요"
                    )
                found.append((n, _noted(column, old[n]) if n in old else column))
            elif "note" in kinds or (not c and n in old and old[n].kind == "note"):
                found.append((n, HeaderCell(kind="note")))
            elif c and (n > min(periods) or (n and looks_like_period(c))):
                skips = [s for s in scan_header(c) or [] if s.kind == "skip"]
                found.append((n, skips[0] if len(skips) == 1 else HeaderCell(kind="skip")))
                if looks_like_period(c) and "skip" not in kinds:
                    self.warnings.append(f"'{c}' 열은 어느 기간인지 알 수 없어 읽지 않았습니다")
        header = _Header(cells=tuple(found), width=len(cells))
        self._set_header(section, replace(header, shifted=self._is_shifted(header, i)))
        return True

    def _is_shifted(self, header: _Header, i: int) -> bool:
        """제목 없는 왼쪽 칸에 금액이 있으면 기간 제목이 합계 칸 위에만 적힌 표다."""
        spans = header.spans()
        if all(len(columns) == 1 for _, columns in spans):
            return False
        known = {n for n, _ in header.cells}
        for block in self.blocks[i + 1 :]:
            cells = block.cells
            if cells is None or _section_key(block) != _section_key(self.blocks[i]):
                break
            if sum(1 for c in cells[1:] if _as_period(c)) > 1:
                break
            left = [c for n, c in enumerate(cells[: spans[0][1].start]) if n and n not in known]
            if any(abs(parse_number(c) or 0) >= 100 for c in left):  # 작은 수는 주석 번호다
                return True
        return False

    def _sub_header(self, section: _Section, cells: list[str]) -> bool:
        """기간이 없는 제목 줄. '금액 | 구성비'면 기간 아래에 적용하고, 못 풀면 기간을 지운다."""
        scans = {n: scan_header(c) for n, c in enumerate(cells) if c}
        kinds = {n: s[0] for n, s in scans.items() if s and len(s) == 1}
        solved = len(kinds) == len(scans)
        if not solved and not cells[0] and not any(looks_like_period(c) for c in cells):
            return False  # 라벨 없이 글만 있는 행
        if solved and section.header.known and not section.inherited:
            if section.header.width:
                self._apply_sub_header(section, kinds)
            return True
        columns = tuple((n, c) for n, c in kinds.items() if c.kind in ("note", "skip"))
        self._forget_header(section, " ".join(c for c in cells if c))
        self._set_header(section, _Header(cells=columns, width=len(cells)))
        return True

    def _apply_sub_header(self, section: _Section, kinds: dict[int, HeaderCell]) -> None:
        columns = dict(section.header.cells)
        spans = section.header.spans()
        for n, c in kinds.items():
            for period, span in spans:
                if n not in span:
                    continue
                if c.kind in ("note", "skip"):
                    if n == span.start and len(span) > 1:
                        columns[n + 1] = columns[n]  # 구성비가 금액보다 앞에 있다
                    columns[n] = HeaderCell(kind=c.kind)
                elif c.period is not None and c.period.only_basis:
                    columns[n] = _noted(HeaderCell(period=period), c)
                elif c.period is not None and not period.note:
                    noted = _noted(HeaderCell(period=period), c)
                    for at, old in list(columns.items()):
                        if old.period == period:
                            columns[at] = noted
        header = replace(section.header, cells=tuple(sorted(columns.items())))
        self._set_header(section, header)

    # ----- 금액 행 ---------------------------------------------------------------

    def _read_amounts(self, unit: _Section, section: _Section, block: Block) -> None:
        if block.cells is not None:
            cells: list[str] | None = [normalize(c) for c in block.cells]
            label = _row_label(cells or ())
            tokens = _amount_tokens(cells or ())
        else:
            cells, (label, tokens) = None, _split_line(block.text)
        if all(parse_number(t) is None for t in tokens):
            return
        account = match_account(label) if label else None
        if account is None:
            if label:
                self.unmatched.append(block.text)
            return
        section.fresh = False
        self.periods.extend(c.period for _, c in section.header.cells if c.period)
        noted = cells is None and re.search(r"\d,?$", label) is not None  # '매출액 5, 6 1,200 900'
        assigned = self._assign(section, cells, tokens, noted)
        if isinstance(assigned, str):
            self.dropped.append(Dropped(account, None, block.text, assigned))
            return
        columns = [c for c in section.header.order() if c.holds != "text"]
        if cells is None and tokens[-1] in {"-", "−", "–"} and columns:
            count = sum(1 for c in columns if c.period)
            if columns[-1].kind == "skip" and len(assigned) == count and len(tokens) < len(columns):
                self.warnings.append(
                    f"'{block.text[:60]}' 행의 끝 '-'를 금액 0으로 읽었습니다. 증감 열의 표시이고 "
                    "한 해의 금액이 빈 것이면 기간이 틀리니 확인하세요"
                )
        loss_label = normalize_label(label) in LOSS_LABELS
        for period, number in assigned:
            if number is None:
                reason = "한 기간에 금액이 둘 이상이고 어느 것이 합계인지 알 수 없어"
                self.dropped.append(Dropped(account, period, block.text, reason))
                continue
            value = -abs(number) if loss_label and number > 0 else number
            row = (account, period, value, label, block)
            self.rows.append(Row(*row, unit.unit, unit.unit_blocked, section.where))

    def _assign(
        self, section: _Section, cells: list[str] | None, tokens: list[str], noted: bool
    ) -> _Assigned | str:
        """행의 숫자를 기간에 맞춘다. 확실하지 않으면 까닭을 돌려준다."""
        header = section.header
        if section.split_amounts and cells is not None:
            return "금액의 쉼표에서 칸이 나뉘어 있어 (금액을 따옴표로 묶어 저장하세요)"
        if not header.known:
            return self._unnamed_columns(section, cells, tokens)
        if header.shifted:
            return "기간 제목이 금액 칸과 어긋나 있어"
        if cells is None or not header.width:
            return _by_order(header, tokens, noted)
        # 엑셀은 행 끝의 빈 칸이 잘려 있어 칸 수가 달라도 열 번호가 맞는다
        if section.sheet or len(cells) == header.width:
            spans = header.spans()
            end = max(header.width, header.cells[-1][0] + 1, *(s.stop for _, s in spans))
            if section.csv and any(parse_number(c) is not None for c in cells[end:]):
                return "제목 행보다 칸이 많아"  # 금액의 쉼표에서 나뉘었을 수 있다
            return _by_column(spans, cells)
        ordered = _by_order(header, tokens)
        spread = _by_column(_spread(header, len(cells)), cells)
        if not spread or spread == ordered:
            return ordered
        if isinstance(ordered, str):
            return spread
        return "제목 행과 칸 수가 달라 어느 기간의 값인지 알 수 없어"

    def _unnamed_columns(
        self, section: _Section, cells: list[str] | None, tokens: list[str]
    ) -> _Assigned | str:
        """기간 제목을 모르는 표: 열 번호를 이름으로 쓴다."""
        if section.prefix is None:
            self._unnamed += 1
            section.prefix = f"표{self._unnamed} " if self._unnamed > 1 else ""
        if cells is None:
            section.count = section.count or len(tokens)
            if len(tokens) != section.count:
                return "앞 행과 숫자 수가 달라 어느 열의 값인지 알 수 없어"
            numbered = list(enumerate(tokens, start=1))
        else:
            known = {n for n, _ in section.header.cells}
            numbered = [(n, c) for n, c in enumerate(cells) if n and n not in known]
        out: _Assigned = []
        for n, token in numbered:
            if (number := parse_number(token)) is not None:
                period = Period(column=f"{section.prefix}열{n}")
                self.periods.append(period)
                out.append((period, number))
        return out


def _headed(text: str) -> tuple[str, list[HeaderCell] | None]:
    """'손익 현황 2024년 2025년'처럼 모르는 말로 시작하는 제목 줄: 앞의 말과 나머지의 열."""
    words = text.split()
    if looks_like_period(text) and len(words) <= 24:
        for n in range(1, len(words)):
            scanned = scan_header(" ".join(words[n:]))
            if scanned and any(c.period for c in scanned):
                return " ".join(words[:n]), scanned
    return "", None


def _openings(cells: _Cells) -> _Cells:
    """말일로 적은 열 사이의 '2024.01.01'은 그해 결산이 아니라 기초 잔액이다.

    모든 열이 1일이면 엑셀이 '2025년'이나 '2025년 12월'을 날짜로 저장한 것이라 그대로 둔다.
    """
    dated = [c.period for _, c in cells if c.period and c.period.month and not c.period.note]
    mixed = any(p.first_day for p in dated) and not all(p.first_day for p in dated)

    def plain(p: Period) -> Period:
        note = "기초" if mixed and p.first_day and not p.note else p.note
        return p.model_copy(update={"note": note, "first_day": False})

    return tuple((n, HeaderCell(period=plain(c.period)) if c.period else c) for n, c in cells)


def _with_years(cells: _Cells, above: _Cells) -> _Cells:
    """연도 제목 아래 같은 열에 '당기 | 전기'가 다시 나오면 그 연도를 쓴다."""
    old = {n: c.period for n, c in above if c.period}
    new = {n: c.period for n, c in cells if c.period}
    dates: dict[int, dict[str, int | None]] = {}
    current = False  # '전기 | 전전기'만 있으면 위 제목과 다른 해다
    newest = set()  # 같은 열을 견주어 정한 당기의 해. 하나로 모여야 믿는다
    for n, p in new.items():
        o = old.get(n)
        if o is None or not o.year or o.note or p.note or p.year or p.term or p.relative is None:
            return cells
        newest.add(o.year + p.relative)
        current = current or p.relative == 0
        dates[n] = {"year": o.year, "month": o.month}
    if len(new) < 2 or len(new) != len(old) or len(newest) != 1 or not current:
        return cells
    return tuple(
        (n, HeaderCell(period=c.period.model_copy(update=dates[n])) if c.period else c)
        for n, c in cells
    )


def _noted(column: HeaderCell, other: HeaderCell) -> HeaderCell:
    """other에 적힌 반기·분기와 연결·별도 표시를 column의 기간에 옮긴다."""
    if column.period is None or other.period is None:
        return column
    own, more = column.period, other.period
    marks = {"note": own.note or more.note, "basis": own.basis or more.basis}
    return HeaderCell(period=own.model_copy(update=marks))


def _closed(column: HeaderCell, date: Period, unread: bool) -> HeaderCell:
    """기간 열에 결산일 행에 적힌 해와 월을 채운다."""
    p = column.period
    if p is None or (p.year is None and not unread):
        return column  # 이미 '당기'로 읽은 금액이 있으면 이름을 바꾸지 않는다
    dates = {"year": p.year or date.year, "month": p.month or date.month}
    return HeaderCell(period=p.model_copy(update=dates))


def _dated(column: HeaderCell, dates: Sequence[Period]) -> HeaderCell:
    """기수만 적힌 열에 제목 위에서 읽은 날짜를 채운다."""
    p = column.period
    if p is None or p.year is not None:
        return column
    same = {d for d in dates if (d.term, d.relative) == (p.term, p.relative)}
    if len(same) != 1:
        return column
    d = same.pop()
    period = p.model_copy(update={"year": d.year, "month": d.month, "note": p.note or d.note})
    return HeaderCell(period=period)
