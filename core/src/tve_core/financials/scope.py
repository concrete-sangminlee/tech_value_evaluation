"""표 위의 제목에 적힌 표시가 어디까지 걸리는지 정한다.

'1. 자회사 재무현황', '2025년 분기별 실적'처럼 번호가 적힌 제목의 표시는 그 단락이 끝날 때까지
걸린다. 안쪽의 작은 단락, 본문, 재무제표 이름은 표시를 더할 뿐 지우지 않는다. 다만 '당사 재무현황',
'과거 실적'처럼 스스로 다른 값임을 말하는 제목 아래에는 바깥의 표시가 걸리지 않고, '붙임', '별첨'은
모든 단락을 끝낸다. 번호가 없어 끝났는지 분명하지 않으면 끝난 것으로 보되 앞 제목을 옮겨 적어
알린다.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import replace

from ..evidence.verify import normalize
from .accounts import match_account
from .captions import (
    COMPANY_CELL,
    SENTENCE,
    Marks,
    flow_name,
    is_harmless,
    is_item,
    is_own,
    marks_of,
    read_caption,
    statement_title,
    without_number,
    without_plan,
)
from .periods import Period, is_lead_word, one_period
from .state import HEAD, INFO, LIST, OVER_DOUBT, Level, Section
from .titles import is_table_name
from .units import strip_unit
from .vocabulary import is_plain_title, strange_words

_HANGUL = "가나다라마바사아자차카타파하"
_ROMAN = {"I": 1, "V": 5, "X": 10}
_NUMBERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("표", re.compile(r"[<(\[]?\s*(?:표|별표|별첨|첨부|붙임|그림|Table)\s*(\d+)", re.IGNORECASE)),
    ("장", re.compile(r"제?\s*(\d{1,2})\s*장(?=\s|[.)])")),
    ("절", re.compile(r"제?\s*(\d{1,2})\s*절(?=\s|[.)])")),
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
_RANK = {"장": 0, "절": 1, "I.": 1, "1.1": 10, "1.1.1": 11}
# 1부터 시작하지 않은 번호는 새로 시작한 안쪽 단락이 아니므로 흔히 쓰는 차례로 안팎을 정한다
_USUAL = {s: n for n, s in enumerate(("장", "절", "I.", "1.", "가.", "1)", "가)", "(1)", "(가)"))}
# 재무제표 앞에 놓이는 다른 단락의 이름: '투자 계획', '향후 계획'
_PLAN_WORD = re.compile(r"계획|향후|미래|목표|예산|전망")
_ESTIMATE = re.compile(r"추정|예상|예측")
# 앞날의 값을 적는 장의 이름. 문서 이름일 뿐인 '사업계획서'는 뺀다
_PLAN_CHAPTER = re.compile(r"(?:사업화?|영업|경영)\s?계획(?!서|안)")
# '재무현황 및 전망': 결산한 표와 앞날의 표를 함께 묶은 제목이다
_MIXED = re.compile(r"(?:재무|매출|손익|경영)\s?(?:현황|상태|성과)\s*(?:및|과|와|·|,|/)")
# '추정 재무제표'는 그 아래의 '손익계산서'까지 묶은 표의 이름이다
_STATEMENTS = re.compile(r"(?:재무제표|손익계산서|재무상태표|대차대조표)")
_ACTUAL = re.compile(r"실적|결산|과거|최근")
_CLOSED = re.compile(r"실적|결산|과거")
_POINTS = re.compile(r"다음|아래|같다|같습니다")
_NOT_ACTUAL = re.compile(r"가결산|잠정|대비|추정|예상|예측|전망|향후|미래|계획|예산|목표")
_OWNER = re.compile(r"(?:당사|자사|본사|신청\s?(?:기업|회사))(?:\s?현황)?")
# '주요 경쟁사 : 한빛전자'처럼 회사 개요에 적은 사실. 다음 제목에는 걸리지 않는다
_FACT = re.compile(
    r"(?:주요|직접|국내|해외)?\s*(?:경쟁|유사|비교|종속|관계|계열|동종|자|모)\s?(?:사|회사|업체|기업)(?:명)?"
    r"\s*[:：]\s*\S"
)
_ATTACHED = re.compile(
    r"[\W_]*(?:(?:붙임|별첨|첨부|부록|참고\s?자료)\s*(?:\d+|[가-하](?=[.)]))?[\W_]*(?P<name>.*)"
    r"|표준\s?(?:재무제표\s?증명|재무상태표|대차대조표|손익계산서|재무제표).*)"
)
_WHOLE_NAME = re.compile(
    r"(?:(?:주요|요약|최근|약식|회사|연간|\d개?년간?)\s*)*(?:재무\s?(?:현황|상태|제표|정보|상황)|손익\s?현황|매출\s?현황"
    r"|경영\s?(?:실적|성과|현황)|영업\s?실적)"
)
_YEAR_NAME = re.compile(r"[^\w(\[]*((?:19|20)\d{2})\s*년도?\s+(\D+)$")
_LIST_CELLS = 3  # 이만한 칸이 나란하면 한 회사의 정보가 아니라 여럿을 견준 표로 본다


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


def is_actual(text: str) -> bool:
    """'과거 실적', '최근 2개년 재무현황'처럼 이미 결산한 값임을 스스로 말하는 제목인가."""
    bare = without_number(strip_unit(text))
    if SENTENCE.search(bare):
        return False
    return bool(_ACTUAL.search(bare)) and not _NOT_ACTUAL.search(bare)


def is_fact(text: str) -> bool:
    """'○ 주요 경쟁사 : 한빛전자'처럼 사실 하나를 적은 줄인가. 번호가 있으면 제목이다."""
    level = level_of(text)
    return not (level and level[1]) and _FACT.match(without_number(text)) is not None


def is_attached(text: str) -> bool:
    """'[붙임 1] 재무제표', '별첨', '표준재무제표증명'처럼 본문이 끝나고 붙인 자료의 제목인가."""
    bare = strip_unit(normalize(text))
    m = _ATTACHED.fullmatch(bare)
    if m is None or SENTENCE.search(bare) or len(bare.split()) > 8:
        return False
    return not m["name"] or (is_table_name(m["name"]) and not match_account(m["name"]))


def _is_owner(text: str) -> bool:
    """'당사 재무현황'처럼 신청 회사의 표를 여는 제목인가. '(1) 당사'처럼 홀로 적어도 그렇다."""
    bare = without_number(strip_unit(text)).strip("[]<>() ")
    named = is_own(text) and _is_heading(text) and not SENTENCE.search(bare)
    return named or _OWNER.fullmatch(bare) is not None


def _level(shape: str, order: int, text: str) -> Level:
    bare = without_number(strip_unit(text))
    marks = Marks() if is_fact(text) else replace(marks_of(bare), basis="")
    marks = without_plan(marks) if is_item(text) else marks
    flow = flow_name(text) or ("현금흐름표" if statement_title(text) == "현금흐름표" else "")
    return Level(shape, order, marks, flow, _is_owner(text), is_actual(text), bare[:40])


def open_level(section: Section, text: str) -> str:
    """제목 줄을 만났다. 같은 차례이거나 더 큰 단락이 시작되면 앞 단락의 표시를 끝낸다.

    앞 단락이 끝났는지 분명하지 않으면 알릴 말을 돌려준다.
    """
    section.rival = "" if is_attached(text) or _is_owner(text) else section.rival
    if is_attached(text):
        fresh = all(x.table in ("", HEAD) for x in section.levels) and not section.caption_used
        hidden = _outer_plan(section) if fresh else ""
        section.levels, section.title, section.flow = (), Marks(), ""
        section.month_line = ("", None)
        end_caption(section)
        section.hidden = hidden
        return ""
    owner, heading = _is_owner(text), _is_heading(text)
    if owner or (heading and is_actual(text)):
        section.hidden = "" if section.caption_used else _outer_plan(section)
        kept = section.caption if not owner else replace(section.caption, foreign="")
        section.caption, section.chapter = without_plan(kept), ""
    doubt = ""
    if (level := level_of(text)) is None:
        doubt = _open_plain(section, text)
    else:
        _open_numbered(section, *level, text)
    # '한빛전자 손익'처럼 모르는 말이 든 이름도 작은 제목일 수 있다. 이제부터 오는 표는 바깥 제목
    # 바로 아래의 표가 아니다
    named = is_table_name(without_number(text)) and not SENTENCE.search(text)
    if owner or heading or (named and match_account(text) is None):
        last = len(section.levels) - 1
        section.levels = tuple(
            replace(x, table=x.table or HEAD) if n < last or level is None else x
            for n, x in enumerate(section.levels)
        )
    return doubt


def _open_numbered(section: Section, shape: str, order: int, text: str) -> None:
    owner = _is_owner(text)
    if _is_heading(text):
        section.month_line = ("", None)
    if shape == "표":  # 표의 번호는 단락의 번호가 아니다. 앞 표의 제목만 끝낸다
        before = level_of(section.caption_text)
        if before and before[0] == shape and before[1] < order and _is_heading(text):
            section.title, section.flow = Marks(), ""
            end_caption(section)
        if section.levels and _is_heading(text) and not section.levels[-1].shape:
            section.levels = section.levels[:-1]
        if owner and section.levels:
            section.levels = (*section.levels, Level("", own=True, table=HEAD))
        return
    heading = _is_heading(text) or owner
    same = [(x.order, n) for n, x in enumerate(section.levels) if x.shape == shape]
    # 같은 번호가 또 나와도 새 단락이다. '1.'만은 안쪽에서 다시 시작한 번호일 수 있다
    smaller = [s for s in same if not order or s[0] < order]
    at = max(smaller or [s for s in same if s[0] == order > 1], default=(0, -1))[1]
    if not heading:
        # 이름을 모르는 단락은 바로 앞 번호에 이어질 때만 제목으로 본다
        follows = at >= 0 and order in (0, section.levels[at].order + 1)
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
    if at < 0 and shape in "□■":  # '□' 아래의 '○'에 적힌 표시는 다음 '□'에서 끝난다
        items = [n for n, x in enumerate(section.levels) if x.shape in _BULLETS - {"□", "■"}]
        if items:
            _close(section, items[0])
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
    # '□ 추정 재무제표' 아래의 작은 제목마다 표가 있었으면 다음 '□'는 새 단락이다
    grouped = section.levels[at].table == HEAD and section.caption_used
    section.levels = section.levels[:at]
    section.title, section.flow, section.balances = Marks(), "", False
    if at + unclear < section.caption_depth or (at < section.caption_depth and grouped):
        end_caption(section)


def _open_plain(section: Section, text: str) -> str:
    """번호가 없는 제목. '당사 재무현황', '과거 실적'이면 바깥 단락의 표시가 걸리지 않게 적어 둔다.

    '경쟁사' 단락에 이미 제 표가 있었으면 그 뒤의 '재무현황'은 회사 자신의 표로 보고 알린다.
    """
    own = _is_owner(text)
    if not section.levels or not (own or _is_heading(text)):
        return ""
    actual, marks = is_actual(text), section.outer_marks
    if own or (actual and (marks.forecast or marks.plan)):
        section.levels = (*section.levels, Level("", own=own, actual=actual))
        return ""
    foreign = [x for x in section.standing if x.marks.foreign]
    bare = re.match(r"[가-힣\d]", normalize(text)) is not None
    if foreign and foreign[-1].table == LIST and bare and _names_whole(text):
        section.levels = (*section.levels, Level("", own=True))
        section.rival = foreign[-1].text
        return _over_doubt(foreign[-1].text, text)
    return ""


def _names_whole(text: str) -> bool:
    """'요약 재무현황', '손익계산서'처럼 회사 전체의 재무제표를 여는 이름인가."""
    bare = without_number(strip_unit(text))
    return statement_title(text) is not None or _WHOLE_NAME.fullmatch(bare) is not None


def titled_year(above: Sequence[str]) -> tuple[Period, ...]:
    """'구분 | 금액' 위의 '2025년 재무현황'처럼 표의 이름 앞에 적힌 한 해."""
    found = [_YEAR_NAME.match(without_number(strip_unit(t))) for t in above]
    named = [m for m in found if m and is_table_name(m[2]) and match_account(m[2]) is None]
    return (Period(year=int(named[-1][1])),) if named and not SENTENCE.search(named[-1][2]) else ()


def saw_row(sections: Sequence[Section], cells: Sequence[str]) -> None:
    """제목 아래에서 글만 적힌 표의 행을 만났다. 여럿을 견준 표인지 한 회사의 정보인지 적어 둔다."""
    if len(cells) < 2:
        return
    company = COMPANY_CELL.fullmatch(cells[0].replace(" ", "")) is not None
    named = company and bool(strange_words(cells[1], above=True))
    if not named and (company or (is_lead_word(cells[0]) and len(cells) >= _LIST_CELLS)):
        _set_table(sections, LIST)
    else:
        _set_table(sections, INFO)


def _set_table(sections: Sequence[Section], kind: str) -> None:
    for s in sections:
        s.caption_table = s.caption_table or kind
        s.levels = tuple(replace(x, table=x.table or kind) for x in s.levels)


def end_caption(section: Section) -> None:
    """앞 제목의 표시를 끝낸다. 연결·별도는 문서 전체에 걸리는 말일 수 있어 남긴다."""
    section.caption = Marks(basis=section.caption.basis)
    section.caption_text, section.caption_depth = "", 0
    section.caption_used = section.caption_read = section.caption_grouped = False
    section.caption_table = section.chapter = section.hidden = ""


def softened(marks: Marks, text: str) -> Marks:
    """번호 없는 '투자 계획', '향후 계획'은 그 아래 재무제표까지 추정으로 만들지 않는다."""
    level = level_of(text)
    numbered = level is not None and level[1] > 0
    future = re.search(r"전망|향후", text) and not SENTENCE.search(normalize(text))
    if numbered or not marks.forecast or future or not _is_other_plan(text):
        return marks
    return replace(marks, forecast=False, plan=True)


def _is_other_plan(text: str) -> bool:
    bare = without_number(strip_unit(text))
    plan = _PLAN_WORD.search(bare) and not _ESTIMATE.search(bare)
    return bool(plan) and not is_table_name(bare)


def _is_over(section: Section) -> bool:
    """'향후 전망', '투자 계획'의 본문이 끝났는가. 그 뒤의 재무제표에는 걸리지 않는다."""
    apart = section.caption_used or not _is_just_above(section)
    text = section.caption_text
    return apart and _is_other_plan(text) and not _PLAN_CHAPTER.search(text)


def _is_just_above(section: Section) -> bool:
    return bool(section.above) and section.above[-1][:60] == section.caption_text


def set_caption(section: Section, marks: Marks, text: str) -> str:
    """새 제목의 표시를 적용한다. 바로 윗줄도 제목이었으면 그 제목의 표시도 함께 걸린다.

    앞의 '경쟁사' 제목이 끝났는지 분명하지 않으면 알릴 말을 돌려준다.
    """
    if is_fact(section.caption_text):
        doubt = _over_doubt(section.caption_text, text) if _follows_directly(section, text) else ""
        doubt = "" if is_own(text) else doubt
        end_caption(section)
        set_caption(section, marks, text)
        return doubt
    old, written = section.caption, section.caption_text
    chapter = _chapter_above(section, text)
    follows, used, read = _is_just_above(section), section.caption_used, section.caption_read
    over, planned = _is_over(section), _planned_caption(section)
    if follows and not used and not is_own(text):
        if not (marks.partial or marks.foreign) and (old.partial or old.foreign):
            section.caption = replace(
                old, basis=marks.basis or old.basis, forecast=marks.forecast or old.forecast
            )
            section.caption_text = text[:60]
            return ""
        if not marks.foreign:
            marks = replace(marks, foreign=old.foreign)
    if chapter:
        marks = replace(marks, forecast=marks.forecast or old.forecast, plan=marks.plan or old.plan)
    if chapter or used:
        section.hidden = ""
    elif not over:
        section.hidden = planned or section.hidden
    section.chapter = chapter
    section.caption = replace(marks, basis=marks.basis or old.basis)
    section.caption_text, section.caption_depth = text[:60], len(section.levels)
    section.caption_used = section.caption_read = section.caption_grouped = False
    section.caption_table = ""
    now = marks.over(section.outer_marks)
    if is_own(text) or now.foreign or now.partial or now.forecast:
        return ""
    # 앞 제목 아래에 표가 없었으면 그 제목이 이 표까지 걸리는지 알 수 없다
    marked = old.foreign or old.partial or (old.forecast and not over)
    unclear = marked and (read or not used)
    section.rival = written if unclear and old.foreign else section.rival
    return _over_doubt(written, text) if unclear else ""


def _follows_directly(section: Section, text: str) -> bool:
    return _is_just_above(section) and level_of(text) is None


def _chapter_above(section: Section, text: str) -> str:
    """번호 없는 '사업계획' 뒤에 표가 나오기 전에 온 작은 제목이면 표시를 이어 줄 앞의 제목."""
    old, above = section.caption, section.chapter or section.caption_text
    if section.caption_used or level_of(text) or not (old.forecast or old.plan):
        return ""
    if _is_owner(text) or is_actual(text) or _is_over(section):
        return ""
    planned = _PLAN_CHAPTER.search(above) if old.plan else True
    return above if planned else ""


def _below_caption(section: Section) -> list[str]:
    """지금 제목과 표 사이의 글."""
    above = [t[:60] for t in section.above]
    if section.caption_text in above:
        del above[: above.index(section.caption_text) + 1]
    return above


def is_planned(section: Section) -> bool:
    """표의 이름 자체에 '추정', '계획'이 적혀 있는가. '재무현황 및 전망'은 그렇게 보지 않는다."""
    if section.title.forecast or section.sheet_marks.forecast:
        return True
    text, below = section.caption_text, _below_caption(section)
    if any(says_actual(t) for t in below):
        return False  # '5. 재무계획' 아래의 '과거 실적은 다음과 같다.'
    if not section.caption.forecast or section.caption_grouped or _MIXED.search(text):
        return False
    if _is_other_plan(text) and (
        text not in [t[:60] for t in section.above]
        or any(strip_unit(t).strip("()[] ") for t in below)
    ):
        return False
    return marks_of(without_number(strip_unit(text))).forecast


def plan_chapter(section: Section) -> str:
    """표가 놓인 장이 앞날의 값을 적는 장이면 그 제목. 작은 제목이 '당사 손익'이어도 돌려준다.

    끝난 해만 적힌 표까지 추정으로 볼지는 표에 적힌 해를 모두 읽은 뒤에 정한다.
    """
    if is_planned(section):
        return ""
    chapter = _outer_plan(section)
    grouped = _STATEMENTS.search(chapter) and not _MIXED.search(chapter)
    if grouped and section.marks.forecast and marks_of(chapter).forecast:
        written = (section.caption_text, *_below_caption(section))
        return chapter if any(says_actual(t) for t in written) else ""
    return chapter


def _outer_plan(section: Section) -> str:
    named = [
        x.text for x in section.levels if x.marks.forecast or _PLAN_CHAPTER.search(x.text or "")
    ]
    return _planned_caption(section) or (named[-1] if named else section.hidden)


def _planned_caption(section: Section) -> str:
    """번호 없는 '재무추정', '사업계획'이 지금 걸려 있으면 그 제목."""
    written = without_number(section.caption_text)
    if section.caption.forecast or (section.caption.plan and _PLAN_CHAPTER.search(written)):
        return section.chapter or written
    return ""


def says_actual(text: str) -> bool:
    """'과거 실적은 다음과 같다.'처럼 표가 이미 결산한 값임을 알리는 글인가."""
    words = _ACTUAL
    if SENTENCE.search(text):  # '최근의 수치를 정리한 표이다.'만으로는 결산한 값인지 알 수 없다
        if not _POINTS.search(text):
            return False
        words = _CLOSED
    return bool(words.search(text)) and not _NOT_ACTUAL.search(text)


def chapter_of(section: Section) -> str:
    """지금 걸린 '추정', '계획'이 바깥 제목에서 온 것이면 그 제목. 표의 이름에 적혔으면 빈 글."""
    if section.title.forecast or section.chapter:
        return section.chapter
    if section.caption.forecast or section.caption.plan:
        return without_number(section.caption_text) if section.caption_grouped else ""
    named = [x.text for x in section.standing if x.marks.forecast or x.marks.plan]
    return named[-1] if named else ""


def _over_doubt(written: str, text: str) -> str:
    return (
        f"{OVER_DOUBT}'{written}'의 말이 '{normalize(text)[:40]}' 아래에도 걸리면 회사 자신의 "
        "한 해 결산값이 아니니 확인하세요"
    )


def next_statement(section: Section, text: str) -> str:
    """다른 재무제표의 이름을 만났다. 앞 제목의 표시가 끝났는지 분명하지 않으면 알릴 말을 돌려준다.

    제목 바로 아래에 재무제표 이름이 오면 그 뒤의 재무제표에도 걸리는 제목이다.
    """
    marks = section.caption
    section.title, section.flow = Marks(), ""
    if is_own(text):
        hidden = section.hidden
        end_caption(section)
        section.hidden = hidden
        return ""
    if is_fact(section.caption_text):
        doubt = _over_doubt(section.caption_text, text) if _follows_directly(section, text) else ""
        end_caption(section)
        return doubt
    if _is_over(section):
        end_caption(section)
        return ""
    if marks.foreign and section.caption_table == LIST and not section.caption_grouped:
        written = section.caption_text
        end_caption(section)
        section.rival = written
        return "" if section.outer_marks.foreign else _over_doubt(written, text)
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
    _set_table(sections, LIST)
    for s in sections:
        s.caption_used, s.renamed = True, ""
        foreign = bool(s.caption.foreign)
        s.caption_read = s.caption_read or foreign or not (account and own)
