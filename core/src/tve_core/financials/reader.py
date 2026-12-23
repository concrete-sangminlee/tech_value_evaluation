"""재무제표 문서를 위에서 아래로 읽으며 행마다 기간과 금액 단위를 정한다.

표 행은 제목 행의 열 위치로 기간을 정한다. 빈 칸을 건너뛰고 순서로 맞추면 전기 값이 당기 값이
되기 때문이다. 기간을 확실히 정할 수 없는 값은 까닭과 함께 버린다.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import replace
from itertools import groupby

from tve_engine.models import CurrencyUnit

from ..documents.models import Block
from ..evidence.verify import compact, normalize
from .accounts import (
    LOSS_LABELS,
    label_part,
    match_account,
    normalize_label,
    parse_number,
)
from .captions import Marks, dated_title, marks_of, read_caption, statement_title
from .columns import (
    MIXED_DOUBT,
    SMALL,
    Assigned,
    Cells,
    Fit,
    Header,
    amount_tokens,
    by_column,
    by_order,
    is_paired,
    spread,
)
from .headers import HeaderReader
from .layout import arranged
from .lines import (
    LAST_NOTES,
    plain_line,
    row_label,
    section_key,
    segments,
    split_line,
)
from .periods import Period, one_period, scan_header, title_texts
from .state import Dropped, Row, Section
from .titles import headed
from .units import UnitMark, find_unit, split_unit_word, strip_unit

# CSV에서 따옴표 없이 쓴 '1,500,000'은 '1 | 500 | 000'으로 나뉜다. 0으로 시작하는 조각으로 알아본다
_SPLIT_AMOUNT = re.compile(r"(?:^|\|)[(△▲\-]?\d{1,3}\|(?:\d{3}\|)*0\d\d\)?(?:\||$)")
_TURNED = re.compile(r"(?:흑자|적자)\s?(?:전환|지속)\s*$")
_CELL_SHARE = re.compile(r"(?<=[\d)])\s*\(\s*[\d.,]+\s*%\s*\)$")  # '1,500 (100%)'
_COSTS = {"cogs", "sga", "depreciation", "amortization", "interest_expense"}
_NOTE_DOUBT = (
    "첫 숫자가 주석 번호이고 한 해의 금액이 빈 행일 수 있습니다. 금액과 기간을 원문과 비교하세요"
)
_COST_DOUBT = "비용을 빼는 금액의 표시(괄호나 △)로 적은 것으로 보고 양수로 읽었습니다. 확인하세요"
_MIXED_COST_DOUBT = "비용에 음수와 양수가 섞여 있습니다. 부호와 금액을 원문과 비교하세요"


class StatementReader(HeaderReader):
    """문서를 위에서 아래로 읽으며 기간·단위를 적용한다."""

    def __init__(self, blocks: Sequence[Block], name: str = "") -> None:
        self.blocks = arranged(blocks)
        self.rows: list[Row] = []
        self.periods: list[Period] = []
        self.unmatched: list[str] = []
        self.dropped: list[Dropped] = []
        self.units: list[CurrencyUnit] = []
        self.warnings: list[str] = []
        self._file = Marks(marks_of(name).basis, "추정" in name)
        self._flow = Section(sheet_marks=self._file)
        self._tables: dict[str, Section] = {}
        self._last_table: Section | None = None
        self._mixed: list[Header] = []  # 오른쪽이 합계가 아닌 행이 나온 표의 제목
        self._unnamed = 0
        self._title_years: list[int | None] | None = None  # 한 해만 적은 표들의 해
        self._noted: list[Header] = []  # 제목에 없는 주석 번호가 붙은 행이 있는 표의 제목
        self._small: list[tuple[Header, Block]] = []  # 첫 금액이 주석 번호처럼 작은 행
        self._known: list[Period] = []  # 기수나 당기·전기와 해가 함께 적힌 제목의 기간

    def read(self) -> StatementReader:
        for page, group in groupby(range(len(self.blocks)), lambda i: self.blocks[i].anchor.page):
            if page is None:
                for i in group:
                    self._block(i)
            else:
                self._page(list(group))
        self._settle_years()
        self._report_doubts()
        return self

    def _report_doubts(self) -> None:
        """확실하지 않지만 읽은 행을 까닭마다 한 번씩 알린다."""
        doubts: dict[str, list[str]] = {}
        for r in self.rows:
            doubt = r.doubt or (MIXED_DOUBT if r.paired in self._mixed else "")
            if not doubt and any(b is r.block and h in self._noted for h, b in self._small):
                doubt = _NOTE_DOUBT
            if doubt and r.block.text not in doubts.setdefault(doubt, []):
                doubts[doubt].append(r.block.text)
        for doubt, texts in doubts.items():
            more = f" 등 {len(texts)}개 행" if len(texts) > 1 else " 행"
            self.warnings.append(f"'{texts[0][:60]}'{more}: {doubt}")

    def _page(self, span: list[int]) -> None:
        """PDF 한 쪽. 같은 내용이 글줄과 표로 두 번 나오므로 칸 위치를 아는 표 값을 앞세운다."""
        before = len(self.rows)
        states: dict[str, list[Section]] = {}
        tables: dict[str, list[int]] = {}
        ruled = {compact(self.blocks[i].text) for i in span if self.blocks[i].cells is not None}
        for i in span:
            if self.blocks[i].cells is None:
                told = len(self.warnings), len(self.dropped)
                self._block(i)
                if compact(self.blocks[i].text) in ruled:  # 표로 다시 읽을 줄이다
                    del self.warnings[told[0] :], self.dropped[told[1] :]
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
        read = "\n".join(compact(r.block.text) for r in self.rows[before:] if not r.period.column)
        self.rows.extend(r for r in from_text if compact(r.block.text) not in read)

    def _state_of_table(
        self, rows: list[int], states: dict[str, list[Section]], after: Section
    ) -> Section:
        """표의 금액 행과 같은 글줄을 찾아 그 자리의 단위·기간을 쓴다."""
        for i in rows:
            same = states.get(compact(self.blocks[i].text), [])
            if len(same) == 1 and amount_tokens(self.blocks[i].cells or ()):
                return replace(same[0])
        every = [s for group in states.values() for s in group]
        if any((s.unit, s.header) != (after.unit, after.header) for s in every if s.unit):
            return Section(where=after.where)
        return replace(after)

    def _block(self, i: int) -> None:
        block = self.blocks[i]
        section = self._enter(block)
        text = normalize(block.text)
        row_unit = self._read_unit(section, i, text)
        filled = [c for c in block.cells or () if c.strip()]
        found = dated_title(title_texts([text])[0]) if len(filled) < 2 else None
        if found is None and filled and statement_title(text) is not None:
            found = statement_title(text) or "", None
        if found is not None:
            self._start_statement(section, i, *found)
        elif not self._read_header(section, i) and not self._read_caption(section, i, text):
            self._read_amounts(row_unit or section, section, block)

    def _enter(self, block: Block) -> Section:
        key = section_key(block)
        if not key:
            return self._flow
        if key not in self._tables:
            if key == "csv":
                split = any(_SPLIT_AMOUNT.search("|".join(b.cells or ())) for b in self.blocks)
                self._tables[key] = Section(
                    sheet=True, csv=True, split_amounts=split, sheet_marks=self._file
                )
            elif key.startswith("sheet:"):
                marks = marks_of(key[6:]).over(self._file)
                self._tables[key] = Section(
                    where=f"'{key[6:]}' 시트", sheet=True, sheet_marks=marks
                )
            else:
                section = replace(self._flow)
                last = self._last_table
                same = last is not None and last.header.width == len(block.cells or ())
                if last and same and not section.header.known:
                    # 나뉜 표의 뒷부분. 사이에 새 표의 이름이 있으면 pending이 남아 기간을 버린다
                    section.header, section.inherited = last.header, True
                self._tables[key] = section
                self._flow.unit_used, self._flow.pending = True, ""
                if self._flow.unit_stale:
                    self._flow.unit, self._flow.unit_blocked = None, False
                    self._flow.not_money = ""
        self._last_table = self._tables[key]
        return self._tables[key]

    def _start_statement(self, section: Section, i: int, title: str, period: Period | None) -> None:
        """재무제표 이름 줄. 앞 재무제표의 단위를 이어 쓰지 않는다."""
        text = normalize(self.blocks[i].text)
        mark = find_unit(text)
        if period is not None:
            self._single_year(section, i, (0, period))
        for s in (section,) if section.sheet else (section, self._flow):
            sheet = re.match(r"'.*' 시트", s.where)
            s.where = f"{sheet[0]} {title}" if sheet else title
            if mark is None:
                s.unit, s.unit_blocked, s.not_money = None, False, ""
            s.dates = (period,) if period else ()
            s.title, s.titled = marks_of(strip_unit(text)), True
            s.pending = ""
        self._last_table = None

    def _read_caption(self, section: Section, i: int, text: str) -> bool:
        """숫자가 없는 줄. 연결·추정 표시와 새 표의 이름, 연도 없는 열 제목을 적어 둔다."""
        cells = [c for c in self.blocks[i].cells or () if c.strip()]
        if len(cells) > 1:
            if (self.blocks[i].cells or ("",))[0].strip() or amount_tokens(cells):
                return False
            if not section.adjacent and any(scan_header(c) is None for c in cells):
                self._expect_header(section, " ".join(cells), len(cells))
            return True
        if split_line(text)[1]:
            return False
        found = read_caption(text)
        targets = (section,) if section.sheet else (section, self._flow)
        for s in targets:
            if found.marks.basis or found.title:
                basis = found.marks.basis or s.caption.basis
                s.caption, s.title = replace(found.marks, basis=basis), Marks()
            if found.title:
                s.unit_stale = s.unit_used
            if found.title or found.columns:
                self._expect_header(s, text, found.columns)
            if found.rates and "%" in text:
                s.not_money, s.unit, s.unit_blocked = "%", None, True
                s.unit_stale = False
        return True

    @staticmethod
    def _expect_header(section: Section, text: str, columns: int) -> None:
        section.pending, section.pending_columns = text, columns

    # ----- 단위 ----------------------------------------------------------------

    def _read_unit(self, section: Section, i: int, text: str) -> Section | None:
        """단위 표시를 적용한다. 금액 행에 적힌 단위는 그 행에만 쓰도록 따로 돌려준다."""
        block = self.blocks[i]
        mark = find_unit(text)
        if mark is None:
            return None
        rest = block.cells if block.cells is not None else text[mark.end :].split()
        label = strip_unit(row_label(block.cells or [text[: mark.start] + ")"])).strip("() ")
        if label and any(parse_number(c) is not None and one_period(c) is None for c in rest):
            return self._row_unit(section, mark)
        if "주당" in text:
            return None  # '주당순이익 (단위: 원)'은 표 전체의 단위가 아니다
        if mark.alone and label and not self._starts_table(i):
            return None  # 금액이 빈 '종업원 급여(원)' 행
        self._set_unit(section, mark)
        return None

    @staticmethod
    def _row_unit(section: Section, mark: UnitMark) -> Section:
        blocked = mark.unit is None
        name = "" if mark.money else mark.name
        return replace(section, unit=mark.unit, unit_blocked=blocked, not_money=name)

    def _starts_table(self, i: int) -> bool:
        """이 줄이나 바로 아래 줄이 기간 제목인가."""
        for block in self.blocks[i : i + 4]:
            cells = [normalize(c) for c in block.cells or (block.text,)]
            scans = [scan_header(strip_unit(c)) or [] for c in cells if c]
            if any(c.period for scan in scans for c in scan):
                return True
            if headed(cells[0])[1] is not None:
                return True
        return False

    def _set_unit(self, section: Section, mark: UnitMark) -> None:
        for s in (section,) if section.sheet else (section, self._flow):
            s.unit, s.unit_blocked = mark.unit, mark.unit is None
            s.not_money = "" if mark.money else mark.name
            s.unit_used = s.unit_stale = False
        if mark.unit is not None:
            self.units.append(mark.unit)
        elif mark.money:
            self.warnings.append(
                f"'{mark.name}' 단위는 읽지 못합니다. 원, 천원, 백만원, 억원으로 적은 표를 쓰세요"
            )

    # ----- 금액 행 ---------------------------------------------------------------

    def _read_amounts(self, unit: Section, section: Section, block: Block) -> None:
        cells: list[str] | None = None
        titles = section.header.cells
        if block.cells is not None:
            cells = self._own_cells([_CELL_SHARE.sub("", normalize(c)) for c in block.cells])
            label, tokens = row_label(cells), amount_tokens(cells)
        else:
            line = plain_line(block.text)
            if titles and titles[-1][1].kind == "note" and LAST_NOTES.search(line):
                # 끝의 주석 열에 '17,23'처럼 번호가 여럿이면 금액과 섞이지 않는다
                line, titles = LAST_NOTES.sub("", line), titles[:-1]
            label, tokens = split_line(line)
            titles = self._without_rate(titles, tokens, line)
        if all(parse_number(t) is None for t in tokens):
            return
        if section.pending and section.pending_columns:
            years = sum(1 for _, c in titles if c.period)
            if section.pending_columns == len(tokens) and len(tokens) != years + 1:
                self._forget_header(section, section.pending)
                titles, section.pending = (), ""
            elif section.pending_columns != len(tokens):
                section.pending = ""
        section.adjacent = False
        section.unit_used = True
        label, word = split_unit_word(strip_unit(label))
        if word is not None:
            unit = self._row_unit(section, word)
        account = match_account(label) if label else None
        if account is None:
            if label:
                self.unmatched.append(block.text)
            return
        section.fresh = False
        if section.pending and section.header.known:
            self.warnings.append(
                f"'{section.pending[:40]}' 아래에 기간 제목이 없어 앞 표의 기간을 이어 썼습니다. "
                "다른 표의 이름이나 제목이면 그 아래 값의 기간을 확인하세요"
            )
        section.pending = ""
        numbers = frozenset(abs(n) for t in tokens if (n := parse_number(t)))
        if reason := self._not_whole(unit, section, label):
            self.dropped.append(Dropped(account, None, block.text, reason, numbers, quiet=True))
            return
        self.periods.extend(
            self._dated_period(section, c.period) for _, c in section.header.cells if c.period
        )
        parts = segments(block.text) if cells is None else []
        if len(parts) > 1:
            both = "', '".join(split_line(part)[0] for part in parts)
            reason = f"한 줄에 이름이 여럿('{both}') 적혀 있어"
            for part in parts:
                name = match_account(split_line(part)[0])
                if name:
                    own = frozenset(abs(parse_number(t) or 0) for t in split_line(part)[1])
                    self.dropped.append(Dropped(name, None, part, reason, own))
            return
        listed = cells is None and re.search(r"\d,?$", label) is not None  # '매출액 5, 6 1,200 900'
        if cells is None and titles != section.header.cells and titles:
            fit = by_order(Header(cells=titles), tokens, listed)
        else:
            fit = self._assign(section, cells, tokens, listed)
        if isinstance(fit, str):
            self.dropped.append(Dropped(account, None, block.text, fit, numbers))
            return
        if cells is None:
            self._report_dash(section.header, fit, tokens, block)
            self._watch_notes(section.header, fit, tokens, block)
        loss = normalize_label(label) in LOSS_LABELS
        signs = {n > 0 for _, n in fit.amounts if n}
        if loss and len(signs) > 1:
            reason = "손실로 적힌 이름 아래에 음수와 양수가 섞여 있어 어느 해가 손실인지 알 수 없어"
            self.dropped.append(Dropped(account, None, block.text, reason, numbers))
            return
        doubt = fit.doubt
        named = all(not p.column for p, _ in fit.amounts)
        if account in _COSTS and False in signs and named:
            doubt = doubt or (_MIXED_COST_DOUBT if True in signs else _COST_DOUBT)
        for written, number in fit.amounts:
            period = self._dated_period(section, written)
            if number is None:
                reason = "한 기간에 금액이 둘 이상이고 어느 것이 합계인지 알 수 없어"
                self.dropped.append(Dropped(account, period, block.text, reason, numbers))
                self._mixed.append(section.header)
                continue
            value = -abs(number) if loss and number > 0 else number
            if account in _COSTS and signs == {False} and named:
                value = abs(number)
            row = (account, period, value, label, block)
            where = (unit.unit, unit.unit_blocked, section.where)
            self.rows.append(Row(*row, *where, doubt, section.header if fit.paired else None))

    @staticmethod
    def _without_rate(titles: Cells, tokens: list[str], line: str) -> Cells:
        """증감률 자리에 '흑자전환'이라고 적힌 행이면 그 열을 뺀 제목."""
        if not _TURNED.search(line) or any(c.holds == "text" for _, c in titles):
            return titles
        changes = [(n, c) for n, c in titles if c.change]
        rates = [n for n, c in changes if c.holds == "rate" or len(changes) == 1]
        if len(rates) != 1 or len(tokens) != len(titles) - 1 or any("%" in t for t in tokens):
            return titles
        return tuple((n, c) for n, c in titles if n != rates[0])

    def _own_cells(self, cells: list[str]) -> list[str]:
        """금액 뒤에 다른 계정의 이름이 또 나오면 거기서부터는 이 계정의 금액이 아니다."""
        first = next((n for n, c in enumerate(cells) if parse_number(c) is not None), len(cells))
        if not any(cells[:first]) and re.fullmatch(r"\d{1,6}", "".join(cells[first : first + 1])):
            cells = [*cells[:first], "", *cells[first + 1 :]]  # 이름 앞의 순번이나 계정 코드
            first = next((n for n, c in enumerate(cells) if parse_number(c) is not None), first)
        for n in range(first + 1, len(cells)):
            if match_account(cells[n]) is not None:
                name, rest = cells[n], cells[n + 1 :]
                numbers = frozenset(abs(v) for c in rest if (v := parse_number(c)))
                if numbers:
                    reason = "한 행에 다른 계정과 나란히 적혀 있어"
                    text = " ".join(c for c in [name, *rest] if c)
                    account = match_account(name) or ""
                    self.dropped.append(Dropped(account, None, text, reason, numbers))
                return cells[:n] + [""] * (len(cells) - n)
        return cells

    @staticmethod
    def _not_whole(unit: Section, section: Section, label: str) -> str:
        """회사 전체의 금액이 아닌 행이면 그 까닭."""
        if unit.not_money:
            return f"금액이 아니라 '{unit.not_money}' 단위로 적혀 있어"
        if foreign := section.foreign or section.marks.foreign:
            return f"'{foreign}' 표시 아래에 있어 회사 자신의 값인지 알 수 없어"
        if part := label_part(label):
            return f"이름에 붙은 '({part})'이 계정의 일부이거나 다른 뜻일 수 있어"
        return ""

    def _watch_notes(self, header: Header, fit: Fit, tokens: list[str], block: Block) -> None:
        """제목에 주석 열이 없는데 앞에 주석 번호가 붙은 행이 있는 표를 적어 둔다.

        그런 표의 '이자비용 17 3,200'은 첫 숫자가 주석 번호이고 한 해가 빈 행일 수 있다.
        """
        if header.has_note or not fit.amounts or not SMALL.match(tokens[0]):
            return
        first = parse_number(tokens[0])
        if fit.amounts[0][1] != first:
            self._noted.append(header)
        elif len(fit.amounts) > 1 and abs(fit.amounts[1][1] or 0) >= 100:
            self._small.append((header, block))

    def _report_dash(self, header: Header, fit: Fit, tokens: list[str], block: Block) -> None:
        columns = [c for c in header.order() if c.holds != "text"]
        dashes = [n for n, t in enumerate(tokens, 1) if t in {"-", "−", "–"}]
        count = sum(1 for c in columns if c.period)
        if not dashes or not any(c.kind == "skip" for c in columns[-2:]):
            return
        if len(fit.amounts) == count and len(tokens) < len(columns):
            end = "끝 " if dashes[-1] == len(tokens) else ""
            self.warnings.append(
                f"'{block.text[:60]}' 행의 {end}'-'를 금액 0으로 읽었습니다. 증감 열의 "
                "표시이고 한 해의 금액이 빈 것이면 기간이 틀리니 확인하세요"
            )

    # ----- 기간에 표시와 해를 더하기 ------------------------------------------------

    def _dated_period(self, section: Section, p: Period) -> Period:
        """표 위에 적힌 연결·별도, 추정 표시와 날짜를 제목의 기간에 더한다."""
        if p.column:
            return p
        marks, own = section.marks, [c for _, c in section.header.periods]
        year = {} if p.year is not None else _year_from(p, own, section.dates)
        p = p.model_copy(update={**year, "basis": p.basis or marks.basis})
        note = p.note
        if not note and not any(c.note for c in own):
            note = "추정" if marks.forecast else marks.partial if p.month is None else ""
        p = p.model_copy(update={"note": note})
        if p.year is not None and (p.term is not None or p.relative is not None):
            self._known.append(p)
        return p

    def _settle_years(self) -> None:
        """해 없이 '당기', '제10기'로만 적힌 값에, 문서의 다른 제목에서 알게 된 해를 붙인다."""
        settled = year_finder(self._known)
        self.rows = [replace(r, period=settled(r.period)) for r in self.rows]
        self.dropped = [
            replace(d, period=settled(d.period)) if d.period else d for d in self.dropped
        ]
        self.periods = [settled(p) for p in self.periods]

    def _assign(
        self, section: Section, cells: list[str] | None, tokens: list[str], listed: bool
    ) -> Fit | str:
        """행의 숫자를 기간에 맞춘다. 확실하지 않으면 까닭을 돌려준다."""
        header = section.header
        if section.split_amounts and cells is not None:
            return "금액의 쉼표에서 칸이 나뉘어 있어 (금액을 따옴표로 묶어 저장하세요)"
        if not header.known:
            return self._unnamed_columns(section, cells, tokens)
        if header.shifted:
            return header.shifted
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
        self, section: Section, cells: list[str] | None, tokens: list[str]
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


def _year_from(p: Period, own: Sequence[Period], dates: Sequence[Period]) -> dict[str, object]:
    """'당기 | 전기' 위에 적힌 '2025년 1월 1일부터 …'에서 그 열의 해를 정한다."""
    dates = [d for d in dates if d.year is not None]
    if not dates or p.undated:
        return {}
    newest = max(dates, key=lambda d: d.year or 0)
    terms = [c.term for c in own if c.term is not None]
    if p.term is not None and newest.term is not None:
        back = newest.term - p.term
    elif p.relative is not None and (newest.relative or any(c.relative == 0 for c in own)):
        back = p.relative - (newest.relative or 0)
    elif p.term is not None and p.relative is None and len(terms) == len(own):
        back = max(terms) - p.term
    else:
        return {}
    note = p.note or newest.note
    return {"year": (newest.year or 0) - back, "month": newest.month, "note": note}


def year_finder(known: Iterable[Period]) -> Callable[[Period], Period]:
    """기수와 당기·전기를 해로 바꾸는 함수. 문서 안에서 하나로 정해질 때만 바꾼다."""
    known = list(known)
    first = {p.year - (p.term or 0) for p in known if p.year and p.term is not None}
    current = {p.year + p.relative for p in known if p.year and p.relative is not None}
    months = {p.month for p in known if p.month}

    def settled(p: Period) -> Period:
        year = None
        if p.year is None and p.term is not None and len(first) == 1:
            year = min(first) + p.term
        elif p.year is None and p.relative is not None and len(current) == 1:
            year = min(current) - p.relative
        if year is None:
            return p
        month = p.month or (min(months) if len(months) == 1 and not p.note else None)
        return p.model_copy(update={"year": year, "month": month})

    return settled
