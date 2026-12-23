"""표 위의 제목에 적힌 표시가 어디까지 걸리는지 정한다.

'1. 자회사 재무현황', '2025년 분기별 실적'처럼 번호가 적힌 제목의 표시는 그 단락이 끝날 때까지
걸린다. 안쪽의 작은 단락, 본문, 재무제표 이름은 표시를 더할 뿐 지우지 않는다. 번호가 없어 끝났는지
분명하지 않으면 끝난 것으로 보되 앞 제목을 옮겨 적어 알린다.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import replace

from ..evidence.verify import normalize
from .accounts import match_account
from .captions import (
    SENTENCE,
    Marks,
    flow_name,
    is_harmless,
    is_own,
    marks_of,
    read_caption,
    statement_title,
    without_number,
)
from .periods import one_period
from .state import Level, Section
from .titles import is_table_name
from .units import strip_unit
from .vocabulary import is_plain_title

_HANGUL = "가나다라마바사아자차카타파하"
_ROMAN = {"I": 1, "V": 5, "X": 10}
_NUMBERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("표", re.compile(r"[<(\[]?\s*(?:표|별표|별첨|첨부|붙임|그림|Table)\s*(\d+)", re.IGNORECASE)),
    ("장", re.compile(r"제?\s*(\d{1,2})\s*[장절](?=\s|[.)])")),
    ("I.", re.compile(r"([IVX]+)\s*[.)](?=\s|[가-힣])")),
    ("(1)", re.compile(r"[(\[<]\s*(\d{1,2})\s*[)\]>]")),
    ("(가)", re.compile(r"[(\[<]\s*([가-하])\s*[)\]>]")),
    ("1.1.1", re.compile(r"\d{1,2}[.\-]\d{1,2}[.\-](\d{1,2})[.)]?(?=\s)")),
    ("1.1", re.compile(r"\d{1,2}[.\-](\d{1,2})[.)]?(?=\s)")),
    ("1.", re.compile(r"(\d{1,2})\s*\.(?!\d)")),
    ("1)", re.compile(r"(\d{1,2})\s*\)")),
    ("가.", re.compile(r"([가-하])\s*\.(?=\s|[가-힣])")),
    ("가)", re.compile(r"([가-하])\s*\)")),
)
_BULLET = re.compile(r"([□■○●◇◆▶▷☞])\s*\S")
_BULLETS = frozenset("□■○●◇◆▶▷☞")
_PARENT = re.compile(r"(\d{1,2})[.\-]\d")  # '3.1'이 놓인 장의 번호
# 모양만 보아도 바깥 단락임을 아는 번호. 나머지는 나온 차례로 안팎을 정한다
_RANK = {"장": 0, "I.": 1, "1.1": 10, "1.1.1": 11}
# 1부터 시작하지 않은 번호는 새로 시작한 안쪽 단락이 아니므로 흔히 쓰는 차례로 안팎을 정한다
_USUAL = {s: n for n, s in enumerate(("장", "I.", "1.", "가.", "1)", "가)", "(1)", "(가)"))}
# 재무제표 앞에 놓이는 다른 단락의 이름: '투자 계획', '향후 계획'
_PLAN_WORD = re.compile(r"계획|향후|미래|목표|예산|전망")
_ESTIMATE = re.compile(r"추정|예상|예측")


def level_of(text: str) -> tuple[str, int] | None:
    """줄 앞에 적힌 번호의 모양과 순서: '2. 손익계산서' → ('1.', 2). 글머리표의 순서는 0이다."""
    s = normalize(text)
    for shape, pattern in _NUMBERS:
        if m := pattern.match(s):
            return shape, _order(m[1])
    m = _BULLET.match(s)
    return (m[1], 0) if m else None


def _order(written: str) -> int:
    if written.isdigit():
        return int(written)
    if written in _HANGUL:
        return _HANGUL.index(written) + 1
    if not all(c in _ROMAN for c in written):
        return 0
    values = [_ROMAN[c] for c in written]
    return sum(-v if v < max(values[n:]) else v for n, v in enumerate(values))


def _is_heading(text: str) -> bool:
    """번호가 새 단락을 뜻하는 줄인가. '1. 유동자산'처럼 표 안의 묶음 이름은 아니다."""
    bare = without_number(strip_unit(text))
    if statement_title(text) is not None:
        return True
    if (period := one_period(bare)) is not None and period.note:
        return True  # '2025년 3분기 결산'
    return match_account(bare) is None and (is_plain_title(bare) or read_caption(text).title)


def _is_topic(text: str) -> bool:
    """'3. 제품 소개'처럼 재무와 상관없는 단락의 이름으로 보이는가."""
    bare = without_number(strip_unit(text))
    short = len(bare.split()) <= 6 and not re.search(r"\d", bare)
    return short and not SENTENCE.search(bare) and not is_harmless(bare)


def _level(shape: str, order: int, text: str) -> Level:
    marks = marks_of(without_number(strip_unit(text)))
    flow = flow_name(text) or ("현금흐름표" if statement_title(text) == "현금흐름표" else "")
    return Level(shape, order, replace(marks, basis="", plan=False), flow, is_own(text))


def open_level(section: Section, text: str) -> None:
    """제목 줄을 만났다. 같은 차례이거나 더 큰 단락이 시작되면 앞 단락의 표시를 끝낸다."""
    level = level_of(text)
    if level is None:
        _open_plain(section, text)
        return
    shape, order = level
    if _is_heading(text):
        section.month_line = ("", None)
    if shape == "표":  # 표의 번호는 단락의 번호가 아니다. 앞 표의 제목만 끝낸다
        before = level_of(section.caption_text)
        if before and before[0] == shape and before[1] < order and _is_heading(text):
            section.title, section.flow = Marks(), ""
            end_caption(section)
        return
    heading = _is_heading(text)
    same = [(x.order, n) for n, x in enumerate(section.levels) if x.shape == shape]
    at = max((s for s in same if not order or s[0] < order), default=(0, -1))[1]
    if not heading:
        # 이름을 모르는 단락은 바로 앞 번호에 이어질 때만 제목으로 본다
        follows = at >= 0 and order == section.levels[at].order + 1
        if follows and _is_topic(text):
            _close(section, at)
            section.levels = (*section.levels, Level(shape, order))
        elif order == 1 and match_account(without_number(strip_unit(text))) is None:
            section.levels = (*section.levels, Level(shape, order))
        return
    _leave_chapter(section, shape, normalize(text))
    if at < 0 and order > 1 and shape in _USUAL:
        inner = [n for n, x in enumerate(section.levels) if _USUAL.get(x.shape, 0) > _USUAL[shape]]
        if inner:
            _close(section, inner[0])
    at = at if at < len(section.levels) else -1
    if at >= 0:  # 처음 보는 모양이거나 번호가 다시 시작하면 앞 제목 아래의 작은 단락이다
        _close(section, at, unclear=not order)
    section.levels = (*section.levels, _level(shape, order, text))


def _leave_chapter(section: Section, shape: str, text: str) -> None:
    """'3.1'이면 2장을, 'Ⅲ.'이면 그보다 작은 모양의 단락을 끝낸다."""
    m = _PARENT.match(text) if shape in ("1.1", "1.1.1") else None
    parents = [n for n, x in enumerate(section.levels) if x.shape in ("1.", "장")]
    if m and parents and section.levels[parents[-1]].order < int(m[1]):
        outer = section.levels[parents[-1]].shape
        _close(section, parents[-1])
        section.levels = (*section.levels, Level(outer, int(m[1])))
        return
    rank = _RANK.get(shape, 9 if shape == "1." else 99)
    known = any(x.shape == shape for x in section.levels)
    inner = [n for n, x in enumerate(section.levels) if _RANK.get(x.shape, 9) > rank]
    if inner and not known:
        _close(section, inner[0])


def _close(section: Section, at: int, *, unclear: bool = False) -> None:
    """at째 단락과 그 안의 단락을 끝낸다. 순서가 없는 '□'는 제목이 끝났는지 분명하지 않다."""
    section.levels = section.levels[:at]
    section.title, section.flow, section.balances = Marks(), "", False
    if not unclear and at < section.caption_depth:
        end_caption(section)


def _open_plain(section: Section, text: str) -> None:
    """번호가 없는 제목. '당사 재무현황'이면 바깥 단락의 '경쟁사'가 걸리지 않게 적어 둔다."""
    if not (section.levels and _is_heading(text)):
        return
    if section.caption_used:
        while section.levels and section.levels[-1].shape in _BULLETS:
            section.levels = section.levels[:-1]
    if is_own(text):
        section.levels = (*section.levels, Level("", own=True))


def end_caption(section: Section) -> None:
    """앞 제목의 표시를 끝낸다. 연결·별도는 문서 전체에 걸리는 말일 수 있어 남긴다."""
    section.caption = Marks(basis=section.caption.basis)
    section.caption_text, section.caption_depth = "", 0
    section.caption_used = section.caption_read = section.caption_grouped = False


def softened(marks: Marks, text: str) -> Marks:
    """번호 없는 '투자 계획', '향후 계획'은 그 아래 재무제표까지 추정으로 만들지 않는다."""
    level = level_of(text)
    numbered = level is not None and level[1] > 0
    if numbered or not marks.forecast or "전망" in text or not _is_other_plan(text):
        return marks
    return replace(marks, forecast=False, plan=True)


def _is_other_plan(text: str) -> bool:
    bare = without_number(strip_unit(text))
    plan = _PLAN_WORD.search(bare) and not _ESTIMATE.search(bare)
    return bool(plan) and not is_table_name(bare)


def _is_over(section: Section) -> bool:
    """'향후 전망', '투자 계획'의 본문이 끝났는가. 그 뒤의 재무제표에는 걸리지 않는다."""
    apart = section.caption_used or not _is_just_above(section)
    return apart and _is_other_plan(section.caption_text)


def _is_just_above(section: Section) -> bool:
    return bool(section.above) and section.above[-1][:60] == section.caption_text


def set_caption(section: Section, marks: Marks, text: str) -> str:
    """새 제목의 표시를 적용한다. 바로 윗줄도 제목이었으면 그 제목의 표시도 함께 걸린다.

    앞의 '경쟁사' 제목이 끝났는지 분명하지 않으면 알릴 말을 돌려준다.
    """
    old, written = section.caption, section.caption_text
    follows, used, read = _is_just_above(section), section.caption_used, section.caption_read
    over = _is_over(section)
    if follows and not used and not is_own(text):
        if not (marks.partial or marks.foreign) and (old.partial or old.foreign):
            section.caption = replace(
                old, basis=marks.basis or old.basis, forecast=marks.forecast or old.forecast
            )
            section.caption_text = text[:60]
            return ""
        if not marks.foreign:
            marks = replace(marks, foreign=old.foreign)
    section.caption = replace(marks, basis=marks.basis or old.basis)
    section.caption_text, section.caption_depth = text[:60], len(section.levels)
    section.caption_used = section.caption_read = section.caption_grouped = False
    now = marks.over(section.outer_marks)
    if is_own(text) or now.foreign or now.partial or now.forecast:
        return ""
    # 앞 제목 아래에 표가 없었으면 그 제목이 이 표까지 걸리는지 알 수 없다
    marked = old.foreign or old.partial or (old.forecast and not over)
    unclear = marked and (read or not used)
    return _over_doubt(written, text) if unclear else ""


def _over_doubt(written: str, text: str) -> str:
    return (
        f"앞에 적힌 제목 '{written}'의 말이 '{normalize(text)[:40]}' 아래에도 걸리면 회사 자신의 "
        "한 해 결산값이 아니니 확인하세요"
    )


def next_statement(section: Section, text: str) -> str:
    """다른 재무제표의 이름을 만났다. 앞 제목의 표시가 끝났는지 분명하지 않으면 알릴 말을 돌려준다.

    제목 바로 아래에 재무제표 이름이 오면 그 뒤의 재무제표에도 걸리는 제목이다.
    """
    marks = section.caption
    section.title, section.flow = Marks(), ""
    if is_own(text):
        end_caption(section)
        return ""
    if _is_over(section):
        end_caption(section)
        return ""
    if not section.caption_used:
        section.caption_grouped = True
        return ""
    if section.caption_grouped or not (marks.foreign or marks.partial or marks.forecast):
        return ""
    written, doubtful = section.caption_text, section.caption_read
    end_caption(section)
    return _over_doubt(written, text) if doubtful else ""


def mark_used(sections: Sequence[Section], *, account: bool) -> None:
    """제목 아래에서 숫자가 적힌 행을 읽었다."""
    # 열마다 분기나 추정이 적혀 있으면 제목은 그 표를 설명한 말이다
    own = any(p.note or p.undated for _, p in sections[0].header.periods)
    for s in sections:
        s.caption_used, s.renamed = True, ""
        foreign = bool(s.caption.foreign)
        s.caption_read = s.caption_read or foreign or not (account and own)
