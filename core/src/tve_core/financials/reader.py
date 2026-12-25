"""재무제표 문서를 위에서 아래로 읽으며 행마다 기간과 금액 단위를 정한다.

표 행은 제목 행의 열 위치로 기간을 정한다. 빈 칸을 건너뛰고 순서로 맞추면 전기 값이 당기 값이
되기 때문이다. 기간을 확실히 정할 수 없는 값은 까닭과 함께 버린다.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import replace
from itertools import groupby

from tve_engine.models import CurrencyUnit

from ..documents.models import Block
from ..evidence.verify import compact, normalize
from .accounts import (
    ACCOUNT_LABELS,
    LOSS_LABELS,
    label_part,
    match_account,
    normalize_label,
    odd_account,
    parse_number,
    part_of,
)
from .captions import (
    COMPANY_CELL,
    MAYBE_RATES,
    SURE_RATES,
    Marks,
    company_name,
    dated_title,
    foreign_word,
    is_harmless,
    is_known_group,
    marks_in_name,
    marks_of,
    month_doubt,
    name_year,
    read_caption,
    statement_title,
    without_number,
)
from .checks import CheckReader
from .columns import (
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
from .context import NO_BASIS
from .dating import dated_period, year_finder
from .layout import arranged
from .lines import (
    LAST_NOTES,
    attached_unit,
    broken_name,
    is_note_word,
    joined,
    plain_line,
    row_label,
    section_key,
    segments,
    split_line,
    unread_pieces,
)
from .notes import Note
from .partial import without_range
from .periods import (
    Period,
    has_event_date,
    is_lead_word,
    one_period,
    scan_header,
    title_texts,
)
from .primary import COST_DOUBT
from .scope import mark_used, next_statement, open_level, saw_row, set_caption, softened
from .sides import split_sides, split_spans
from .signs import by_count, fit_signs
from .state import Dropped, Row, Section, Source
from .titles import EVENT_LABEL, headed, is_event
from .units import UnitMark, find_unit, find_units, split_unit_word, strip_unit
from .vocabulary import is_plain_title

# CSV에서 따옴표 없이 쓴 '1,500,000'은 '1 | 500 | 000'으로 나뉜다. 0으로 시작하는 조각으로 알아본다
_SPLIT_AMOUNT = re.compile(r"(?:^|\|)[(△▲\-]?\d{1,3}\|(?:\d{3}\|)*0\d\d\)?(?:\||$)")
_TURNED = re.compile(r"(?:흑자|적자)\s?(?:전환|지속)\s*$")
_CELL_SHARE = re.compile(r"(?<=[\d)])\s*\(\s*[\d.,]+\s*%\s*\)$")  # '1,500 (100%)'
_COSTS = {"cogs", "sga", "depreciation", "amortization", "interest_expense"}
_TOTAL = re.compile(r"[(\[]?(?:합계|소계|총계|계)[)\]]?")
# 계정 아래에 다시 나뉜 행의 이름: 한 해의 결산한 금액인 것과, 계획이나 한 해의 일부인 것
_WHOLE_ROW = re.compile(r"\(?(?:실적치?|결산|확정|연간|통기)(?:\([A-Z]\))?\)?")
_PART_ROW = re.compile(
    r"\(?(?:계획|목표|추정|예상|예산|전망|잠정|가결산|가마감|(?:[상하]반기|제?[1-4]분기|[1-4]Q)(?:누[계적])?|당기|당분기|당반기|누계|누적)치?"
    r"(?:\([A-Z]\))?\)?"
)
_CUT_NAME = re.compile(r"^(?:\d+\.\s*)?[^\d.]*(?:종속|관계|공동)\s?기업[^\d.]*(?:및|,)$")
_INDEX_LINE = re.compile(r"(?:[.·]\s?){6,}\s*\d*\s*$")  # 차례의 '연결재무제표......26'
_ACCOUNT_CODE = re.compile(r"\d{1,6}")
_CUT_CELL = re.compile(r"\W*\d[\d,. ]*(?:,\s*\d{3}|\d{3},|\.\d{3}\.\d{3})\W*(?:[천백만억]*원)?\W*")
_DOTTED = re.compile(r"\W?[1-9]\d{0,2}\.\d{3}\W?")  # 쉼표 대신 점을 찍은 '900.000'
# 음수가 될 수 있는 계정
_SIGNED = {"gross_profit", "operating_income", "net_income", "total_equity"}
_BALANCES = {
    "total_assets",
    "total_liabilities",
    "current_assets",
    "current_liabilities",
    "receivables",
    "inventories",
    "payables",
}
_NEGATIVE_DOUBT = (
    "음수로 적혀 있습니다. 잔액이나 한 해의 금액이 아니라 변동액이나 차감액이면 쓸 수 없으니 "
    "확인하세요"
)
_SUBTOTAL_DOUBT = "'소계'를 계정 전체의 금액으로 읽었습니다. 다른 묶음이 더 있으면 확인하세요"
_MIXED_COST_DOUBT = "비용에 음수와 양수가 섞여 있습니다. 부호와 금액을 원문과 비교하세요"


def _running_lines(blocks: Sequence[Block]) -> dict[str, int]:
    """여러 쪽의 맨 위나 맨 아래에 되풀이되는 줄과 처음 나온 쪽. 값의 뜻을 바꾸는 줄은 뺀다."""
    pages: dict[int, list[str]] = {}
    for b in blocks:
        if b.anchor.page is not None and b.cells is None:
            pages.setdefault(b.anchor.page, []).append(b.text)
    seen: dict[str, list[int]] = {}
    for page, lines in pages.items():
        for text in dict.fromkeys([*lines[:2], *lines[-2:]]):
            seen.setdefault(compact(text), []).append(page)
    out: dict[str, int] = {}
    for texts in pages.values():
        for text in texts:
            key = compact(text)
            if len(seen.get(key, [])) < 2 or re.search(r"\d", key) or statement_title(text):
                continue
            found = read_caption(text)
            named = found.marks != Marks() or found.title or found.doubt or found.rates
            if not (named or is_lead_word(text) or find_unit(text)):
                out[key] = min(seen[key])
    return out


def _is_dated_title(text: str, tokens: Sequence[str]) -> bool:
    """'2025 1H 실적', '손익 2025.01 - 2025.09'처럼 줄에 적힌 숫자가 제목에 적은 기간뿐인가."""
    if match_account(split_line(text)[0]) or marks_of(text) == Marks():
        return False
    # 해가 네 자리일 때만 뺀다. '비유동자산 25.6 - 25.6'은 금액의 줄이다
    left = tokens
    if re.search(r"(?<!\d)(?:19|20)\d{2}\s?[./\-]", text):
        left = split_line(without_range(without_number(text)))[1]
    return any(all(re.fullmatch(r"(?:19|20)\d{2}", t) for t in some) for some in (tokens, left))


def _is_sub_row(name: str) -> bool:
    return any(p.fullmatch(compact(name)) for p in (_WHOLE_ROW, _PART_ROW))


class StatementReader(CheckReader):
    """문서를 위에서 아래로 읽으며 기간·단위를 적용한다."""

    def __init__(self, blocks: Sequence[Block], name: str = "") -> None:
        self.blocks = arranged(split_sides(split_spans(blocks)))
        self.rows: list[Row] = []
        self.periods: list[Period] = []
        self.unmatched: list[str] = []
        self.dropped: list[Dropped] = []
        self.units: list[CurrencyUnit] = []
        self.warnings: list[str] = []
        named = marks_in_name(name.rpartition(".")[0])
        # 파일 이름의 '계획', '전망'은 문서의 이름일 뿐일 수 있어 '추정'만 믿는다
        self._file = replace(named, forecast="추정" in name, plan=False)
        self.sources: list[Source] = []
        self.main: set[int] = set()  # 재무제표 본표의 번호
        self.annotated = False  # 주석이 달린 긴 문서
        self._told: list[tuple[int, str]] = []  # 표 하나에 관한 경고와 그 표
        self._period_sources: list[int] = []
        self._notes_above: list[Note] = []
        self._company = company_name(name.rpartition(".")[0].replace("_", " "))
        self._known_names = compact(name)
        self._running = _running_lines(self.blocks)
        self._reading = -1
        self._ruled = False
        year = name_year(name.rpartition(".")[0])
        self._file_dates = (Period(year=year, relative=0),) if year else ()
        self._flow = Section(sheet_marks=self._file, file_dates=self._file_dates)
        self._tables: dict[str, Section] = {}
        self._last_table: Section | None = None
        self._mixed: list[Header] = []  # 오른쪽이 합계가 아닌 행이 나온 표의 제목
        self._unnamed = 0
        self._titled_basis: dict[str, str] = {}  # 재무제표 이름에 직접 적힌 연결·별도
        self._title_years: list[int | None] | None = None  # 한 해만 적은 표들의 해
        self._noted: list[Header] = []  # 제목에 없는 주석 번호가 붙은 행이 있는 표의 제목
        self._doubtful: list[Block] = []  # 옆의 금액에 견주어 한 숫자만 아주 작은 행
        self._small: list[tuple[Header, Block]] = []  # 첫 금액이 주석 번호처럼 작은 행
        self._line_above = ""  # 이름이 두 줄에 나뉘었는지 볼 바로 윗줄
        self._crowded: list[tuple[Header, Block]] = []
        self._ordered: list[tuple[Header, Block]] = []
        self._rated: list[Header] = []
        self._rate_last: list[tuple[Header, Block, str]] = []
        self._remark_noted: list[Header] = []
        self._remark_small: list[tuple[Header, Block]] = []
        self._known: list[Period] = []  # 기수나 당기·전기와 해가 함께 적힌 제목의 기간

    def read(self) -> StatementReader:
        for page, group in groupby(range(len(self.blocks)), lambda i: self.blocks[i].anchor.page):
            if page is None:
                for i in group:
                    self._block(i)
            else:
                self._page(list(group))
        self._drop_crowded()
        self._drop_shares()
        self._doubt_scale()
        self._settle_years()
        self._apply_notes()
        self._prefer_later()
        self._prefer_statements()
        self._report_sources()
        self._report_doubts()
        return self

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
        # 같은 행이 글줄과 표에 같은 수만큼 나오면 차례로 짝짓는다
        texts = Counter(compact(self.blocks[i].text) for rows in tables.values() for i in rows)
        places = {k: found for k, found in states.items() if len(found) in (1, texts[k])}
        passed: Counter[str] = Counter()
        for rows in tables.values():
            here = {k: found[min(passed[k], len(found) - 1)] for k, found in places.items()}
            self._flow, self._last_table = self._state_of_table(rows, here, states, after), None
            passed.update(compact(self.blocks[i].text) for i in rows)
            self._ruled = True
            for i in rows:
                self._block(i)
            self._ruled = False
        self._flow = after
        # 표에서 기간까지 읽은 행은 글줄로 다시 읽지 않는다. 빈 칸 때문에 다른 해의 값이 될 수 있다
        read = "\n".join(compact(r.block.text) for r in self.rows[before:] if not r.period.column)
        self.rows.extend(r for r in from_text if compact(r.block.text) not in read)

    def _state_of_table(
        self,
        rows: list[int],
        here: dict[str, Section],
        states: dict[str, list[Section]],
        after: Section,
    ) -> Section:
        """표의 금액 행과 같은 글줄을 찾아 그 자리의 단위·기간을 쓴다."""
        for i in rows:
            same = here.get(compact(self.blocks[i].text))
            if same is not None and amount_tokens(self.blocks[i].cells or ()):
                return replace(same)
        every = [s for group in states.values() for s in group]
        if any((s.unit, s.header) != (after.unit, after.header) for s in every if s.unit):
            return Section(where=after.where, sheet_marks=after.sheet_marks)
        return replace(after, source=-1)

    def _block(self, i: int) -> None:
        block = self.blocks[i]
        above = self.blocks[i - 1] if i else block
        self._line_above = above.text if above.cells is None and block.cells is None else ""
        section = self._enter(block)
        text = normalize(block.text)
        if block.cells is None and (self._is_running(block, text) or _INDEX_LINE.search(text)):
            return
        if block.cells is None and section.used and _CUT_NAME.search(text):
            return  # 두 줄에 나뉜 행 이름의 앞줄: '8. 종속기업, 공동기업 및'
        filled = [c for c in block.cells or () if c.strip()]
        row_unit = self._read_unit(section, i, text)
        if self._read_note(section, block, text):
            return
        alone = len(filled) < 2
        if alone and not strip_unit(text).strip("()[] "):
            self._new_unit_line(section, block, text)
        found = dated_title(title_texts([text])[0]) if alone else None
        if found is None and filled and statement_title(text) is not None:
            found = statement_title(text) or "", None
        if found is not None:
            self._start_statement(section, i, *found)
            self._pass_line(section, text)
            return
        if alone:
            self._watch_span(section, text)
        if not alone and self._read_state_row(section, block):
            return
        second = section.adjacent and section.source >= 0
        # 금액을 읽은 표 뒤에 글이 있고 제목 줄이 다시 나오면 다른 표다. 앞 표의 단위를 잇지 않는다
        stale = section.unit_stale
        again = section.unit_used and section.used and bool(section.above)
        again = again and not self._goes_on(section, block, text)
        section.unit_stale = stale or (again and not self._ruled)
        # '2025년 3분기 실적'은 열의 제목이 아니라 아래에 놓인 표들의 제목이다
        named = alone and re.search(r"실적|결산", text) and read_caption(text).marks.partial
        header = not (named and one_period(text)) and self._read_header(section, i)
        section.unit_stale &= stale
        if header:
            titles = list(block.cells or (text,))
            if second:
                self._more_heading(section, titles)
            else:
                self._open_source(section, titles)
        elif self._read_caption(section, i, text):
            self._pass_line(section, text)
        else:
            self._read_amounts(row_unit or section, section, block)
            if len(re.findall(r"\d\s*%", text)) > 1:
                section.adjacent = False  # '부채비율 92.3% 100.0%' 뒤의 제목은 새 표의 제목이다

    def _is_running(self, block: Block, text: str) -> bool:
        """쪽마다 되풀이되는 머리글과 바닥글. 처음 나온 것만 읽는다."""
        key = compact(text)
        first = self._running.get(key)
        return first is not None and block.anchor.page != first

    def _new_unit_line(self, section: Section, block: Block, text: str) -> None:
        """금액 행 뒤에 단위만 적힌 줄이 또 나오면 새 표다. 제목 없이 금액이 오면 알린다."""
        for s in self._targets(section):
            moved = block.anchor.page is not None and block.anchor.page != s.page
            if s.used and s.header.known and not (s.pending or moved):
                s.pending = text

    def _enter(self, block: Block) -> Section:
        key = section_key(block)
        if not key:
            return self._flow
        if key not in self._tables:
            if key == "csv":
                split = any(_SPLIT_AMOUNT.search("|".join(b.cells or ())) for b in self.blocks)
                self._tables[key] = Section(
                    sheet=True,
                    csv=True,
                    split_amounts=split,
                    sheet_marks=self._file,
                    file_dates=self._file_dates,
                )
            elif key.startswith("sheet:"):
                marks = marks_in_name(key[6:]).over(self._file)
                year = name_year(key[6:])
                self._tables[key] = Section(
                    where=f"'{key[6:]}' 시트",
                    sheet=True,
                    sheet_marks=marks,
                    file_dates=self._file_dates,
                    name_dates=(Period(year=year, relative=0),) if year else (),
                )
                self._add_doubt(self._tables[key], read_caption(key[6:]).doubt)
            else:
                section = replace(self._flow)
                last = self._last_table
                same = last is not None and last.header.width == len(block.cells or ())
                if last and same and not section.header.known:
                    # 나뉜 표의 뒷부분. 사이에 새 표의 이름이 있으면 pending이 남아 기간을 버린다
                    section.header, section.inherited = last.header, True
                self._tables[key] = section
                self._flow.unit_used, self._flow.pending = True, ""
                self._flow.used, self._flow.above, self._flow.doubts = True, (), ()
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
        before = section.where
        for s in self._targets(section):
            ended = open_level(s, text)
            s.leave_table()
            again = title in before
            doubt = next_statement(s, text) or ended
            if doubt and doubt not in s.doubts:
                s.doubts = (*s.doubts, doubt)
            self._watch_basis(s, title, text)
            sheet = re.match(r"'.*' 시트", s.where)
            s.where = f"{sheet[0]} {title}" if sheet else title
            if mark is None:
                s.unit, s.unit_blocked, s.not_money = None, False, ""
            s.dates = (period,) if period else ()
            s.flow, s.renamed = title if title == "현금흐름표" else "", ""
            s.balances = title in ("재무상태표", "대차대조표")
            # 해와 달이 함께 적혀 있으면 그 해에만 걸리는 날짜로 읽는다
            s.title, s.titled = marks_of(strip_unit(text), months=period is None), True
            if s.used and not again:
                s.span = None
            s.span = period or s.span
            s.pending = text if s.header.known and not again and s.used else ""
            s.pending_columns, s.rates = 0, ""
            s.used = s.used and again
        self._last_table = None

    def _read_caption(self, section: Section, i: int, text: str) -> bool:
        """금액이 없는 줄. 누구의 어떤 값인지 알리는 표시, 새 표의 이름, 열 제목을 적어 둔다.

        뜻을 모르는 줄도 적어 둔다. 그 아래에 새 제목 없이 금액이 오면 경고한다.
        """
        cells = [c for c in self.blocks[i].cells or () if c.strip()]
        if len(cells) > 1:
            self._watch_company(section, text, alone=False)
            saw_row(self._targets(section), [normalize(c) for c in cells])
            return self._text_row(section, i, text, cells)
        tokens = split_line(attached_unit(without_number(text))[0])[1]
        cut = [] if tokens else unread_pieces(text)
        if cut and match_account(plain_line(text).partition(cut[0])[0]):
            return False  # 숫자로 읽지 못한 금액이 있는 계정 행
        if tokens and not _is_dated_title(text, tokens):
            # '시나리오 1 (낙관)', '표 3 경쟁사 재무현황 2'의 숫자는 금액이 아니다
            if all(re.fullmatch(r"\d{1,2}", t) for t in tokens) and not match_account(text):
                self._add_doubt(section, read_caption(text).doubt)
            return False
        found, month = read_caption(text), month_doubt(text)
        words = text.split()
        if is_lead_word(words[0]) or COMPANY_CELL.fullmatch(words[0]):
            saw_row(self._targets(section), words)
        for s in self._targets(section):
            ended = open_level(s, text)
            if found.title:
                over = set_caption(s, softened(found.marks, text), text) or ended
                s.title, s.renamed = Marks(), ""
            elif is_plain_title(without_number(strip_unit(text))):
                s.renamed = text  # 표 안의 묶음 이름일 수도 있다. 기간 제목이 오면 새 표로 본다
            basis = self._chapter_basis(s, text) or found.marks.basis
            if basis:
                s.caption = replace(s.caption, basis="" if basis == NO_BASIS else basis)
            if found.title or found.flow:
                s.flow, s.balances = found.flow, False
            if found.title:
                s.leave_table()
                s.unit_stale, s.doubts, s.rates = s.unit_used, (), found.rates
                s.doubts = (over,) if over else ()
                s.dates = () if s.used else s.dates
                s.span, s.used = None if s.used else s.span, False
            told = any(f"'{text[:40]}' 행" in w for w in self.warnings[-1:])
            under = s.fresh and s.header.known  # 기간 제목 바로 아래의 '종업원 수 25명 21명', 'A B'
            each = found.columns == len(s.header.periods) and not s.header.width
            columns = found.columns and not (under and each)
            unknown = found.unknown and not (s.pending or told or under)
            s.month_line = month if month[0] else s.month_line
            if found.title or columns or unknown:
                self._expect_header(s, text, found.columns)
            if found.rates not in ("", SURE_RATES, MAYBE_RATES):
                s.not_money, s.unit, s.unit_blocked = found.rates, None, True
                s.unit_stale = False
        self._watch_company(section, text, alone=not found.doubt)
        self._add_doubt(section, found.doubt)
        return True

    def _text_row(self, section: Section, i: int, text: str, cells: list[str]) -> bool:
        """글만 적힌 표 행. 기간 열마다 다른 말이 있으면 새 열 제목일 수 있다."""
        raw = [normalize(c) for c in self.blocks[i].cells or ()]
        if amount_tokens(raw):
            return False
        if COMPANY_CELL.fullmatch(compact(raw[0])):
            if foreign := foreign_word(text):
                section.caption = replace(section.caption, foreign=foreign)
            return True
        if has_event_date(text) or is_event(raw[0]) or EVENT_LABEL.search(raw[0]):
            return not raw[0]
        if not raw[0]:
            if not section.adjacent and any(scan_header(c) is None for c in cells):
                self._expect_header(section, " ".join(cells), len(cells))
            return True
        columns = [raw[n] for n, _ in section.header.periods if n < len(raw) and raw[n]]
        titled = len(columns) > 1 and len(set(columns)) > 1 and not section.adjacent
        if titled and match_account(raw[0]) is None and not is_harmless(text):
            self._expect_header(section, text, 0)
        return False

    @staticmethod
    def _expect_header(section: Section, text: str, columns: int) -> None:
        section.pending, section.pending_columns = text, columns

    def _name_table(self, section: Section) -> None:
        for s in self._targets(section):
            if s.renamed:
                s.rates = ""
                if doubt := next_statement(s, s.renamed):
                    self._add_doubt(s, doubt)
                s.title, s.renamed = marks_of(strip_unit(s.renamed)), ""
                if s.used:
                    s.span, s.dates = None, ()

    # ----- 단위 ----------------------------------------------------------------

    def _read_unit(self, section: Section, i: int, text: str) -> Section | None:
        """단위 표시를 적용한다. 금액 행에 적힌 단위는 그 행에만 쓰도록 따로 돌려준다."""
        block = self.blocks[i]
        first = (block.cells or ("",))[0]
        mark = find_unit(text) or self._unit_cells(block) or find_unit(first)
        if mark is None:
            return None
        rest = block.cells if block.cells is not None else text[mark.end :].split()
        label = strip_unit(row_label(block.cells or [text[: mark.start] + ")"])).strip("() ")
        if label and any(parse_number(c) is not None and one_period(c) is None for c in rest):
            return self._row_unit(section, mark)
        if "주당" in strip_unit(text):
            return None  # '주당순이익 (단위: 원)'은 표 전체의 단위가 아니다
        if (
            mark.alone
            and label
            and not (section.adjacent or is_lead_word(label) or self._starts_table(i))
        ):
            return None  # 금액이 빈 '종업원 급여(원)' 행
        others = {m.unit for m in find_units(text) if m.money}
        if len(others) > 1:
            self.warnings.append(
                f"'{text[:60]}'에 금액 단위가 둘 이상 적혀 있어 그 아래 값의 단위를 정하지 "
                "않았습니다. 단위를 원문에서 확인하세요"
            )
            for s in self._targets(section):
                s.unit, s.unit_blocked, s.unit_text, s.not_money = None, True, "", ""
                s.unit_used = s.unit_stale = False
            return None
        self._set_unit(section, mark)
        return None

    @staticmethod
    def _unit_cells(block: Block) -> UnitMark | None:
        """기간 제목 아래의 '백만원 | % | 백만원 | %' 행: 칸 전체가 단위인 칸."""
        cells = [normalize(c) for c in block.cells or ()]
        filled = [c for c in cells[1:] if c]
        if amount_tokens(cells) or not filled:
            return None
        marks = [find_unit(f"({c})") for c in filled]
        money = [m for m in marks if m and m.unit is not None]
        others = [
            c for c, m in zip(filled, marks, strict=True) if m is None and scan_header(c) is None
        ]
        return money[0] if money and not others else None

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
        for s in self._targets(section):
            s.unit, s.unit_blocked, s.unit_text = mark.unit, mark.unit is None, mark.name
            s.not_money = "" if mark.money else mark.name
            s.unit_used = s.unit_stale = False
            # 금액의 단위가 적힌 표는 앞에서 읽은 '지분율', '비중'의 표가 아니다
            s.rates = "" if mark.unit and (s.passed or s.renamed) else s.rates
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
        listed = False
        if block.cells is not None:
            cells = [joined(_CELL_SHARE.sub("", normalize(c))) for c in block.cells]
            cells = self._own_cells(cells)
            label, tokens = row_label(cells), amount_tokens(cells)
            broken = [c for c in cells[1:] if self._is_cut(c)]
        else:
            line, written = attached_unit(plain_line(block.text))
            if written and (mark := find_unit(f"({written})")):
                unit = self._row_unit(section, mark)  # '매출액 1,500,000천원'
            if titles and titles[-1][1].kind == "note" and LAST_NOTES.search(line):
                # 끝의 주석 열에 '17,23'처럼 번호가 여럿이면 금액과 섞이지 않는다
                line, titles = LAST_NOTES.sub("", line), titles[:-1]
            label, tokens = split_line(line)
            if any(c.holds == "code" for _, c in titles) and tokens:
                # '과목 코드 2025년' 아래의 '매출원가 101'에서 101은 금액이 아니다
                titles = tuple((n, c) for n, c in titles if c.holds != "code")
                tokens = tokens[1:] if _ACCOUNT_CODE.fullmatch(tokens[0]) else tokens
                if not tokens:
                    return
            titles = self._without_rate(titles, tokens, line)
            broken = unread_pieces(line)
            if broken and not tokens:
                label = line.partition(broken[0])[0]
        if not broken and all(parse_number(t) is None for t in tokens):
            return
        label, word = split_unit_word(strip_unit(label))
        if word is not None:
            unit = self._row_unit(section, word)
        account = match_account(label) if label else None
        group = ""
        if cells is not None:
            account, label, group = self._grouped(section, cells, account, label)
            if account and (split := self._part_row(cells)):
                reason = f"계정 아래에 나누어 적은 '{split}' 금액이어서"
                self.dropped.append(Dropped(account, None, block.text, reason, quiet=True))
                self._enter_table(section, block.anchor.page)
                section.adjacent, section.unit_used = False, True
                return
        whole, reason = broken_name(self._line_above, label)
        if whole and len(tokens) > 1 and section.header.known:
            self.dropped.append(Dropped(whole, None, block.text, reason))
            self._enter_table(section, block.anchor.page)
            section.adjacent, section.unit_used = False, True
            return
        odd = None if account or not label else odd_account(label)
        if broken and not tokens and account is None:
            return
        self._first_amounts(section, titles, tokens)
        if section.header.cells != titles and not section.header.known:
            titles = ()
        section.adjacent = section.fresh = False
        if section.header.known:
            section.passed = section.passed or (section.dates, section.span)
        section.unit_used = True
        mark_used(self._targets(section), account=(account or odd) is not None)
        if account is None and odd is None:
            if (part := part_of(label)) and section.header.known:
                reason = f"'{part[1]}'만으로는 {ACCOUNT_LABELS[part[0]]}의 전부인지 알 수 없어"
                self.dropped.append(Dropped(part[0], None, block.text, reason, quiet=True))
            if label:
                self.unmatched.append(block.text)
                if cells is None and section.header.known and tokens:
                    self._watch_unmatched(section.header, tokens, block)
            return
        self._enter_table(section, block.anchor.page)
        numbers = frozenset(abs(n) for t in tokens if (n := parse_number(t)))
        if account is None:
            account, rest = odd or ("", "")
            reason = f"이름에 붙은 '{rest}'의 뜻을 알 수 없어"
            self.dropped.append(Dropped(account, None, block.text, reason, numbers))
            return
        broken = broken or [t for t in tokens if _DOTTED.fullmatch(t)]
        if reason := self._not_whole(unit, section, label, account):
            self.dropped.append(Dropped(account, None, block.text, reason, numbers, quiet=True))
            return
        if group:
            reason = f"앞 칸에 '{group}'이 적혀 있어 회사 전체의 값인지 알 수 없어"
            self.dropped.append(Dropped(account, None, block.text, reason, numbers))
            return
        for _, c in section.header.cells:
            if c.period:
                self._saw(section, self._dated_period(section, c.period))
        if broken:
            reason = f"'{broken[0]}'을 숫자로 읽지 못해"
            self.dropped.append(Dropped(account, None, block.text, reason))
            return
        if cells is None and re.fullmatch(r"\(\d{1,2}\)", tokens[0]) and len(tokens) > 1:
            # '재고자산 (1) 150,000'의 (1)은 주석 번호다. 손실일 수 있는 계정이면 알 수 없다
            large = abs(parse_number(tokens[1]) or 0) >= 1000
            if large and account in _SIGNED and len(tokens) <= len(section.header.periods):
                reason = "첫 숫자가 주석 번호인지 음수 금액인지 알 수 없어"
                self.dropped.append(Dropped(account, None, block.text, reason, numbers))
                return
            if large:
                tokens, listed = tokens[1:], True
        parts = segments(block.text) if cells is None else []
        if len(parts) > 1:
            self._drop_parts(parts)
            return
        # '매출액 5, 6 1,200 900'
        listed = listed or (cells is None and re.search(r"\d,?$", label) is not None)
        fit, tokens = self._fit(section, titles, cells, tokens, listed, account)
        if cells is None and titles == section.header.cells:
            self._watch_order(section.header, fit, tokens, block)
        if isinstance(fit, str):
            self.dropped.append(Dropped(account, None, block.text, fit, numbers))
            return
        if cells is None:
            self._report_dash(section.header, fit, tokens, block)
            self._watch_notes(section.header, fit, tokens, block)
        if re.search(r"소\s*계$", label) and not fit.doubt:
            fit = replace(fit, doubt=_SUBTOTAL_DOUBT)
        self._keep_values(unit, section, block, account, label, fit, numbers)
        self._watch_remark(section, self._remark(cells, block))

    def _fit(
        self,
        section: Section,
        titles: Cells,
        cells: list[str] | None,
        tokens: list[str],
        listed: bool,
        account: str,
    ) -> tuple[Fit | str, list[str]]:
        """행의 숫자를 기간에 맞춘 결과와 그때의 토큰."""
        if cells is not None:
            return self._assign(section, cells, tokens, listed), tokens
        if not section.header.known:
            tokens = list(by_count(tokens, section.count))
            return self._assign(section, cells, tokens, listed), tokens

        def fit(tried: Sequence[str]) -> Fit | str:
            if titles and titles != section.header.cells:
                return by_order(Header(cells=titles), tried, listed)
            return self._assign(section, None, list(tried), listed)

        if account not in _SIGNED | _COSTS:
            return fit(tokens), tokens
        columns = [c for _, c in titles]
        notes = sum(1 for c in columns if c.kind == "note")
        remarks = sum(1 for c in columns if c.holds == "text" or c.kind == "word")
        count = len(columns) - notes - remarks
        widths = {count, count + notes, count + notes + remarks}
        found, used = fit_signs(tokens, fit, widths, signed=account in _SIGNED)
        return found, list(used)

    @staticmethod
    def _remark(cells: list[str] | None, block: Block) -> str:
        """금액 뒤에 글로 적힌 비고."""
        if cells is None:
            m = re.search(r"(?<=[\d)%\-])\s+((?:\d{4}\s*년|[가-힣(]).*)$", normalize(block.text))
            return m[1] if m else ""
        last = max((n for n, c in enumerate(cells) if parse_number(c) is not None), default=0)
        return " ".join(c for c in cells[last + 1 :] if c)

    def _keep_values(
        self,
        unit: Section,
        section: Section,
        block: Block,
        account: str,
        label: str,
        fit: Fit,
        numbers: frozenset[float],
    ) -> None:
        """기간에 맞춘 금액의 부호를 정해 읽은 값으로 적어 둔다."""
        loss = normalize_label(label) in LOSS_LABELS
        signs = {n > 0 for _, n in fit.amounts if n}
        if loss and len(signs) > 1:
            reason = "손실로 적힌 이름 아래에 음수와 양수가 섞여 있어 어느 해가 손실인지 알 수 없어"
            self.dropped.append(Dropped(account, None, block.text, reason, numbers))
            return
        doubt = fit.doubt
        named = all(not p.column for p, _ in fit.amounts)
        if account in _COSTS and False in signs and named:
            doubt = doubt or (_MIXED_COST_DOUBT if True in signs else COST_DOUBT)
        if False in signs and named and account in _BALANCES | {"revenue"}:
            doubt = doubt or _NEGATIVE_DOUBT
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
            paired = section.header if fit.paired else None
            self.rows.append(Row(*row, *where, doubt, paired, section.source))

    def _first_amounts(self, section: Section, titles: Cells, tokens: list[str]) -> None:
        """연도 없는 열 제목 아래의 첫 금액. 열의 수가 숫자의 수와 같으면 앞 표의 기간을 버린다."""
        if not (section.pending and section.pending_columns):
            return
        years = sum(1 for _, c in titles if c.period)
        if section.pending_columns == len(tokens) and len(tokens) != years + 1:
            self._forget_header(section, section.pending)

    def _enter_table(self, section: Section, page: int | None) -> None:
        """계정 행을 만났다. 그 위에 뜻을 모르는 줄이 있었으면 알리고 표의 글을 적어 둔다."""
        if section.forgotten and not section.header.known:
            text = section.forgotten[:40]
            opened = section.source >= 0 and self.sources[section.source].heading
            if not opened or compact(opened)[:20] != compact(section.forgotten)[:20]:
                self._open_source(section, [section.forgotten])
            why = "앞 표의 기간을 쓰지 않았습니다" if section.lost else "기간을 붙이지 않았습니다"
            self._tell(
                f"'{text}' 행부터는 어느 기간의 값인지 알 수 없어 {why}. "
                "그 아래 값은 원문을 보고 직접 입력하세요",
                section.source,
            )
            section.forgotten = ""
        carried = ""
        if section.pending and section.header.known:
            carried = (
                f"'{section.pending[:40]}' 아래에 기간 제목이 없어 앞 표의 기간을 이어 썼습니다. "
                "다른 표의 이름이나 제목이면 그 아래 값의 기간을 확인하세요"
            )
        section.pending = ""
        if carried or (section.doubts and section.source >= 0):
            self._carry_on(section, carried)
        self._use_source(section)
        marks = section.marks
        section.accounted |= not (section.foreign or marks.foreign or marks.forecast)
        for s in self._targets(section):
            s.page = page

    def _drop_parts(self, parts: list[str]) -> None:
        both = "', '".join(split_line(part)[0] for part in parts)
        reason = f"한 줄에 이름이 여럿('{both}') 적혀 있어"
        for part in parts:
            name = match_account(split_line(part)[0])
            if name:
                own = frozenset(abs(parse_number(t) or 0) for t in split_line(part)[1])
                self.dropped.append(Dropped(name, None, part, reason, own))

    @staticmethod
    def _is_cut(cell: str) -> bool:
        """금액의 일부로 보이지만 숫자로 읽지 못한 칸: '59,000원(주)', '905,'."""
        if amount_tokens([cell]) or one_period(cell) or match_account(cell):
            return False
        return not is_note_word(cell) and _CUT_CELL.fullmatch(cell) is not None

    @staticmethod
    def _grouped(
        section: Section, cells: list[str], account: str | None, label: str
    ) -> tuple[str | None, str, str]:
        """계정 이름 앞에 묶음 이름의 칸이 있는 행. 계정, 그 이름, 뜻을 모르는 묶음을 돌려준다."""
        first = next((n for n, c in enumerate(cells) if parse_number(c) is not None), len(cells))
        names = [(n, c) for n, c in enumerate(cells[:first]) if c]
        if not names:
            return account, label, ""
        if names[0][0] == 0 and (account is None or len(names) == 1):
            section.group = ""
        first_account = match_account(names[0][1])
        below = section.group_account if names[0][0] else ""
        if len(names) == 1 and below and _is_sub_row(names[0][1]):
            return match_account(below), f"{below} {names[0][1]}", ""  # '| 실적'
        if names[0][0] == 0:
            section.group_account = names[0][1] if first_account else ""
        if first_account and len(names) == 2 and _is_sub_row(names[1][1]):
            return first_account, names[0][1], ""  # '매출액 | 실적'
        whole = section.group_account if _TOTAL.fullmatch(compact(names[-1][1])) else ""
        if account is None and whole and len(names) == (2 if names[0][0] == 0 else 1):
            # '매출액 | 내수', '| 수출', '| 합계'의 합계
            return match_account(whole), f"{whole} {names[-1][1]}", ""
        if account is None and len(names) == 2 and compact(names[0][1]) == "매출":
            account, label = match_account(names[1][1]), names[1][1]  # '매출 | 매출액'
        if account is None and len(names) > 1:
            at = next((i for i, (_, c) in enumerate(names) if i and match_account(c)), 0)
            if at and match_account(names[0][1]) is None:
                account, label = match_account(names[at][1]), names[at][1]
                section.group = " ".join(dict.fromkeys(c for _, c in names[:at]))
        group = section.group if names[-1][0] or len(names) > 1 else ""
        return account, label, "" if not account or is_known_group(group) else group[:40]

    @staticmethod
    def _part_row(cells: list[str]) -> str:
        """'매출액 | 계획', '| 상반기'처럼 계정의 금액을 나눈 행 가운데 한 해의 결산값이 아닌 것."""
        first = next((n for n, c in enumerate(cells) if parse_number(c) is not None), len(cells))
        names = [c for c in cells[:first] if c]
        apart = len(names) > 1 or not cells[0]
        return names[-1] if apart and names and _PART_ROW.fullmatch(compact(names[-1])) else ""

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
    def _not_whole(unit: Section, section: Section, label: str, account: str) -> str:
        """회사 전체의 금액이 아닌 행이면 그 까닭."""
        if unit.not_money:
            return f"금액이 아니라 '{unit.not_money}' 단위로 적혀 있어"
        if foreign := section.foreign or section.marks.foreign:
            return f"'{foreign}' 표시 아래에 있어 회사 자신의 값인지 알 수 없어"
        if section.changes and account in _BALANCES:
            return f"잔액이 아니라 변동액을 적은 '{section.changes}' 아래에 있어"
        if part := label_part(label):
            return f"이름에 붙은 '({part})'이 계정의 일부이거나 다른 뜻일 수 있어"
        return ""

    # ----- 기간에 표시와 해를 더하기 ------------------------------------------------

    def _dated_period(self, section: Section, p: Period) -> Period:
        p = dated_period(section, p)
        if p.year is not None and (p.term is not None or p.relative is not None):
            self._known.append(p)
        return p

    def _saw(self, section: Section, period: Period) -> None:
        self.periods.append(period)
        self._period_sources.append(section.source)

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
                self._saw(section, period)
                out.append((period, number))
        return Fit(out)
