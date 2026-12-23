"""재무제표 문서를 위에서 아래로 읽으며 행마다 기간과 금액 단위를 정한다.

표 행은 제목 행의 열 위치로 기간을 정한다. 빈 칸을 건너뛰고 순서로 맞추면 전기 값이 당기 값이
되기 때문이다. 기간을 확실히 정할 수 없는 값은 까닭과 함께 버린다.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from itertools import groupby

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
from .periods import HeaderCell, Period, is_lead_word, looks_like_period, one_period, scan_header

_UNIT = re.compile(r"단위\s*[:：]?\s*(원|천\s*원|백만\s*원|억\s*원)")
_OTHER_UNIT = re.compile(
    r"단위\s*[:：]?\s*((?:십억|만|조)\s*원|[천백만십억\s]*(?:미국)?\s*(?:달러|불|엔|위안|유로)"
    r"|(?:천|백만)?\s*(?:USD|US\$|JPY|EUR|CNY))"
)
_CELL_UNIT = re.compile(r"[(\[]\s*(원|천원|백만원|억원)\s*[)\]]")
_PERCENT = re.compile(r"^[(]?[△▲−\-]?\s*[\d,.]+\s*%[)]?$")
_TEXT_NOTE = re.compile(r"\((?:주석|주)\s*[\d,\s]*\)|\(\s*\)")
_SMALL = re.compile(r"^\d{1,2}$")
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
    sheet: bool = False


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


def _by_order(header: _Header, tokens: Sequence[str], noted: bool = False) -> _Assigned | str:
    """열 위치를 모르는 행: 숫자 수가 기간 수와 맞을 때만 순서대로 준다.

    noted는 주석 번호를 이미 떼어 냈다는 뜻이다.
    """
    columns = header.order()
    periods = [c for c in columns if c.period is not None]
    if len(tokens) != len(columns) and not any(_PERCENT.match(t) for t in tokens):
        columns = periods  # 증감률처럼 숫자로 읽지 않는 열이 빠진 행
    tokens = list(tokens)
    # 앞에 온 한두 자리 수는 주석 번호일 수 있다
    while len(tokens) > len(columns) and _SMALL.match(tokens[0]):
        if not header.has_note and (len(tokens) - 1) % len(columns):
            break
        tokens, noted = tokens[1:], True
    if len(tokens) < len(columns):
        return f"기간은 {len(columns)}개인데 숫자는 {len(tokens)}개라 어느 기간의 값인지 알 수 없어"
    if len(tokens) == len(columns):
        if header.has_note and not noted and len(columns) > 1 and _SMALL.match(tokens[0]):
            return "첫 숫자가 주석 번호인지 금액인지 알 수 없어"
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
            if key.startswith("sheet:"):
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
            s.where = f"{s.where} {title}" if s.sheet and title not in s.where else title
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
            self._text_header(section, text)
            if block.cells is None
            else self._cell_header(section, i, block.cells)
        )
        if found and (m := _CELL_UNIT.search(_UNIT.sub("", text))):
            self._set_unit(section, CurrencyUnit(m.group(1)))
        return found

    def _set_header(self, section: _Section, header: _Header) -> None:
        cells = tuple((n, _dated(c, section.dates)) for n, c in header.cells)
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

    def _text_header(self, section: _Section, text: str) -> bool:
        text = _strip_unit(text)
        lead = is_lead_word(text.split()[0]) if text else False
        scanned = scan_header(text)
        if scanned is None:
            if lead and (looks_like_period(text) or not _amount_tokens(text.split())):
                self._set_header(section, _Header())  # 풀지 못한 제목: 앞의 기간을 쓰지 않는다
                return True
            return False
        columns = [c for c in scanned if c.kind != "word"]
        periods = [c for c in columns if c.period]
        if not periods:
            return bool(scanned)  # '과목 금액 금액'
        alone = len(periods) == 1 and not lead
        if alone and (self._keep_date(section, periods[0].period) or section.header.known):
            return False  # '제 10 기 2025년 12월 31일 현재'나 표 사이에 홀로 적힌 날짜
        old = [c for _, c in section.header.cells]
        if section.fresh and len(periods) == sum(1 for c in old if c.period):
            # 둘째 제목 줄: 첫 줄에 적힌 주석 열과 반기 표시를 잇는다
            above = iter([c for c in old if c.period])
            columns = [_noted(c, next(above)) if c.period else c for c in columns]
            if section.header.has_note and all(c.kind != "note" for c in columns):
                columns.insert(0, HeaderCell(kind="note"))
        self._set_header(section, _Header(cells=tuple(enumerate(columns))))
        return True

    def _cell_header(self, section: _Section, i: int, raw: tuple[str, ...]) -> bool:
        cells = [_strip_unit(normalize(c)) for c in raw]
        filled = [n for n, c in enumerate(cells) if c]
        if len(filled) == 1 and self._keep_date(section, _as_period(cells[filled[0]])):
            return False
        periods = {n: p for n, c in enumerate(raw) if n and (p := _as_period(c))}
        numbers = [n for n in filled if n not in periods and parse_number(raw[n]) is not None]
        label = _row_label(cells)
        if not filled or numbers or match_account(label) is not None:
            return False
        lead = filled[0] > 0 or is_lead_word(cells[0]) or _statement_title(cells[0]) is not None
        if not periods:
            return len(filled) > 1 and lead and self._sub_header(section, cells)
        years = all(re.fullmatch(r"\d{4}", cells[n]) for n in periods)
        if not lead and (len(periods) == 1 or (years and section.header.known)):
            return False  # '작성일 | 2026.01.15', '종업원 | 2010 | 1995'
        old = dict(section.header.cells) if section.fresh and section.header.width else {}
        found: list[tuple[int, HeaderCell]] = []
        for n, c in enumerate(cells):
            kinds = {s.kind for s in scan_header(c) or []} if c else set()
            if n in periods:
                column = HeaderCell(period=periods[n])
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
            words = _TEXT_NOTE.sub(" ", join_signs(_strip_unit(normalize(block.text)))).split()
            start = next((n for n, w in enumerate(words) if _amount_tokens([w])), len(words))
            cells, label, tokens = None, " ".join(words[:start]), _amount_tokens(words[start:])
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
        if not header.known:
            return self._unnamed_columns(section, cells, tokens)
        if header.shifted:
            return "기간 제목이 금액 칸과 어긋나 있어"
        if cells is None or not header.width:
            return _by_order(header, tokens, noted)
        # 엑셀은 행 끝의 빈 칸이 잘려 있어 칸 수가 달라도 열 번호가 맞는다
        if section.sheet or len(cells) == header.width:
            return _by_column(header.spans(), cells)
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


def _noted(column: HeaderCell, other: HeaderCell) -> HeaderCell:
    """other에 적힌 반기·분기 표시를 column의 기간에 옮긴다."""
    if column.period is None or other.period is None or column.period.note:
        return column
    return HeaderCell(period=column.period.model_copy(update={"note": other.period.note}))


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
