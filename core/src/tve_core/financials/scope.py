"""표 위의 제목에 적힌 표시가 어디까지 걸리는지 정한다.

'1. 자회사 재무현황', '2025년 분기별 실적' 같은 제목의 표시는 그 아래의 표에만 걸린다. 같은 모양의
번호가 다시 나오거나 다른 재무제표의 이름이 나오면 끝난다. 번호가 없어 끝났는지 분명하지 않으면
끝난 것으로 보되 앞 제목을 옮겨 적어 알린다.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import replace

from ..evidence.verify import normalize
from .accounts import match_account
from .captions import Marks, is_own, read_caption, statement_title, without_number
from .state import Section
from .units import strip_unit
from .vocabulary import is_plain_title

Level = tuple[str, int]  # 번호의 모양과 순서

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


def level_of(text: str) -> Level | None:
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
    return match_account(bare) is None and (is_plain_title(bare) or read_caption(text).title)


def open_level(section: Section, text: str) -> None:
    """번호가 적힌 줄을 만났다. 같은 차례이거나 더 큰 단락이 시작되면 앞 제목의 표시를 끝낸다."""
    level = level_of(text)
    if level is None or not _is_heading(text):
        return
    shape, order = level
    at = max((n for n, (s, _) in enumerate(section.levels) if s == shape), default=-1)
    if at < 0 or (order and order <= section.levels[at][1]):
        # 처음 보는 모양이거나 번호가 다시 시작한다. 앞 제목 아래의 작은 단락이다
        section.levels = (*section.levels, level)
        return
    section.levels = (*section.levels[:at], level)
    section.title, section.flow = Marks(), ""
    if order and at < section.caption_depth:  # 순서가 없는 '□'는 끝났는지 분명하지 않다
        end_caption(section)


def end_caption(section: Section) -> None:
    """앞 제목의 표시를 끝낸다. 연결·별도는 문서 전체에 걸리는 말일 수 있어 남긴다."""
    section.caption = Marks(basis=section.caption.basis)
    section.caption_text, section.caption_depth = "", 0
    section.caption_used = section.caption_read = section.caption_grouped = False


def set_caption(section: Section, marks: Marks, text: str) -> str:
    """새 제목의 표시를 적용한다. 바로 윗줄도 제목이었으면 그 제목의 표시도 함께 걸린다.

    앞의 '경쟁사' 제목이 끝났는지 분명하지 않으면 알릴 말을 돌려준다.
    """
    old = section.caption
    unclear = old.foreign and section.caption_read and not (marks.foreign or is_own(text))
    doubt = _over_doubt(section.caption_text, text) if unclear else ""
    follows = bool(section.above) and section.above[-1][:60] == section.caption_text
    if follows and not section.caption_used and not is_own(text):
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
    return doubt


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
        s.caption_read = s.caption_read or (account and (foreign or not own))
