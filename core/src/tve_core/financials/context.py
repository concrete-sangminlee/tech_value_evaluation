"""표 위아래의 글을 값과 함께 묶어 둔다.

표마다 이름, 기간 제목, 단위, 각주를 적어 두고(Source), 그 글이 값의 뜻을 바꾸면 기간에 표시를
붙인다. 뜻을 정할 수 없는 글은 그 표의 값을 쓸 때 원문 그대로 경고한다.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Sequence
from dataclasses import replace

from ..documents.models import Block
from ..evidence.verify import compact, normalize
from .captions import (
    company_name,
    foreign_word,
    is_harmless,
    is_known_group,
    marks_of,
    read_caption,
    statement_title,
    without_number,
)
from .dating import mark_chapters, noted_period
from .headers import HeaderReader
from .notes import Note, cell_mark, heading_marks, is_state_label, read_note
from .periods import (
    HeaderCell,
    Period,
    has_event_date,
    is_lead_word,
    looks_like_period,
    one_period,
    period_namer,
    title_texts,
    without_years,
)
from .primary import COST_DOUBT, ranked, signs_checked, sums_wrong, without_notes
from .scope import chapter_of, plan_chapter, says_actual
from .state import Dropped, Row, Section, Source
from .titles import noted
from .units import strip_unit
from .vocabulary import condition_word, different_names, strange_words

_NOTHING = re.compile(r"^\W*해당(?:사항)?(?:이)?없(?:음|습니다)")
NO_BASIS = "없음"
_KEPT = 100  # 옮겨 적는 글 한 줄의 길이
_SPAN_NAME = re.compile(
    r"^[(\[]?\s*(?:기\s?간|회계\s?기간|사업\s?연도|대상\s?기간|기준일?|결산일?|작성\s?기준일?)\s*[:：]?\s*"
)


def _state_doubt(text: str) -> str:
    return (
        f"표에 '{normalize(text)[:60]}'이 적혀 있습니다. 추정하거나 한 해의 일부만 더한 값일 수 "
        "있으니 어느 해의 값인지 확인하세요"
    )


class ContextReader(HeaderReader):
    """표마다의 Source를 만들고 각주와 날짜 줄을 읽는다."""

    rows: list[Row]
    dropped: list[Dropped]
    sources: list[Source]
    main: set[int]
    annotated: bool
    _titled_basis: dict[str, str]
    _flow: Section
    _period_sources: list[int]
    _notes_above: list[Note]
    _company: str
    _known_names: str  # 파일 이름과 첫 회사 이름. 여기에 있는 말은 신청 회사의 이름으로 본다
    _reading: int  # 마지막으로 계정 행을 읽은 표
    _ruled: bool  # 글줄로 이미 읽은 PDF 쪽을 표로 다시 읽는 중

    @property
    def company(self) -> str:
        return self._company

    def _targets(self, section: Section) -> tuple[Section, ...]:
        return (section,) if section.sheet or section is self._flow else (section, self._flow)

    # ----- 표마다의 글 -------------------------------------------------------------

    def _open_source(self, section: Section, titles: Sequence[str]) -> None:
        """새 기간 제목이나 제목 없는 표에서 Source를 만든다."""
        heading = " ".join(normalize(t) for t in titles if t.strip())[:_KEPT]
        if self._ruled and section.source >= 0:
            return  # 같은 줄을 글로 읽을 때 만들었다
        above = tuple(t[:_KEPT] for t in section.above)
        source = Source(section.where, above, heading, doubts=list(section.doubts))
        source.starred = heading_marks(titles)
        self._place_source(section, source)
        source.years = {p.year for _, p in section.header.periods if p.year}
        source.rates, source.rival = section.rates, section.rival
        if section.unsure and not source.doubts:
            source.doubts.append(section.unsure)
        told, year = section.month_line
        if told and (year is None or not source.years or year in source.years):
            source.doubts.append(told)
        self.sources.append(source)
        for note in self._notes_above:
            self._add_note(source, note)
        self._notes_above = []
        for s in self._targets(section):
            s.source, s.above, s.doubts = len(self.sources) - 1, (), ()
            s.unsure, s.month_line = "", ("", None)
        self._doubt_plan(section, source)

    def _place_source(self, section: Section, source: Source) -> None:
        """표가 앞날의 값을 적는 장에 있는지, 그 안에서 결산한 값이라고 적었는지 적어 둔다."""
        for s in self._targets(section):
            s.outside = source.chapter = plan_chapter(section)
        above = (*source.caption, section.caption_text)
        source.actual = any(says_actual(t) for t in above) or any(x.actual for x in section.levels)

    def _doubt_plan(self, section: Section, source: Source) -> None:
        """이미 끝난 해의 값이 '추정'이나 '계획'이라고 적은 바깥 제목 아래에 있으면 알린다."""
        past = [y for y in source.years if y < dt.date.today().year]
        if source.chapter or not past or any(p.note for _, p in section.header.periods):
            return
        marks, chapter = section.marks, chapter_of(section)
        if marks.forecast and chapter:
            source.doubts.append(
                f"'{chapter}' 아래에 있어 끝난 해의 값도 추정한 값으로 보았습니다. "
                "결산한 값이면 원문을 보고 직접 입력하세요"
            )
        elif marks.plan and not marks.forecast:
            source.doubts.append(
                f"'{chapter or '사업계획'}' 같은 계획의 이름 아래에 있는 값입니다. "
                "결산한 값인지 계획한 값인지 확인하세요"
            )

    def _more_heading(self, section: Section, titles: Sequence[str]) -> None:
        """기간 제목이 두 줄이면 둘째 줄도 적어 둔다."""
        if section.source < 0 or self._ruled:
            return
        source = self.sources[section.source]
        text = " ".join(normalize(t) for t in titles if t.strip())
        source.heading = f"{source.heading} / {text}".strip(" /")[:_KEPT]
        for mark, years in heading_marks(titles).items():
            source.starred.setdefault(mark, set()).update(years)
        source.years |= {p.year for _, p in section.header.periods if p.year}

    def _carry_on(self, section: Section, doubt: str) -> None:
        """새 표의 이름 뒤에 제목 없이 이어진 값: 앞 표의 제목을 쓰되 까닭을 따로 적어 둔다."""
        old = self.sources[section.source] if section.source >= 0 else Source()
        above = tuple(t[:_KEPT] for t in section.above)
        placed = replace(old, caption=(*old.caption, *above)[-6:])
        self._place_source(section, placed)
        doubts = [d for d in (doubt, *section.doubts) if d]
        self.sources.append(
            replace(placed, doubts=doubts, notes=[], effects={}, where=section.where)
        )
        for s in self._targets(section):
            s.source, s.above, s.doubts = len(self.sources) - 1, (), ()

    def _use_source(self, section: Section) -> None:
        """계정 행 하나를 읽었다. 제목 없이 시작한 표이면 Source를 만든다."""
        if section.source < 0:
            self._open_source(section, [])
        source = self.sources[section.source]
        source.unit = source.unit or section.unit_text
        for s in self._targets(section):
            s.used, s.above = True, ()
        self._reading = section.source

    def _pass_line(self, section: Section, text: str) -> None:
        """제목도 금액도 아닌 줄을 아래 표의 글로 적어 둔다."""
        for s in self._targets(section):
            s.above = (*s.above, text)[-4:]

    # ----- 표 안에 적힌 표시 ----------------------------------------------------------

    def _read_state_row(self, section: Section, block: Block) -> bool:
        """'결산구분 | 가결산 | 결산', '개월수 | 9 | 12' 행의 표시를 해에 붙인다."""
        cells = [normalize(c) for c in block.cells or ()]
        periods = section.header.periods
        if len(cells) < 2 or not periods or not section.header.width or section.inherited:
            return False
        if not is_state_label(cells[0]) or (
            not section.adjacent and self._opens_table(section, block)
        ):
            return False
        found = [(n, p, cell_mark(cells[n], cells[0])) for n, p in periods if n < len(cells)]
        if not any(mark for _, _, mark in found):
            return False
        if section.adjacent:
            marks = {n: Period(note=mark) for n, _, mark in found}
            columns = tuple(
                (n, noted(c, HeaderCell(period=marks[n])) if n in marks else c)
                for n, c in section.header.cells
            )
            section.header = replace(section.header, cells=columns)
            self._more_heading(section, block.cells or ())
        elif section.source >= 0:
            source = self.sources[section.source]
            source.effects |= {p.year: mark for _, p, mark in found if mark and p.year}
            source.notes = [*source.notes, normalize(block.text)[:_KEPT]][-4:]
            if any(mark and not p.year for _, p, mark in found):
                source.doubts.append(_state_doubt(block.text))
        return True

    @staticmethod
    def _opens_table(section: Section, block: Block) -> bool:
        """금액을 이미 읽은 표의 뒤에 온 '구분 | 1분기 | 2분기'처럼 다음 표의 제목인가.

        이런 줄의 표시를 앞 표의 해에 붙이면 한 해의 금액이 분기의 금액이 된다.
        """
        cells = [normalize(c) for c in block.cells or ()]
        columns = {n for n, _ in section.header.cells} | {0}
        outside = any(c and n not in columns for n, c in enumerate(cells))
        return is_lead_word(cells[0]) or bool(section.above) or outside

    def _watch_remark(self, section: Section, remark: str) -> None:
        """계정 행의 비고에 적힌 '2025년은 9월 누적', '추정'. 해가 적혀 있으면 그 해에 붙인다."""
        if not remark or section.source < 0:
            return
        note, source = read_note(f"※ {remark}"), self.sources[section.source]
        if note and note.effects:
            source.effects |= {y: k for y, k in note.effects if y in source.years}
        elif len(remark) <= 20 and cell_mark(remark):
            doubt = _state_doubt(remark)
            source.doubts = [*source.doubts, *([] if doubt in source.doubts else [doubt])]

    # ----- 각주 ------------------------------------------------------------------

    def _read_note(self, section: Section, block: Block, text: str) -> bool:
        """각주 줄이면 그 표에 붙인다. 표 아래의 각주는 이미 읽은 값에도 붙는다."""
        if sum(1 for c in block.cells or () if c.strip()) > 1:
            return False
        note = read_note(text)
        if note is None:
            return False
        known = 0 <= self._reading < len(self.sources)
        starred = self.sources[self._reading].starred if known else {}
        named = statement_title(text) is not None or read_caption(text).title
        if note.numbered and not note.effects and note.mark not in starred and named:
            return False  # '1) 추정 손익계산서'는 표의 이름이다
        caption = read_caption(text)
        if not (note.effects or note.kind) and (caption.marks.foreign or caption.rates):
            return False  # '※ 유사기업 재무자료', '* 매출액 대비 비중(%)'
        if section.used and 0 <= self._reading < len(self.sources):
            self._add_note(self.sources[self._reading], note)
        else:
            self._notes_above.append(note)
            if says_actual(text):  # '※ 최근 2개년 재무현황'
                self._pass_line(section, text)
        return True

    @staticmethod
    def _add_note(source: Source, note: Note) -> None:
        if note.text[:_KEPT] not in source.notes:
            source.notes = [*source.notes, note.text[:_KEPT]][-4:]
        source.basis = source.basis or note.basis
        effects = dict(note.effects)
        if not effects and note.kind:
            marked = source.starred.get(note.mark, set())
            years = marked or (source.years if len(source.years) == 1 else set())
            effects = dict.fromkeys(years, note.kind)
        source.explained.add(note.mark)
        known = {y: kind for y, kind in effects.items() if y in source.years or not source.years}
        source.effects |= known
        if note.watched and not effects:
            source.doubts.append(
                f"표에 붙은 글 '{note.text[:60]}'이 어느 값을 두고 한 말인지 정하지 못했습니다. "
                "값이 한 해 전체의 결산값인지 확인하세요"
            )

    def _apply_notes(self) -> None:
        """각주와 장의 제목이 알려 준 표시를 그 표에서 읽은 기간에 붙인다."""
        mark_chapters(self.sources, zip(self._period_sources, self.periods, strict=True))
        self.rows = [
            replace(r, period=noted_period(r.period, self.sources[r.source]))
            if r.source >= 0
            else r
            for r in self.rows
        ]
        self.periods = [
            noted_period(p, self.sources[n]) if n >= 0 else p
            for p, n in zip(self.periods, self._period_sources, strict=True)
        ]

    def _goes_on(self, section: Section, block: Block, text: str) -> bool:
        """다음 쪽에서 같은 제목 줄을 되풀이한 재무제표의 뒷부분인가."""
        page = block.anchor.page
        if page is None or section.page is None or page != section.page + 1 or section.source < 0:
            return False
        same = compact(self.sources[section.source].heading) == compact(text)
        groups = all(is_known_group(t) for t in section.above)
        return same and groups and statement_title(section.where) is not None

    def _chapter_basis(self, section: Section, text: str) -> str:
        """사업보고서의 '2. 연결재무제표' 다음에 오는 '4. 재무제표'는 별도재무제표의 장이다.

        연결할 회사가 없으면 '요약 연결재무제표' 아래에 '해당사항이 없습니다'라고만 적는다.
        """
        name = compact(without_number(strip_unit(text)))
        if _NOTHING.search(name):
            return NO_BASIS if section.caption.basis == "연결" else ""
        if name == "연결재무제표":
            self._titled_basis["재무제표"] = "연결"
        elif name == "재무제표" and self._titled_basis.get("재무제표") == "연결":
            return "별도"
        return ""

    def _watch_basis(self, section: Section, title: str, text: str) -> None:
        """'연결 손익계산서' 뒤에 '손익계산서'라고만 적힌 것은 별도재무제표다."""
        if title == "현금흐름표":
            return  # 연결재무제표의 주석에도 '33. 현금흐름표'라는 제목이 있다
        basis = marks_of(strip_unit(text)).basis
        if basis:
            self._titled_basis.setdefault(title, basis)
        elif self._titled_basis.get(title) == "연결" and section.caption.basis != "별도":
            section.caption = replace(section.caption, basis="별도")

    def _prefer_later(self) -> None:
        """'경쟁사' 단락 뒤의 이름 없는 표와 그 뒤의 표에 같은 항목이 있으면 뒤의 값을 쓴다."""
        last: dict[tuple[str, Period], Row] = {}
        for r in self.rows:
            if r.period.year and not r.doubt:
                old = last.get((r.account, r.period))
                last[r.account, r.period] = r if old is None or r.source > old.source else old
        sizes: dict[int, set[str]] = {}
        for r in self.rows:
            sizes.setdefault(r.source, set()).add(r.account)
        left: dict[str, list[str]] = {}
        kept = []
        for r in self.rows:
            rival = self.sources[r.source].rival if r.source >= 0 else ""
            new = last.get((r.account, r.period), r)
            # 주석처럼 몇 항목만 적은 표가 앞의 재무제표를 밀어내지 않는다
            whole = len(sizes[new.source]) >= len(sizes[r.source])
            if rival and whole and new.source > r.source and new.value != r.value:
                left.setdefault(rival, []).append(r.label)
            else:
                kept.append(r)
        self.rows = kept
        for rival, labels in left.items():
            named = ", ".join(dict.fromkeys(labels))
            self.warnings.append(
                f"앞에 적힌 제목 '{rival}' 다음의 표와 그 뒤의 표에 {named}이 다르게 적혀 있어 "
                "뒤의 값을 썼습니다. 어느 표가 회사 자신의 값인지 확인하세요"
            )

    def _prefer_statements(self) -> None:
        """본표의 값을 앞세운다. 주석이 달린 긴 문서이면 쓰지 않을 주석 표와 그 경고를 뺀다."""
        name = period_namer(self.periods)
        self.rows, self.main, left = ranked(self.rows, self.sources, name)
        self.warnings.extend(left)
        sure = signs_checked(self.rows, name)
        self.rows = [
            replace(r, doubt="") if r.doubt == COST_DOUBT and (r.source, r.account) in sure else r
            for r in self.rows
        ]
        wrong = sums_wrong(self.rows, self.sources, name)
        self.warnings.extend(wrong)
        found = without_notes(self.rows, self.sources, self.main, name)
        if found is None:
            return
        self.annotated, (kept, told) = True, found
        self.warnings.extend(told)
        self.rows = kept
        used, names = {r.source for r in kept}, {name(r.period) for r in kept}
        places = [n for n, p in enumerate(self.periods) if name(p) in names]
        self.periods = [self.periods[n] for n in places]
        self._period_sources = [self._period_sources[n] for n in places]
        live = {w for n, w in self._told if n in used}
        stale = {w for _, w in self._told} - live
        self.warnings = [w for w in self.warnings if w not in stale]
        read = {r.account for r in kept}
        self.dropped = [d for d in self.dropped if d.account not in read]

    def _report_sources(self) -> None:
        """값을 쓴 표에 남은 의심을 알린다."""
        used = dict.fromkeys(r.where.partition("' 시트")[0] for r in self.rows if "시트" in r.where)
        sheets = {name: strange_words(name.strip("'"), above=True) for name in used}
        if different_names(list(sheets.values())):
            named = "', '".join(name.strip("'") for name, word in sheets.items() if word)
            self.warnings.append(
                f"시트 이름이 서로 다릅니다: '{named}'. 다른 회사나 다른 조건의 값이 섞여 있을 수 "
                "있으니 모두 신청 회사의 결산값인지 확인하세요"
            )
        for n in sorted({r.source for r in self.rows if r.source >= 0}):
            source = self.sources[n]
            self.warnings.extend(source.doubts)
            for mark, years in source.starred.items():
                if mark in source.explained or len(years) == len(source.years) > 1:
                    continue
                named = ", ".join(str(y) for y in sorted(years))
                self.warnings.append(
                    f"'{source.heading[:60]}' 제목의 {named}년에 붙은 '{mark}' 표시를 설명한 글을 "
                    "찾지 못했습니다. 한 해 전체의 결산값인지 확인하세요"
                )

    # ----- 날짜 줄과 회사 이름 ---------------------------------------------------------

    def _watch_span(self, section: Section, text: str) -> None:
        """표 위에 홀로 적힌 '2025년 1월 1일부터 9월 30일까지', '2025년 3분기'를 적어 둔다."""
        bare = _SPAN_NAME.sub("", without_number(strip_unit(title_texts([text])[0]))).strip("()[] ")
        period = one_period(bare) if bare else None
        if period is None or period.year is None or has_event_date(bare):
            return
        year, period = period.year, without_years(period)
        for s in self._targets(section):
            if s.span and not s.used and (s.span.year or 0) > year:
                continue  # 아래에 이어 적은 '제9기 2024년 …'
            s.span = period

    def _watch_company(self, section: Section, text: str, alone: bool = True) -> None:
        """앞의 표와 다른 회사의 이름이 나오면 아래 값에 경고를 붙인다."""
        name = company_name(text)
        if foreign_word(text) or condition_word(text):
            return
        doubt = ""
        self._watch_unsure(section, text, alone)
        if not name:
            word = strange_words(without_number(strip_unit(text))) if alone else ""
            if not word or compact(word) in self._known_names or compact(word) in self._company:
                return
            if self.rows:
                doubt = f"'{word}'의 뜻을 알 수 없으니 이 회사 전체의 값인지 확인하세요"
            else:
                self._known_names += " " + compact(word)  # 첫 표 앞의 이름은 신청 회사로 본다
        elif not self._company:
            self._company = name
            if self.rows and compact(name) not in self._known_names:
                doubt = "앞 표에는 없던 회사 이름이니 같은 회사의 값인지 확인하세요"
        elif compact(name) not in self._known_names and self._company not in name:
            doubt = f"앞에 적힌 '{self._company}'와 다른 회사일 수 있으니 누구의 값인지 확인하세요"
        if doubt:
            self._add_doubt(section, f"'{normalize(text)[:60]}' 아래의 값입니다. {doubt}")

    def _watch_unsure(self, section: Section, text: str, alone: bool) -> None:
        """'벤치마크 기업'처럼 뜻을 모르는 짧은 줄. 바로 아래에 재무제표가 오면 알린다."""
        if not alone or is_harmless(text) or looks_like_period(text):
            return
        word = strange_words(without_number(strip_unit(text)), above=True)
        fresh = word and self.rows and compact(word) not in self._known_names + self._company
        doubt = (
            f"'{normalize(text)[:60]}' 아래의 값입니다. '{word}'의 뜻을 알 수 없으니 이 회사 "
            "전체의 값인지 확인하세요"
        )
        for s in self._targets(section):
            s.unsure = doubt if fresh else ""

    def _add_doubt(self, section: Section, doubt: str) -> None:
        for s in self._targets(section):
            if doubt and doubt not in s.doubts:
                s.doubts = (*s.doubts, doubt)[-3:]
