"""재무제표 문서를 위에서 아래로 읽으며 행마다 기간과 금액 단위를 정한다.

표 행은 제목 행의 열 위치로 기간을 정한다. 빈 칸을 건너뛰고 순서로 맞추면 전기 값이 당기 값이
되기 때문이다. 기간을 확실히 정할 수 없는 값은 까닭과 함께 버린다.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from itertools import groupby, pairwise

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


def _by_order(header: _Header, tokens: Sequence[str], noted: bool = False) -> _Assigned | str:
    """열 위치를 모르는 행: 숫자 수가 기간 수와 맞을 때만 순서대로 준다.

    noted는 주석 번호를 이미 떼어 냈다는 뜻이다.
    """
    columns = header.order()
    periods = [c for c in columns if c.period is not None]
    tokens = list(tokens)
    if len(tokens) != len(columns):
        if any(_PERCENT.match(t) for t in tokens):
            return _by_order_with_percent(columns, tokens)
        if columns[: len(periods)] == periods:
            if len(tokens) == len(periods) and _rate_among(tokens):
                return "빠진 숫자가 금액인지 비율인지 알 수 없어"
            columns = periods  # 끝의 증감률처럼 숫자로 읽지 않는 열이 빠진 행
        if header.has_note and _NOTE_DOT.match(tokens[0]) and len(tokens) == len(columns) + 1:
            tokens, noted = tokens[1:], True
    # 앞에 온 한두 자리 수는 주석 번호일 수 있다
    while len(tokens) > len(columns) and _SMALL.match(tokens[0]):
        if not header.has_note and (len(tokens) - 1) % len(columns):
            break
        tokens, noted = tokens[1:], True
    if len(tokens) < len(columns):
        return f"기간은 {len(columns)}개인데 숫자는 {len(tokens)}개라 어느 기간의 값인지 알 수 없어"
    if len(tokens) == len(columns):
        note_like = _SMALL.match(tokens[0]) or (
            _NOTE_DOT.match(tokens[0]) and any("," in t for t in tokens)
        )
        if header.has_note and not noted and note_like:
            return "첫 숫자가 주석 번호인지 금액인지 알 수 없어"
        large = any(abs(parse_number(t) or 0) >= 10_000 for t in tokens)
        if len(columns) == len(periods) and large and _rate_among(tokens):
            return "빠진 숫자가 금액인지 비율인지 알 수 없어"
        if any(c.period and _PERCENT.match(t) for c, t in zip(columns, tokens, strict=True)):
            return "금액 자리에 백분율이 있어"
        pairs = zip(columns, tokens, strict=True)
        return [(c.period, n) for c, t in pairs if c.period and (n := parse_number(t)) is not None]
    each, rest = divmod(len(tokens), len(columns))
    numbers = [parse_number(t) for t in tokens]
    if rest or each != 2 or len(columns) == 1 or columns != periods or _SMALL.match(tokens[0]):
        return f"기간은 {len(columns)}개인데 숫자는 {len(tokens)}개라 어느 기간의 값인지 알 수 없어"
    values = [n for n in numbers if n is not None]
    return [
        (c.period, _total(values[i * 2 : i * 2 + 2])) for i, c in enumerate(columns) if c.period
    ]


def _by_order_with_percent(columns: Sequence[HeaderCell], tokens: Sequence[str]) -> _Assigned | str:
    """'100.0%'처럼 백분율이 섞인 행. 백분율 자리를 빼고 금액만 기간에 준다."""
    periods = [c.period for c in columns if c.period]
    amounts = [t for t in tokens if not _PERCENT.match(t)]
    if len(tokens) == 2 * len(periods):
        # 기간마다 두 열이면 한 기간이라도 백분율인 자리는 모든 기간에서 구성비다
        shares = {n % 2 for n, t in enumerate(tokens) if _PERCENT.match(t)}
        if len(shares) == 1:
            amounts = [t for n, t in enumerate(tokens) if n % 2 not in shares]
    if len(amounts) != len(periods) or (len(periods) > 1 and _SMALL.match(amounts[0])):
        return (
            f"기간은 {len(periods)}개인데 백분율이 아닌 숫자는 {len(amounts)}개라 "
            "어느 기간의 값인지 알 수 없어"
        )
    pairs = zip(periods, amounts, strict=True)
    return [(p, n) for p, t in pairs if (n := parse_number(t)) is not None]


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
        self.rows.extend(from_text)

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

    def _bare_header(self, section: _Section, columns: _Columns, text: str) -> bool:
        """'손익 | 2024 | 2025'처럼 제목 낱말 없이 연도만 있는 행을 가린다.

        둘째 표의 제목일 수도, '종업원 | 2010 | 1995' 같은 금액 행일 수도 있다. 새 제목으로 써도
        되면 True. 앞 표의 기간을 계속 쓰면 틀린 해가 될 수 있을 때는 그 기간도 지운다.
        """
        old = [(n, c.period) for n, c in section.header.cells if c.period]
        if [(n, p.year) for n, p in columns] == [(n, p.year) for n, p in old]:
            return True  # 같은 제목이 되풀이되었다
        years = [year for year, _ in groupby(p.year or 0 for _, p in columns)]
        steps = {b - a for a, b in pairwise(years)}
        if steps in ({1}, {-1}):
            if old:
                self.warnings.append(
                    f"'{text[:40]}' 행을 새 기간 제목으로 보았습니다. 금액을 적은 행이면 그 아래 "
                    "값의 기간이 틀릴 수 있으니 확인하세요"
                )
            return True
        known = [p.year for _, p in old if p.year]
        if known and all(min(known) - 5 <= year <= max(known) + 5 for year in years):
            self._forget_header(section, text)
        elif old and len(set(years)) > 1:
            self.warnings.append(
                f"'{text[:40]}' 행은 기간 제목이 아니라고 보고 앞 표의 기간을 이어 썼습니다. "
                "새 표의 제목이면 그 아래 값의 기간을 확인하세요"
            )
        return False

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
            numbers = [w for w in text[len(prefix) :].split() if re.search(r"\d", w)]
            if all(_BARE_YEAR.fullmatch(w) for w in numbers):
                if match_account(prefix):
                    return False
                if re.search(r"\d", ENUM_PREFIX.sub("", prefix)):
                    now = [c.period.year for _, c in section.header.cells if c.period]
                    if [p.year for _, p in years] != now:
                        self._forget_header(section, text)
                    return False
                if not self._bare_header(section, years, text):
                    return False
        columns = [c for c in scanned if c.kind != "word"]
        periods = [c for c in columns if c.period]
        if not periods:
            if section.fresh and not section.header.width:
                self._text_shares(section, scanned)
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
        if only and section.header.known:
            if not re.fullmatch(r"\d{4}", text):  # 숫자만 있으면 쪽 번호일 수 있다
                self._single_year(section, i, (0, only))
            return False  # 표 사이에 홀로 적힌 날짜
        old = [c for _, c in section.header.cells]
        if section.fresh and len(periods) == sum(1 for c in old if c.period):
            # 둘째 제목 줄: 첫 줄에 적힌 주석 열과 반기 표시를 잇는다
            above = iter([c for c in old if c.period])
            columns = [_noted(c, next(above)) if c.period else c for c in columns]
            if section.header.has_note and all(c.kind != "note" for c in columns):
                columns.insert(0, HeaderCell(kind="note"))
        self._set_header(section, _Header(cells=tuple(enumerate(columns))))
        return True

    def _text_shares(self, section: _Section, scanned: list[HeaderCell]) -> None:
        """기간 제목 아래의 '금액 구성비 금액 구성비' 줄: 기간마다 구성비 열이 있다고 적어 둔다."""
        cells = [c for _, c in section.header.cells]
        count = sum(1 for c in cells if c.period)
        kinds = [c.kind for c in scanned][-2 * count :]
        share = HeaderCell(kind="skip")
        if kinds == ["word", "skip"] * count:
            pairs = [[c, share] if c.period else [c] for c in cells]
        elif kinds == ["skip", "word"] * count:
            pairs = [[share, c] if c.period else [c] for c in cells]
        else:
            return
        columns = [c for pair in pairs for c in pair]
        section.header = replace(section.header, cells=tuple(enumerate(columns)))

    def _cell_header(self, section: _Section, i: int, raw: tuple[str, ...]) -> bool:
        cells = [_strip_unit(normalize(c)) for c in raw]
        filled = [n for n, c in enumerate(cells) if c]
        if len(filled) == 1 and (p := _as_period(cells[filled[0]])) and self._keep_date(section, p):
            if filled[0]:
                self._single_year(section, i, (filled[0], p))
            return False
        periods = {n: p for n, c in enumerate(raw) if n and (p := _as_period(c))}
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
        if not lead and (len(periods) == 1 or bare):
            # '작성일 | 2026.01.15', '종업원 | 2010 | 1995'
            columns = sorted(periods.items())
            if len(periods) == 1:
                self._single_year(section, i, columns[0])
                return False
            if (
                section.header.known or (bare and len(cells[columns[0][0]]) != 4)
            ) and not self._bare_header(section, columns, text):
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
                found.append((n, HeaderCell(kind="skip")))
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
    newest = set()  # 같은 열을 견주어 정한 당기의 해. 하나로 모여야 믿는다
    for n, p in new.items():
        o = old.get(n)
        if o is None or not o.year or o.note or p.note or p.year or p.term or p.relative is None:
            return cells
        newest.add(o.year + p.relative)
        dates[n] = {"year": o.year, "month": o.month}
    if len(new) < 2 or len(new) != len(old) or len(newest) != 1:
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
