"""재무제표 문서를 위에서 아래로 읽으며 행마다 기간과 금액 단위를 정한다.

표 행은 제목 행의 열 위치로 기간을 정한다. 빈 칸을 건너뛰고 순서로 맞추면 전기 값이 당기 값이
되기 때문이다. 기간을 확실히 정할 수 없는 값은 까닭과 함께 버린다.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from itertools import groupby, pairwise

from tve_engine.models import CurrencyUnit

from ..documents.models import Block
from ..evidence.verify import compact, normalize
from .accounts import (
    ENUM_PREFIX,
    LOSS_LABELS,
    match_account,
    normalize_label,
    parse_number,
)
from .columns import (
    MIXED_DOUBT,
    SMALL,
    Assigned,
    Fit,
    Header,
    amount_tokens,
    by_column,
    by_order,
    is_paired,
    spread,
)
from .lines import (
    CELL_UNIT,
    LAST_NOTES,
    OTHER_UNIT,
    UNIT,
    as_period,
    row_label,
    section_key,
    split_line,
    statement_title,
    strip_unit,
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
    title_texts,
)
from .titles import (
    CLOSING_LABEL,
    EVENT_LABEL,
    SPAN_LABEL,
    closed,
    dated,
    headed,
    is_event,
    is_table_name,
    is_undated,
    newest_column,
    noted,
    openings,
    overlaid,
    tailed,
    with_years,
)

# 금액일 수도 있는 연도 표기: '2025', '20251231', '20년'
_BARE_YEAR = re.compile(r"'?\d{2}\s*년|\d{4}|\d{8}")
# CSV에서 따옴표 없이 쓴 '1,500,000'은 '1 | 500 | 000'으로 나뉜다. 0으로 시작하는 조각으로 알아본다
_SPLIT_AMOUNT = re.compile(r"(?:^|\|)[(△▲\-]?\d{1,3}\|(?:\d{3}\|)*0\d\d\)?(?:\||$)")
# '손익 2025년 실적치 2024년 실적치': 연도마다 같은 말이 붙은 줄은 풀지 못해도 제목이다
_SAME_REMARK = re.compile(
    r"(?:19|20)\d{2}\s*년도?\s*(\S{1,8})(?:\s+\S{1,8})?\s+(?:19|20)\d{2}\s*년도?\s*\1(?:\s|$)"
)

# ---------------------------------------------------------------------------
# 읽는 중의 상태
# ---------------------------------------------------------------------------


_Columns = Sequence[tuple[int, Period]]


@dataclass
class _Section:
    """읽는 자리: 지금 적용되는 기간 제목과 금액 단위. 시트·표마다, 글줄은 문서 전체에 하나."""

    unit: CurrencyUnit | None = None
    unit_blocked: bool = False  # 다루지 않는 단위(십억원, 달러 등)가 적혀 있다
    header: Header = field(default_factory=Header)
    fresh: bool = False  # 제목을 읽은 뒤 아직 금액 행이 없다 (두 줄 제목인지 가린다)
    adjacent: bool = False  # 제목을 읽은 뒤 숫자가 적힌 행이 하나도 없다
    inherited: bool = False  # 앞 표에서 이어받은 제목
    prefix: str | None = None  # 제목 없는 열 이름 앞에 붙여 다른 표의 열과 섞이지 않게 한다
    count: int = 0  # 제목 없는 글줄 표의 열 수
    lost: tuple[tuple[int, Period], ...] = ()  # 모르는 줄을 만나 버린 앞 제목의 기간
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
    doubt: str = ""  # 기간이나 금액을 다르게 볼 여지
    paired: Header | None = None  # 한 기간의 숫자 둘 중 오른쪽을 읽은 표의 제목


@dataclass(frozen=True)
class Dropped:
    """기간을 정하지 못해 버린 행."""

    account: str
    period: Period | None
    text: str
    reason: str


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
        self._mixed: list[Header] = []  # 오른쪽이 합계가 아닌 행이 나온 표의 제목
        self._unnamed = 0
        self._title_years: list[int | None] | None = None  # 한 해만 적은 표들의 해

    def read(self) -> StatementReader:
        for page, group in groupby(range(len(self.blocks)), lambda i: self.blocks[i].anchor.page):
            if page is None:
                for i in group:
                    self._block(i)
            else:
                self._page(list(group))
        self._report_doubts()
        return self

    def _report_doubts(self) -> None:
        """확실하지 않지만 읽은 행을 까닭마다 한 번씩 알린다."""
        doubts: dict[str, list[str]] = {}
        for r in self.rows:
            doubt = r.doubt or (MIXED_DOUBT if r.paired in self._mixed else "")
            if doubt and r.block.text not in doubts.setdefault(doubt, []):
                doubts[doubt].append(r.block.text)
        for doubt, texts in doubts.items():
            more = f" 등 {len(texts)}개 행" if len(texts) > 1 else " 행"
            self.warnings.append(f"'{texts[0][:60]}'{more}: {doubt}")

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
                tables.setdefault(section_key(self.blocks[i]), []).append(i)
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
            if len(same) == 1 and amount_tokens(self.blocks[i].cells or ()):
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
        if (title := statement_title(text)) is not None:
            self._start_statement(section, text, title)
        elif not self._read_header(section, i):
            self._read_amounts(row_unit or section, section, block)

    def _enter(self, block: Block) -> _Section:
        key = section_key(block)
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
        has_unit = UNIT.search(text) or OTHER_UNIT.search(text)
        for s in (section,) if section.sheet else (section, self._flow):
            s.where = f"{s.where} {title}".strip() if s.sheet and title not in s.where else title
            if not has_unit:
                s.unit, s.unit_blocked = None, False
            s.dates = ()
        self._last_table = None

    # ----- 단위 ----------------------------------------------------------------

    def _read_unit(self, section: _Section, block: Block, text: str) -> _Section | None:
        """단위 표시를 적용한다. 금액 행에 적힌 단위는 그 행에만 쓰도록 따로 돌려준다."""
        m = UNIT.search(text) or OTHER_UNIT.search(text)
        if m is None:
            return None
        name = compact(m.group(1))
        unit = CurrencyUnit(name) if name in {u.value for u in CurrencyUnit} else None
        rest = block.cells if block.cells is not None else text[m.end() :].split()
        label = strip_unit(row_label(block.cells or [text[: m.start()] + ")"])).strip("() ")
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
        text = title_texts([block.text])[0]
        found = (
            self._text_header(section, i, text)
            if block.cells is None
            else self._cell_header(section, i, block.cells)
        )
        if found and (m := CELL_UNIT.search(UNIT.sub("", text))):
            self._set_unit(section, CurrencyUnit(m.group(1)))
        return found

    def _forget_header(self, section: _Section, text: str) -> None:
        """기간을 알 수 없는 새 제목: 그 아래 값에 앞 표의 기간을 붙이지 않는다."""
        if section.header.known:
            self.warnings.append(
                f"'{text[:40]}' 행부터는 어느 기간의 값인지 알 수 없어 앞 표의 기간을 쓰지 "
                "않았습니다. 그 아래 값은 원문을 보고 직접 입력하세요"
            )
        lost = tuple(section.header.periods) or section.lost
        self._set_header(section, Header())
        section.lost = lost

    def _bare_header(
        self, section: _Section, columns: _Columns, text: str, maybe_title: bool = True
    ) -> bool:
        """'손익 | 2024 | 2025'처럼 제목 낱말 없이 연도만 있는 행을 가린다.

        둘째 표의 제목일 수도, '종업원 | 2010 | 1995' 같은 금액 행일 수도 있다. 새 제목으로 써도
        되면 True. 앞 표의 기간을 계속 쓰면 틀린 해가 될 수 있을 때는 그 기간도 지운다.
        maybe_title이 False면 금액일 가능성이 커서 새 제목으로는 쓰지 않는다.
        """
        old = section.header.periods
        if [(n, p.year) for n, p in columns] == [(n, p.year) for n, p in old]:
            return maybe_title  # 같은 제목이 되풀이되었다
        years = [year for year, _ in groupby(p.year or 0 for _, p in columns)]
        steps = {b - a for a, b in pairwise(years)}
        known = [p.year for _, p in old if p.year]
        far = known and (min(years) < min(known) - 5 or max(years) > max(known) + 5)
        if steps in ({1}, {-1}) and not far:
            if not maybe_title:
                self._forget_header(section, text)
            return maybe_title
        near = known and min(known) - 5 <= min(years) and max(years) <= max(known) + 1
        if near and all(abs(step) <= 3 for step in steps):
            self._forget_header(section, text)
        elif len(set(years)) > 1:
            self._keep_header(section, text)
        return False

    def _takes_over(self, section: _Section, label: str, columns: _Columns, text: str) -> bool:
        """과목·구분으로 시작하지 않는 줄의 연도가 앞 제목과 다를 때 그 연도를 써도 되는가.

        표 이름으로 보이면 새 제목으로 쓰되 알린다. '공장 준공 2024년 2025년'처럼 모르는 말이면
        행인지 제목인지 알 수 없다. 일어난 일의 이름이거나 제목 바로 아래 줄이면 앞 제목을 그대로
        쓰고 알린다. 그 밖에는 앞 제목도 버린다.
        """
        old = section.header.periods or section.lost
        if not old or [p for _, p in old] == [p for _, p in columns]:
            return True
        if is_table_name(label):
            years, before = [p.year for _, p in columns], [p.year for _, p in old]
            if any(years) and years != before and (label or (section.adjacent and any(before))):
                self.warnings.append(
                    f"'{text[:40]}' 행을 새 기간 제목으로 보았습니다. 금액이나 날짜를 적은 행이면 "
                    "그 아래 값의 기간이 틀릴 수 있으니 확인하세요"
                )
            return True
        if not section.header.known:
            return False  # 앞 제목을 버린 뒤에 또 나온 '전환사채 2024 2025'
        if section.adjacent or is_event(label):
            self._keep_header(section, text)
        else:
            self._forget_header(section, text)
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
        old = section.header.periods
        label = compact(label)
        if any(p.year is None for _, p in columns):
            if not (only_periods and len(old) >= len(columns) and SPAN_LABEL.search(label)):
                return None
            # '결산기 | 제15기 | 제14기'는 같은 열의 다른 이름이다. 순서가 반대이면 알린다
            same = len(old) == len(columns)
            if not same or newest_column([p for _, p in old]) != newest_column(
                [p for _, p in columns]
            ):
                self._keep_header(section, text)
            return True
        dated = EVENT_LABEL.search(label) or SPAN_LABEL.search(label)
        pairs = list(zip([p for _, p in old], [p for _, p in columns], strict=False))
        # '당기 | 전기' 아래의 '회계기간 | 2025.1.1~12.31 | ...'도 같은 기간을 풀어 적은 것이다
        same = len(old) == len(columns) and all(
            a.year == b.year or (dated and a.year is None and not a.column) for a, b in pairs
        )
        alike = all((a.note, a.basis) == (b.note, b.basis) for a, b in pairs)
        if same and only_periods and (dated or (section.fresh and alike)):
            if not EVENT_LABEL.search(label) or CLOSING_LABEL.search(label):
                dates = iter([b for _, b in pairs])
                cells = tuple(
                    (n, closed(c, next(dates), section.fresh) if c.period else c)
                    for n, c in section.header.cells
                )
                section.header = replace(section.header, cells=cells)
            return True
        if EVENT_LABEL.search(label) and not CLOSING_LABEL.search(label):
            self._keep_header(section, text)
            return False
        return None

    def _written_title(self, section: _Section, columns: _Columns, text: str) -> bool:
        """'손익 2024년 2025년'처럼 '년'이나 월을 적은 줄을 새 기간 제목으로 써도 되는가."""
        years = [p.year for _, p in columns if p.year]
        gap = max((abs(b - a) for a, b in pairwise(years)), default=0)
        if gap > 1 and len({p.month for _, p in columns}) > 1:
            self._keep_header(section, text)  # '과제 수행 2023.04 2025.03'
            return False
        if gap > 3 and section.header.known:
            self._forget_header(section, text)  # '시장 규모 전망 2024년 2028년'
            return False
        return True

    def _single_year(self, section: _Section, i: int, column: tuple[int, Period]) -> None:
        """'손익 | 2024년'처럼 연도 하나만 적힌 줄. 한 해만 적은 새 표의 제목이면 기간을 지운다.

        '작성일 | 2026.01.15' 같은 줄도 있으므로, 아래 행의 금액이 앞 표보다 적을 때만 새 표로 본다.
        """
        old = section.header.periods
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
            if section_key(block) != section_key(self.blocks[i]):
                return False
            if block.cells is not None:
                cells = [normalize(c) for c in block.cells]
                label = row_label(cells)
                count = sum(1 for n in columns if n < len(cells) and amount_tokens([cells[n]]))
                titles = [scan_header(c) for c in cells if c]
            else:
                label, tokens = split_line(block.text)
                while len(tokens) > 1 and SMALL.match(tokens[0]):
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
        if section.prefix is not None and not is_table_name(row_label(self.blocks[i].cells or ())):
            return False  # 제목 없이 금액을 읽은 표의 중간에 나온 '본사 사옥 | 2024년'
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
        found = [(n, p) for n, c in enumerate(cells) if n and (p := as_period(c))]
        label = compact(row_label(cells))
        if len(found) != 1 or EVENT_LABEL.search(label) or SPAN_LABEL.search(label):
            return None
        if match_account(label) or has_event_date(block.text):
            return None
        for below in self.blocks[i + 1 : i + 3]:
            if below.cells is None or section_key(below) != section_key(block):
                break
            cells = [normalize(c) for c in below.cells]
            if match_account(row_label(cells)) is not None:
                amounts = cells[found[0][0] :]
                return found[0][1] if any(parse_number(c) is not None for c in amounts) else None
            if not all(scan_header(c) for c in cells if c):
                break  # '금액 | 구성비' 줄이 아니다
        return None

    def _set_header(self, section: _Section, header: Header) -> None:
        found = with_years(openings(header.cells), section.header.cells)
        cells = tuple((n, dated(c, section.dates)) for n, c in found)
        section.header, section.fresh, section.inherited = replace(header, cells=cells), True, False
        section.adjacent, section.lost = True, ()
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
        text = strip_unit(text)
        lead = is_lead_word(text.split()[0]) if text else False
        scanned = scan_header(text)
        if (fitted := self._second_line(section, text, scanned)) is not None:
            return fitted
        if scanned is None and lead:
            scanned = tailed(text)
        if scanned is None and lead:
            if looks_like_period(text) or not amount_tokens(text.split()):
                self._forget_header(section, text)
                return True
            return False
        if scanned is None:
            prefix, scanned = headed(text)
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
            if not self._takes_over(section, prefix, years, text):
                return False
        elif not lead:
            # 이름 없이 연도만 있거나 '회계연도 2025 2024'처럼 아는 말로 시작하는 줄
            first = text.partition(" ")[0]
            label = first if SPAN_LABEL.search(first) and not re.search(r"\d", first) else ""
            dates = [(n, c.period) for n, c in enumerate(scanned) if c.period and c.period.year]
            if len(dates) > 1 and not self._takes_over(section, label, dates, text):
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
            columns = [noted(next(above), c) for c in periods]
        only = periods[0].period if len(columns) == 1 and not lead else None
        if only and self._keep_date(section, only):
            return False  # '제 10 기 2025년 12월 31일 현재'
        if only and has_event_date(text):
            return False  # 제목 앞에 홀로 적힌 작성일
        if only and section.header.known:
            if not re.fullmatch(r"\d{4}", text):  # 숫자만 있으면 쪽 번호일 수 있다
                self._single_year(section, i, (0, only))
            return False  # 표 사이에 홀로 적힌 날짜
        words = [c for c in scanned if c.kind == "word" and c.holds != "label"]
        if len(periods) > 1 and len(words) == 1 and scanned[-1].holds == "total":
            columns.append(HeaderCell(kind="skip", holds="sum"))  # '2023년 2024년 2025년 합계'
        old = [c for _, c in section.header.cells]
        if section.fresh and len(periods) == sum(1 for c in old if c.period):
            # 둘째 제목 줄: 첫 줄에 적힌 주석 열과 반기 표시를 잇는다
            above = iter([c for c in old if c.period])
            columns = [noted(c, next(above)) if c.period else c for c in columns]
            if columns == periods:
                below = iter(columns)  # 둘째 줄에 기간만 있으면 첫 줄의 증감률 열도 그대로 있다
                columns = [next(below) if c.period else c for c in old]
            if all(c.kind != "note" for c in columns):
                if section.header.has_note:
                    columns.insert(0, HeaderCell(kind="note"))
                elif old[-1].kind == "note":
                    columns.append(old[-1])
        self._set_header(section, Header(cells=tuple(enumerate(columns))))
        return True

    def _second_line(
        self, section: _Section, text: str, scanned: list[HeaderCell] | None
    ) -> bool | None:
        """제목 바로 아래 줄에 해 없이 '9개월 9개월', '상반기 상반기'만 있으면 윗줄의 해에 더한다.

        윗줄에만 '실적 계획'이 있고 짝을 알 수 없으면 기간을 지운다. 이런 줄이 아니면 None.
        """
        old = [c for _, c in section.header.cells]
        if not section.fresh or not section.header.known:
            return None
        label, below = text.split(" ")[0] if text else "", scanned
        if below is None and SPAN_LABEL.search(label):
            below = scan_header(text[len(label) :])
        periods = [c.period for c in below or () if c.period]
        above = [c for c in old if c.period]
        if below is None or not periods:
            return None
        if is_undated(above):
            if len(periods) == len(above) or is_undated(below):
                return None
            self._forget_header(section, text)
            return True
        if not is_undated(below):
            return None
        each, rest = divmod(len(periods), len(above))
        if rest:
            self._forget_header(section, text)
            return True
        marks, closing = iter(periods), bool(CLOSING_LABEL.search(label))
        cells = [
            overlaid(c, next(marks), closing=closing) if c.period else c
            for c in old
            for _ in range(each if c.period else 1)
        ]
        section.header = replace(section.header, cells=tuple(enumerate(cells)))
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
            below = [
                HeaderCell(kind="skip", holds=c.holds if c.kind == "skip" else "", change=True)
                if c.holds != "text"
                else c
                for c in more
            ]
            columns = columns[: last + 1] + [c for c in below if c.holds != "text"] + remark
        section.header = replace(section.header, cells=tuple(enumerate(columns)))

    def _cell_header(self, section: _Section, i: int, raw: tuple[str, ...]) -> bool:
        titles = title_texts(raw)
        cells = [strip_unit(c) for c in titles]
        filled = [n for n, c in enumerate(cells) if c]
        if len(filled) == 1 and (p := as_period(cells[filled[0]])) and self._keep_date(section, p):
            if filled[0]:
                self._single_year(section, i, (filled[0], p))
            return False
        read: Callable[[str], Period | None] = as_period
        if is_lead_word(cells[0]) and all(
            re.fullmatch(r"\((?:19|20)\d\d\)|", c) for c in cells[1:]
        ):
            read = one_period  # '과목 | (2025) | (2024)'의 괄호는 음수 표시가 아니다
        periods = {n: p for n, c in enumerate(titles) if n and (p := read(c))}
        numbers = [n for n in filled if n not in periods and parse_number(raw[n]) is not None]
        label = row_label(cells)
        if not filled or numbers or match_account(label) is not None:
            return False
        kinds_of = {n: {s.kind for s in scan_header(c) or []} for n, c in enumerate(cells)}
        titled = is_lead_word(cells[0]) or statement_title(cells[0]) is not None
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
        named = titled and bool(cells[0])
        if (added := self._add_marks(section, label if named else cells[0], periods)) is not None:
            return added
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
        if not titled and len(periods) > 1:
            columns = sorted(periods.items())
            if not self._takes_over(section, label, columns, text):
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
                found.append((n, noted(column, old[n]) if n in old else column))
            elif "note" in kinds or (not c and n in old and old[n].kind == "note"):
                found.append((n, HeaderCell(kind="note")))
            elif c and (n > min(periods) or (n and looks_like_period(c))):
                skips = [s for s in scan_header(c) or [] if s.kind == "skip"]
                found.append((n, skips[0] if len(skips) == 1 else HeaderCell(kind="skip")))
                if looks_like_period(c) and "skip" not in kinds:
                    self.warnings.append(f"'{c}' 열은 어느 기간인지 알 수 없어 읽지 않았습니다")
        header = Header(cells=tuple(found), width=len(cells))
        self._set_header(section, replace(header, shifted=self._is_shifted(header, i)))
        return True

    def _add_marks(self, section: _Section, label: str, periods: dict[int, Period]) -> bool | None:
        """해가 적힌 제목 아래의 '결산월 | 12월 | 12월'이나 '| 상반기 | 하반기' 줄.

        해가 없는 줄이 윗줄의 해를 지우지 않게 표시만 더한다. 그런 줄이 아니면 None.
        """
        header = section.header
        old = [p for _, p in header.periods]
        if not is_undated([HeaderCell(period=p) for p in periods.values()]):
            return None
        closing = CLOSING_LABEL.search(compact(label))
        if not old and closing:
            return False
        if not old or not header.width or section.inherited or any(p.undated for p in old):
            return None
        if not section.fresh:
            return False if closing else None
        if label and not (is_lead_word(label) or closing or SPAN_LABEL.search(compact(label))):
            return False  # '보증 | 3개월 | 6개월'
        columns = dict(header.cells)
        for period, span in header.spans():
            for n in span:
                if n in periods and (n not in columns or columns[n].period):
                    column = overlaid(HeaderCell(period=period), periods[n], closing=bool(closing))
                    columns[n] = column
        section.header = replace(header, cells=tuple(sorted(columns.items())))
        return True

    def _is_shifted(self, header: Header, i: int) -> bool:
        """제목 없는 왼쪽 칸에 금액이 있으면 기간 제목이 합계 칸 위에만 적힌 표다."""
        spans = header.spans()
        if all(len(columns) == 1 for _, columns in spans):
            return False
        known = {n for n, _ in header.cells}
        for block in self.blocks[i + 1 :]:
            cells = block.cells
            if cells is None or section_key(block) != section_key(self.blocks[i]):
                break
            if sum(1 for c in cells[1:] if as_period(c)) > 1:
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
        self._set_header(section, Header(cells=columns, width=len(cells)))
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
                    columns[n] = noted(HeaderCell(period=period), c)
                elif c.period is not None and not period.note:
                    marked = noted(HeaderCell(period=period), c)
                    for at, old in list(columns.items()):
                        if old.period == period:
                            columns[at] = marked
        header = replace(section.header, cells=tuple(sorted(columns.items())))
        self._set_header(section, header)

    # ----- 금액 행 ---------------------------------------------------------------

    def _read_amounts(self, unit: _Section, section: _Section, block: Block) -> None:
        if block.cells is not None:
            cells: list[str] | None = [normalize(c) for c in block.cells]
            label = row_label(cells or ())
            tokens = amount_tokens(cells or ())
        else:
            line, titles = normalize(block.text), section.header.cells
            if titles and titles[-1][1].kind == "note" and LAST_NOTES.search(line):
                # 끝의 주석 열에 '17,23'처럼 번호가 여럿이면 금액과 섞이지 않는다
                line, titles = LAST_NOTES.sub("", line), titles[:-1]
            cells, (label, tokens) = None, split_line(line)
        if all(parse_number(t) is None for t in tokens):
            return
        section.adjacent = False
        account = match_account(label) if label else None
        if account is None:
            if label:
                self.unmatched.append(block.text)
            return
        section.fresh = False
        self.periods.extend(c.period for _, c in section.header.cells if c.period)
        listed = cells is None and re.search(r"\d,?$", label) is not None  # '매출액 5, 6 1,200 900'
        if cells is None and titles != section.header.cells:
            fit = by_order(Header(cells=titles), tokens, listed)
        else:
            fit = self._assign(section, cells, tokens, listed)
        if isinstance(fit, str):
            self.dropped.append(Dropped(account, None, block.text, fit))
            return
        assigned = fit.amounts
        columns = [c for c in section.header.order() if c.holds != "text"]
        dashes = [n for n, t in enumerate(tokens, 1) if t in {"-", "−", "–"}]
        if cells is None and dashes and columns:
            count = sum(1 for c in columns if c.period)
            if columns[-1].kind == "skip" and len(assigned) == count and len(tokens) < len(columns):
                end = "끝 " if dashes[-1] == len(tokens) else ""
                self.warnings.append(
                    f"'{block.text[:60]}' 행의 {end}'-'를 금액 0으로 읽었습니다. 증감 열의 "
                    "표시이고 한 해의 금액이 빈 것이면 기간이 틀리니 확인하세요"
                )
        loss_label = normalize_label(label) in LOSS_LABELS
        for period, number in assigned:
            if number is None:
                reason = "한 기간에 금액이 둘 이상이고 어느 것이 합계인지 알 수 없어"
                self.dropped.append(Dropped(account, period, block.text, reason))
                self._mixed.append(section.header)
                continue
            value = -abs(number) if loss_label and number > 0 else number
            row = (account, period, value, label, block)
            where = (unit.unit, unit.unit_blocked, section.where)
            self.rows.append(Row(*row, *where, fit.doubt, section.header if fit.paired else None))

    def _assign(
        self, section: _Section, cells: list[str] | None, tokens: list[str], listed: bool
    ) -> Fit | str:
        """행의 숫자를 기간에 맞춘다. 확실하지 않으면 까닭을 돌려준다."""
        header = section.header
        if section.split_amounts and cells is not None:
            return "금액의 쉼표에서 칸이 나뉘어 있어 (금액을 따옴표로 묶어 저장하세요)"
        if not header.known:
            return self._unnamed_columns(section, cells, tokens)
        if header.shifted:
            return "기간 제목이 금액 칸과 어긋나 있어"
        if cells is None or not header.width:
            return by_order(header, tokens, listed)
        # 엑셀은 행 끝의 빈 칸이 잘려 있어 칸 수가 달라도 열 번호가 맞는다
        if section.sheet or len(cells) == header.width:
            spans = header.spans()
            end = max(header.width, header.cells[-1][0] + 1, *(s.stop for _, s in spans))
            if section.csv and any(parse_number(c) is not None for c in cells[end:]):
                return "제목 행보다 칸이 많아"  # 금액의 쉼표에서 나뉘었을 수 있다
            return Fit(by_column(spans, cells), paired=is_paired(spans, cells))
        ordered = by_order(header, tokens)
        placed = by_column(spread(header, len(cells)), cells)
        if not placed or (isinstance(ordered, Fit) and placed == ordered.amounts):
            return ordered
        if isinstance(ordered, str):
            return Fit(placed)
        return "제목 행과 칸 수가 달라 어느 기간의 값인지 알 수 없어"

    def _unnamed_columns(
        self, section: _Section, cells: list[str] | None, tokens: list[str]
    ) -> Fit | str:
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
        out: Assigned = []
        for n, token in numbered:
            if (number := parse_number(token)) is not None:
                period = Period(column=f"{section.prefix}열{n}")
                self.periods.append(period)
                out.append((period, number))
        return Fit(out)
