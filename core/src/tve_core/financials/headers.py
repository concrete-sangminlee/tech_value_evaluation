"""기간 제목 읽기: 어느 줄이 제목인지 가리고 그 아래 금액에 적용할 열과 기간을 정한다."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import replace
from itertools import groupby, pairwise

from ..documents.models import Block
from ..evidence.verify import compact, normalize
from .accounts import ENUM_PREFIX, match_account, parse_number
from .captions import Marks, foreign_word, marks_of, statement_title
from .columns import SMALL, Cells, Header, amount_tokens
from .lines import as_period, row_label, section_key, split_line
from .notes import cell_mark, is_state_label
from .partial import without_range, without_years_range
from .periods import (
    HeaderCell,
    Period,
    has_event_date,
    is_lead_word,
    is_out_of_order,
    lead_word,
    looks_like_period,
    loose_period,
    one_period,
    scan_header,
    title_texts,
    without_years,
)
from .scope import titled_year
from .shares import is_change_line, shared_columns, with_change, with_left_note
from .spelling import period_count
from .state import Columns, Section, Source
from .titles import (
    CLOSING_LABEL,
    CODE_COLUMN,
    EVENT_LABEL,
    SPAN_LABEL,
    beside,
    closed,
    dated,
    headed,
    is_event,
    is_split_after,
    is_table_name,
    is_undated,
    is_whole_column,
    led,
    marked_columns,
    newest_column,
    noted,
    openings,
    overlaid,
    quarters_and_year,
    state_marks,
    tailed,
    with_states,
    with_years,
)
from .units import strip_unit

# 금액일 수도 있는 연도 표기: '2025', '20251231', '20년'
_BARE_YEAR = re.compile(r"'?\d{2}\s*년|\d{4}|\d{8}")
# 표 위에 홀로 적힌 글이 작성일이 아니라 결산 기간임을 알리는 말
_CODE = re.compile(r"코드|번호|No", re.IGNORECASE)
# 표 전체의 기간을 적는 칸의 이름. '설립연도'는 아니다
_FISCAL = re.compile(r"(?:사업|회계|결산|대상)?(?:연도|년도|기간)|기준(?:일|기간|연도)")
_PLAIN_WORD = re.compile(r"[\W\d]*|\(?(?:실적치?|결산|확정|감사|연간|12개월|금액|단위.*)\)?")
_END_DAY = re.compile(r"\(?\s*(\d{1,2})[./](?:2[89]|3[01]?)\s*\)?")  # '9.30'. 엑셀은 '9.3'
_SENTENCE_END = re.compile(r"[가-힣](?:다|음|임|함|됨|며|고|요)[.。]?$")
_SIGNED_YEAR = re.compile(r"[△▲▽∆]\s?(?:19|20)\d{2}(?![\d년])")
_STANDARD = re.compile(r"IFRS|GAAP|국제회계기준|일반\s*기업?\s*회계기준", re.IGNORECASE)
_SPAN_WORD = re.compile(r"현재|까지|부터|[~∼〜]|기준|회계|사업연도|말")
# '손익 2025년 실적치 2024년 실적치': 연도마다 같은 말이 붙은 줄은 풀지 못해도 제목이다
_SAME_REMARK = re.compile(
    r"(?:19|20)\d{2}\s*년도?\s*(\S{1,8})(?:\s+\S{1,8})?\s+(?:19|20)\d{2}\s*년도?\s*\1(?:\s|$)"
)


def _is_plain(words: dict[int, str]) -> bool:
    """'금액 | 비율', '주석 | (감사)'처럼 값의 뜻을 바꾸지 않는 말만 있는가."""
    return all(
        scan_header(w) is not None or _PLAIN_WORD.fullmatch(compact(w)) for w in words.values()
    )


def _standard(word: str) -> str:
    return "IFRS" if re.search(r"IFRS|국제", word, re.IGNORECASE) else "GAAP"


def _is_extra(c: HeaderCell) -> bool:
    return c.kind == "skip" and c.holds != "text"


class HeaderReader:
    """제목 줄을 읽어 자리(Section)의 기간을 바꾼다. 금액은 StatementReader가 읽는다."""

    blocks: Sequence[Block]
    periods: list[Period]
    warnings: list[str]
    sources: list[Source]
    _told: list[tuple[int, str]]
    _title_years: list[int | None] | None

    # ----- 기간 제목 -------------------------------------------------------------

    def _read_header(self, section: Section, i: int) -> bool:
        block = self.blocks[i]
        text = title_texts([block.text])[0]
        found = (
            self._text_header(section, i, text)
            if block.cells is None
            else self._cell_header(section, i, block.cells)
        )
        if found and section.header.known:
            self._name_table(section)
            standards = {_standard(m[0]) for m in _STANDARD.finditer(text)}
            if len(standards) > 1:
                self._add_doubt(
                    section,
                    f"'{text[:60]}'처럼 두 회계기준의 금액이 나란히 적혀 있습니다. "
                    "읽은 금액이 어느 기준의 것인지 확인하세요",
                )
            if section.lead and (not section.adjacent or period_count(text) > 1):
                if section.lead[1] == section.title:
                    section.title = section.lead[0]  # '전망 2024년 2028년'은 그 줄에만 걸린다
                section.lead = None
            parts = re.split(r"\d|제\s*\d|[당전]기", text, maxsplit=1)
            first = parts[0] if len(parts) > 1 else text.partition(" ")[0]
            first = block.cells[0] if block.cells else first
            section.foreign = foreign_word(first)
            shares = any(c.kind != "word" for c in scan_header(strip_unit(first)) or ())
            if "%" in strip_unit(first) and not shares:  # '과목(%) 2025년 2024년'
                section.not_money, section.unit, section.unit_blocked = "%", None, True
            if (marks := marks_of(first)) != Marks():
                before, section.title = section.title, marks.over(section.title)
                # '추정 손익 2026년 2027년'은 표의 이름이므로 아래 제목에도 걸린다
                section.lead = None if is_table_name(first) else (before, section.title)
        return found

    def _forget_header(self, section: Section, text: str) -> None:
        """기간을 알 수 없는 새 제목: 그 아래 값에 앞 표의 기간을 붙이지 않는다.

        그 아래에 계정 행이 없으면 잃는 값도 없으므로, 알리는 일은 계정 행을 만났을 때 한다.
        """
        leads = bool(lead_word(text)) and re.search(r"\d", text) is not None
        known = section.header.known or section.lost or leads
        if known or period_count(text) or looks_like_period(text):
            section.forgotten = text
        lost = tuple(section.header.periods) or section.lost
        self._set_header(section, Header())
        section.lost = lost

    def _bare_header(
        self, section: Section, columns: Columns, text: str, maybe_title: bool = True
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

    def _takes_over(self, section: Section, label: str, columns: Columns, text: str) -> bool:
        """과목·구분으로 시작하지 않는 줄의 연도가 앞 제목과 다를 때 그 연도를 써도 되는가.

        표 이름으로 보이면 새 제목으로 쓰되 알린다. '공장 준공 2024년 2025년'처럼 모르는 말이면
        행인지 제목인지 알 수 없다. 일어난 일의 이름이거나 제목 바로 아래 줄이면 앞 제목을 그대로
        쓰고 알린다. 그 밖에는 앞 제목도 버린다.
        """
        old = section.header.periods or section.lost
        if not old:
            return True
        if [p for _, p in old] == [p for _, p in columns]:
            # '기술이전 협약 2024년 2025년'으로 앞 제목의 주석·증감 열을 지우지 않는다
            return not label or section.fresh or is_table_name(label)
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

    def _tell(self, warning: str, source: int | None = None) -> None:
        """표 하나에 관한 경고. 그 표의 값을 쓰지 않으면 나중에 뺀다. 번호가 없으면 곧 만들 표다."""
        self.warnings.append(warning)
        self._told.append((len(self.sources) if source is None else source, warning))

    def _keep_header(self, section: Section, text: str) -> None:
        if section.header.known:
            self.warnings.append(
                f"'{text[:40]}' 행은 기간 제목이 아니라고 보고 앞 표의 기간을 이어 썼습니다. "
                "새 표의 제목이면 그 아래 값의 기간을 확인하세요"
            )

    def _dated_row(
        self, section: Section, label: str, columns: Columns, text: str, only_periods: bool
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

    def _written_title(self, section: Section, columns: Columns, text: str) -> bool:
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

    def _single_year(self, section: Section, i: int, column: tuple[int, Period]) -> None:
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

    def _heads_column(self, i: int, at: int) -> bool:
        """첫 칸이 빈 '(빈칸) | 제10기(2025년)' 바로 아래에 계정 행이 오고 그 열에 금액이 있는가."""
        if not at or i + 1 >= len(self.blocks):
            return False
        cells = self.blocks[i + 1].cells or ()
        if section_key(self.blocks[i + 1]) != section_key(self.blocks[i]) or at >= len(cells):
            return False
        return match_account(row_label(cells)) is not None and bool(amount_tokens([cells[at]]))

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

    def _repeats_year(self, section: Section, i: int) -> bool:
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

    def _set_header(self, section: Section, header: Header) -> None:
        # 인원이나 시장의 표에 적힌 해는 재무제표의 '당기 | 전기'가 가리키는 해가 아니다
        above = section.header.cells if section.fresh or section.accounted else ()
        if section.passed:
            section.leave_table()
        found = with_years(openings(header.cells), above)
        cells = tuple((n, dated(c, section.dates)) for n, c in found)
        section.header, section.fresh, section.inherited = replace(header, cells=cells), True, False
        section.adjacent, section.lost, section.accounted = True, (), False
        section.prefix, section.count = None, 0
        section.pending, section.titled, section.foreign = "", False, ""
        section.group = section.group_account = ""
        if any(not p.only_basis for _, p in section.header.periods):
            section.forgotten = ""
        if section.unit_stale:  # 다른 표에 적힌 단위를 이어 쓰지 않는다
            section.unit, section.unit_blocked, section.not_money = None, False, ""
            section.unit_stale = False

    @staticmethod
    def _keep_date(section: Section, period: Period | None, text: str) -> bool:
        """'제 10 기 2025년 12월 31일 현재' 줄이면 뒤에 오는 '제 10 기' 열에 쓰려고 적어 둔다.

        기수가 없는 '2025년 1월 1일부터 12월 31일까지'도 '당기 | 전기' 제목의 해를 알려 준다.
        """
        if period is None or period.year is None:
            return False
        named = period.term is not None or period.relative is not None
        if not named and (has_event_date(text) or not (section.titled or _SPAN_WORD.search(text))):
            return False
        section.dates = (*section.dates, without_years(period))
        return named

    def _one_year_header(
        self, section: Section, columns: Sequence[tuple[int, HeaderCell]], width: int, text: str
    ) -> bool:
        """해가 없는 새 표의 제목 '과목 금액 구성비'. 표 위에 적힌 날짜가 있으면 그 해로 읽는다.

        앞 표의 제목 바로 아래 줄이면 False. 해를 모르면 앞 표의 기간을 지운다.
        """
        if section.adjacent and section.header.known and not section.titled:
            return False
        dated = section.header.known or any(p.year for p in self.periods)
        filed = section.file_dates
        if dated and any(p.year != filed[0].year for p in self.periods if filed):
            filed = ()  # 해를 적은 다른 표가 있으면 파일 이름의 해로 짐작하지 않는다
        written = section.dates or section.name_dates or titled_year(section.above)
        years = {d.year: d for d in written or filed}
        amounts = [n for n, c in columns if c.kind == "word" and c.holds == ""]
        if len(years) != 1 or len(amounts) != 1:
            if section.header.known:
                self._forget_header(section, text)
            return False
        period = next(iter(years.values()))
        if not written:
            self.warnings.append(
                f"'{text[:40]}' 표에 기간이 적혀 있지 않아 파일 이름의 {period.year}년으로 "
                "읽었습니다. 결산한 해가 맞는지 확인하세요"
            )
        found = [
            (n, HeaderCell(period=period) if n == amounts[0] else c)
            for n, c in columns
            if c.kind != "word" or n == amounts[0]
        ]
        self._set_header(section, Header(cells=tuple(found), width=width))
        return True

    def _text_header(self, section: Section, i: int, text: str) -> bool:
        text = strip_unit(text)
        lead = bool(lead_word(text))
        scanned = scan_header(text)
        if self._text_marks(section, i, text) or self._read_states(section, i, text):
            return True
        if self._read_quarters(section, i, text):
            return True
        if (fitted := self._second_line(section, text, scanned)) is not None:
            return fitted
        if scanned is None and lead:
            scanned = led(text) or tailed(text)
        if scanned and is_out_of_order(scanned):
            self._forget_header(section, text)
            return True
        if scanned is None and lead and compact(lead_word(text)) != "주석":  # '주석 3 참조'
            self._forget_header(section, text)  # '과목'으로 시작하는 줄은 모르는 말이어도 제목이다
            return True
        if scanned is None and _SIGNED_YEAR.search(text):
            return False  # '기타포괄손익 △2030 △1998'은 금액이다
        if scanned is None:
            prefix, scanned = headed(text)
            if scanned is None:
                remark = loose_period(" ".join(text.split()[-2:]))
                if _SAME_REMARK.search(text) or self._unread_periods(text):
                    self._forget_header(section, text)
                    return True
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
        columns = with_left_note([c for c in scanned if c.kind != "word"])
        periods = [c for c in columns if c.period]
        if not periods:
            if not lead and not section.fresh and all(c.kind == "skip" for c in scanned):
                return False  # '전년대비 증가율(%)'은 새 표의 이름이다
            if section.fresh and section.header.known and not section.header.width:
                self._text_shares(section, scanned, text)
            elif lead:
                named = [(n, c) for n, c in enumerate(scanned) if c.holds != "label"]
                self._one_year_header(section, named, 0, text)
            return bool(scanned)  # '과목 금액 금액'
        if all(c.period and c.period.only_basis for c in periods):
            if len(periods) == 1:
                return False
            if not section.fresh or len(periods) != len(section.header.order()):
                self._forget_header(section, text)  # 해마다 연결·별도 두 열이면 짝을 알 수 없다
                self._set_header(section, Header(cells=tuple(enumerate(periods))))
                return True
            above = iter([c for _, c in section.header.cells if c.period])
            columns = [noted(next(above), c) for c in periods]
        only = periods[0].period if len(columns) == 1 and not lead else None
        if only and self._keep_date(section, only, text):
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
        bases = [c for c in old if c.period and c.period.only_basis]
        each, rest = divmod(len(periods), len(bases)) if bases else (0, 1)
        if (
            section.fresh
            and each > 1
            and not rest
            and columns == periods == periods[:each] * len(bases)
        ):
            # '연결 별도' 아래의 '2025년 2024년 2025년 2024년'
            columns = [noted(c, bases[n // each]) for n, c in enumerate(columns)]
        elif section.fresh and len(periods) == sum(1 for c in old if c.period):
            # 둘째 제목 줄: 첫 줄에 적힌 주석 열과 반기 표시를 잇는다
            above = iter([c for c in old if c.period])
            columns = [beside(c, next(above)) if c.period else c for c in columns]
            if columns == periods:
                below = iter(columns)  # 둘째 줄에 기간만 있으면 첫 줄의 증감률 열도 그대로 있다
                columns = [next(below) if c.period else c for c in old]
            if all(c.kind != "note" for c in columns):
                if section.header.has_note:
                    columns.insert(0, HeaderCell(kind="note"))
                elif old[-1].kind == "note":
                    columns.append(old[-1])
        divided = section.change_above if section.fresh else self._change_above(section)
        if is_split_after(scanned) and (divided or (section.fresh and any(c.change for c in old))):
            columns, divided = with_change([c for c in columns if not _is_extra(c)]), False
        columns, section.states = with_states(columns, section.states), ()
        self._set_header(section, Header(cells=tuple(enumerate(columns))))
        section.change_above = divided
        return True

    @staticmethod
    def _change_above(section: Section) -> bool:
        return bool(section.above) and is_change_line(section.above[-1])

    @staticmethod
    def _unread_periods(text: str) -> bool:
        """읽지 못한 줄에 기간이 둘 이상 적혀 있는가. 새 표의 제목일 수 있다."""
        if (
            "%" in text
            or period_count(without_years_range(without_range(text))) < 2
            or has_event_date(text)
            or _SENTENCE_END.search(text)
        ):
            return False
        label, tokens = split_line(text)
        return match_account(label) is None and not any("," in t for t in tokens)

    def _second_line(
        self, section: Section, text: str, scanned: list[HeaderCell] | None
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

    def _read_states(self, section: Section, i: int, text: str) -> bool:
        """연도 줄의 바로 아래나 위에 해마다 하나씩 적힌 '(실적) (실적) (추정)' 줄."""
        states, header = state_marks(text), section.header
        years = sum(1 for _, p in header.periods if p.year)
        if not states or header.width:
            return False
        if section.fresh and section.adjacent and years == len(states):
            cells = with_states([c for _, c in header.cells], states)
            section.header = replace(header, cells=tuple(enumerate(cells)))
            return True
        below = self.blocks[i + 1].text if i + 1 < len(self.blocks) else ""
        dates = [c.period for c in scan_header(strip_unit(below)) or [] if c.period]
        if len(dates) != len(states) or not all(p.year and not p.note for p in dates):
            return False
        section.states = tuple(states)
        return True

    def _read_quarters(self, section: Section, i: int, text: str) -> bool:
        """'구분 1분기 2분기 3분기 4분기 연간' 줄. 아래 행의 숫자도 다섯이어야 한다."""
        above = [p for _, p in section.header.periods] if section.fresh else []
        years = {p.year for p in (*above, *section.dates) if p.year}
        known = years.pop() if len(years) == 1 else None
        cells = quarters_and_year(text, known)
        if not cells or self._tokens_below(i) != len(cells):
            return False
        self._set_header(section, Header(cells=tuple(enumerate(cells))))
        return True

    def _text_shares(self, section: Section, scanned: list[HeaderCell], text: str) -> None:
        """기간 제목 아래의 '금액 구성비 금액 구성비', '금액 비율' 줄의 열을 제목에 더한다."""
        cells = [c for _, c in section.header.cells]
        columns = shared_columns(cells, scanned, section.change_above)
        if columns == []:
            self._forget_header(section, text)
        elif columns:
            section.header = replace(section.header, cells=tuple(enumerate(columns)))

    def _cell_header(self, section: Section, i: int, raw: tuple[str, ...]) -> bool:
        titles = title_texts(self._end_days(section, raw))
        cells = [strip_unit(c) for c in titles]
        filled = [n for n, c in enumerate(cells) if c]
        text = " ".join(c for c in cells if c)
        p = as_period(cells[filled[0]]) if len(filled) == 1 else None
        if p and not self._heads_column(i, filled[0]) and self._keep_date(section, p, text):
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
        if self._split_years(section, cells):
            return True
        kinds_of = {n: {s.kind for s in scan_header(c) or []} for n, c in enumerate(cells)}
        titled = any(is_lead_word(c) for c in cells[:2]) or statement_title(cells[0]) is not None
        if len(cells) > 1 and not cells[1] and CODE_COLUMN.fullmatch(compact(cells[0])):
            titled = True  # '코드 | (빈 칸) | 2025년 | 2024년'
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
            if len(filled) > 1 and lead:
                return self._sub_header(section, cells)
            if len(filled) == 1 and filled[0] and not looks_like_period(text):
                return self._marks_below(section, cells)
            if len(filled) > 1 and self._unread_periods(text) and not amount_tokens(raw[1:]):
                self._forget_header(section, text)
                return True
            return False
        if not cells[0]:
            label = ""  # 빈 첫 칸 옆의 '코드', '세목'은 표의 이름이 아니라 열 제목이다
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
                if _FISCAL.fullmatch(compact(label)) and columns[0][1].year:
                    # '사업연도 | 2025.01.01 ~ 2025.12.31'은 아래에 오는 '과목 | 금액'의 해다
                    section.dates, section.span = (*section.dates, columns[0][1]), columns[0][1]
                    return False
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
                    self._tell(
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
                    self._tell(f"'{c}' 열은 어느 기간인지 알 수 없어 읽지 않았습니다")
        header = Header(cells=self._under_groups(i, found), width=len(cells))
        self._set_header(section, replace(header, shifted=self._is_shifted(header, i, cells)))
        runs = [p for p, _ in groupby(p for _, p in section.header.periods)]
        if len(set(runs)) < len(runs):
            self._tell(
                f"'{text[:40]}' 제목에 같은 기간이 두 번 있어 왼쪽 열만 읽었습니다. "
                "오른쪽 열이 회사 전체의 값인지 확인하세요"
            )
        return True

    @staticmethod
    def _end_days(section: Section, raw: tuple[str, ...]) -> tuple[str, ...]:
        """해가 적힌 제목 바로 아래의 '12.31 | 9.30'은 숫자가 아니라 결산일이다."""
        filled = [c for c in raw[1:] if c.strip()]
        days = [_END_DAY.fullmatch(c.strip()) for c in filled]
        if not (section.adjacent and section.header.width and filled and all(days)):
            return raw
        return tuple(
            f"{m[1]}월말" if (m := days[filled.index(c)] if c in filled else None) else c
            for c in raw
        )

    def _under_groups(self, i: int, found: list[tuple[int, HeaderCell]]) -> Cells:
        """'실적 | 추정', '연결 | 별도'처럼 연도 위에 병합된 제목을 그 아래의 모든 열에 적용한다."""
        above = self.blocks[i - 1] if i else None
        if above is None or section_key(above) != section_key(self.blocks[i]):
            return tuple(found)
        cells = [strip_unit(c) for c in title_texts(above.cells or ())]
        dated = [p for c in cells if (p := as_period(c)) and not p.undated and not p.only_basis]
        if not any(cells[1:]) or dated or amount_tokens(cells):
            return tuple(found)
        years = [c.period for _, c in found if c.period]
        repeated = len(set(years)) < len(years)
        out: list[tuple[int, HeaderCell]] = []
        for n, c in found:
            word = next((w for w in reversed(cells[1 : n + 1]) if w), "")
            known = scan_header(word) is not None
            if c.period and (mark := cell_mark(word)) and not known:
                c = noted(c, HeaderCell(period=Period(note=mark)))
            if c.period and word and (known or repeated):
                (c,) = marked_columns([word], c.period)
            out.append((n, c))
        return tuple(out)

    def _split_years(self, section: Section, cells: list[str]) -> bool:
        """연도 아래의 '당사 | 업종평균', '상반기 | 하반기 | 합계' 줄: 열마다 뜻을 적는다."""
        header = section.header
        if not (section.fresh and header.width and header.known) or section.inherited:
            return False
        if cells[0] and not is_lead_word(cells[0]):
            return False
        if any((p := as_period(c)) and not p.undated and not p.only_basis for c in cells):
            return False
        columns = dict(header.cells)
        groups = [
            (period, [n for n in span if n < len(cells) and (cells[n] or n in columns)])
            for period, span in header.spans()
        ]
        if not any(sum(1 for n in group if cells[n]) > 1 for _, group in groups):
            return False
        for period, group in groups:
            marked = marked_columns([cells[n] for n in group], period)
            whole = any(c.period == period and cells[n] for n, c in zip(group, marked, strict=True))
            for n, c in zip(group, marked, strict=True):
                blank = whole and not cells[n]
                columns[n] = HeaderCell(kind="skip", holds="text") if blank else c
        section.header = replace(header, cells=tuple(sorted(columns.items())))
        return True

    def _text_marks(self, section: Section, i: int, text: str) -> bool:
        """글줄에서 연도 아래의 '당사 업종평균 당사 업종평균' 줄. 해마다 같은 말이 되풀이된다.

        아래 행의 숫자가 해마다 하나면 '감사받은 재무제표'처럼 여러 낱말로 적은 설명이다.
        """
        header, words = section.header, text.split()
        if not (section.fresh and section.adjacent and header.known) or header.width:
            return False
        years = [c for _, c in header.cells if c.period]
        each, rest = divmod(len(words), len(years))
        if (
            each < 2
            or rest
            or words != words[:each] * len(years)
            or len(years) != len(header.cells)
        ):
            return False
        if scan_header(text) is not None or re.search(r"\d", text) or match_account(text):
            return False
        if len(years) == 1 and not any(is_whole_column(w) for w in words):
            return False
        if self._tokens_below(i) == len(years):
            return True
        cells = [m for c in years if c.period for m in marked_columns(words[:each], c.period)]
        section.header = replace(header, cells=tuple(enumerate(cells)))
        return True

    def _add_marks(self, section: Section, label: str, periods: dict[int, Period]) -> bool | None:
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
        named = closing or SPAN_LABEL.search(compact(label)) or is_state_label(label)
        if label and not (is_lead_word(label) or named):
            return False  # '보증 | 3개월 | 6개월'
        columns = dict(header.cells)
        for period, span in header.spans():
            for n in span:
                if n in periods and (n not in columns or columns[n].period):
                    column = overlaid(HeaderCell(period=period), periods[n], closing=bool(closing))
                    columns[n] = column
        section.header = replace(header, cells=tuple(sorted(columns.items())))
        return True

    def _tokens_below(self, i: int) -> int:
        """아래 첫 계정 행의 숫자 수. 이어지는 글줄에 계정 행이 없으면 0."""
        for block in self.blocks[i + 1 : i + 6]:
            label, tokens = split_line(block.text)
            if block.cells is None and tokens and match_account(label) is not None:
                return len(tokens)
        return 0

    def _is_shifted(self, header: Header, i: int, titles: list[str]) -> str:
        """왼쪽에 기간을 모르는 금액 칸이 있으면 그 까닭.

        제목이 없으면 기간 제목이 합계 칸 위에만 적힌 표이고, 있으면 뜻을 모르는 기간 제목이다.
        """
        spans = header.spans()
        if not spans:
            return ""
        known = {n for n, _ in header.cells}
        for block in self.blocks[i + 1 :]:
            cells = block.cells
            if cells is None or section_key(block) != section_key(self.blocks[i]):
                break
            if sum(1 for c in cells[1:] if as_period(c)) > 1 or statement_title(cells[0]):
                break
            left = [n for n in range(1, spans[0][1].start) if n < len(cells) and n not in known]
            large = [n for n in left if abs(parse_number(cells[n]) or 0) >= 100]
            if large and _CODE.search(titles[large[0]]):
                continue
            if large and titles[large[0]]:  # 작은 수는 주석 번호다
                return f"제목의 '{titles[large[0]]}'이 어느 기간인지 알 수 없어"
            if large and any(len(columns) > 1 for _, columns in spans):
                return "기간 제목이 금액 칸과 어긋나 있어"
        return ""

    def _sub_header(self, section: Section, cells: list[str]) -> bool:
        """기간이 없는 제목 줄. '금액 | 구성비'면 기간 아래에 적용하고, 못 풀면 기간을 지운다."""
        note = [HeaderCell(kind="note")]
        scans = {
            n: note if n and CODE_COLUMN.fullmatch(compact(c)) else scan_header(c)
            for n, c in enumerate(cells)
            if c
        }
        kinds = {n: s[0] for n, s in scans.items() if s and len(s) == 1}
        solved = len(kinds) == len(scans)
        if not solved and not cells[0] and not any(looks_like_period(c) for c in cells):
            return self._marks_below(section, cells)  # 라벨 없이 글만 있는 행
        text = " ".join(c for c in cells if c)
        dated = section.header.known or section.dates or section.name_dates
        told = section.file_dates or titled_year(section.above)
        if solved and told and not dated and is_lead_word(cells[0]):
            named = [(n, c) for n, c in kinds.items() if n and c.holds != "label"]
            if self._one_year_header(section, named, len(cells), text):
                return True
        if solved and dated and not section.inherited:
            named = [(n, c) for n, c in kinds.items() if n and c.holds != "label"]
            if is_lead_word(cells[0]) and self._one_year_header(section, named, len(cells), text):
                return True
            if section.header.width:
                self._apply_sub_header(section, kinds)
            return True
        columns = tuple((n, c) for n, c in kinds.items() if c.kind in ("note", "skip"))
        self._forget_header(section, text)
        self._set_header(section, Header(cells=columns, width=len(cells)))
        return True

    def _marks_below(self, section: Section, cells: list[str]) -> bool:
        """제목 아래 '회사제시 | 추정치 기준'에서 아는 표시는 열에 붙이고 모르는 말은 알린다."""
        header = section.header
        words = {n: cells[n] for n, _ in header.periods if n < len(cells) and cells[n]}
        if not (section.adjacent and header.width and words) or section.inherited:
            return False
        marks = {n: cell_mark(w) for n, w in words.items()}
        if any(marks.values()):
            section.header = replace(
                header,
                cells=tuple(
                    (n, noted(c, HeaderCell(period=Period(note=marks.get(n, "")))))
                    for n, c in header.cells
                ),
            )
        elif len({words.get(n, "") for n, _ in header.periods}) > 1 and not _is_plain(words):
            text = " | ".join(words.values())
            self._add_doubt(
                section,
                f"기간 제목 아래에 '{text[:60]}'이 적혀 있습니다. "
                "열마다 누구의 어떤 값인지 확인하세요",
            )
        else:
            return False
        return True

    def _add_doubt(self, section: Section, doubt: str) -> None:
        raise NotImplementedError

    def _name_table(self, section: Section) -> None:
        """기간 제목 위의 '재무상태'가 새 표의 이름이면 앞 제목의 표시를 끝낸다."""
        raise NotImplementedError

    def _apply_sub_header(self, section: Section, kinds: dict[int, HeaderCell]) -> None:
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
