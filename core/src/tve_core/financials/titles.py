"""제목 줄의 이름과 기간을 다루는 규칙: 어떤 줄이 새 표의 제목인지, 두 줄 제목을 어떻게 잇는지."""

from __future__ import annotations

import re
from collections.abc import Sequence

from ..evidence.verify import compact
from .columns import Cells
from .periods import (
    HeaderCell,
    Period,
    is_lead_word,
    lead_word,
    looks_like_period,
    scan_header,
)
from .units import strip_unit

# 표 이름이 아니라 날짜나 기간을 적은 행의 이름. '결산일'만은 새 표의 제목일 수도 있다
EVENT_LABEL = re.compile(
    r"(?:총회|확정|보고서?|작성|승인|발행|등록|취득|설립|시작|종료|만료|지급|상환|공시|배당|계약"
    r"|체결|출원|변제|납입|준공|완료|발생|기준|결산|마감)일$|(?:일자|날짜|만기|만료|기한|시기|시점)$"
)
CLOSING_LABEL = re.compile(r"(?:결산|기준|마감)(?:일자?|월)?$")
_FISCAL_LABEL = re.compile(r"(?:결산|기준|마감)(?:일자?|월|기)$|설립연도$")
_ONE_DATE = re.compile(
    r"[(\[]?(?P<label>[^\d:(\[]*[가-힣])\s*[:(]?\s*"
    r"(?:(?P<full>(?:19|20)\d{2}\D{1,2}0?1\D{1,2}0?1\D{1,4}(?:(?:19|20)\d{2}\D{1,2})?12\D{1,2}31\D{0,3})"
    r"|(?:제\s*\d+\s*기|(?:19|20)\d{2}(?:\s*[년월.\-/]\s*\d{1,2}){0,2}\s*[월일년.]?"
    r"|\d{1,2}\s*월(?:\s*\d{1,2}\s*일|\s*말)?(?:\s+\d{1,2}\s*월\s*\d{1,2}\s*일)*))\s*[)\]]?"
)
CODE_COLUMN = re.compile(r"(?:계정|과목|항목)?(?:코드|번호|No\.?|CODE|순번|연번)", re.IGNORECASE)
SPAN_LABEL = re.compile(r"(?:기간|연도|년도|결산기|결산월|월수|개월수)$")
# 재무제표나 요약표의 이름에 쓰는 말. 이 말이 없는 '신제품 출시 2024년 2025년'은 표 이름이 아니다
_TITLE_WORD = re.compile(
    r"손익|재무|매출|이익|수익|비용|원가|실적|성과|경영|영업|자산|부채|자본|계정|항목|요약|현황"
    r"|지표|추이|비교|계산서|상태표|현금흐름|연결|별도|결산|회계|기준|금액|내역|단위|주식회사|㈜"
)
_EVENT_WORD = re.compile(
    r"(?:출시|준공|완공|착공|출원|등록|인증|취득|획득|유치|개발|설립|수상|선정|발행|체결|계약|인수"
    r"|합병|투자|증자|상장|이전|개시|도입|완료|예정|인정|증설|상환)$"
)
# 한 해 아래의 여러 열 가운데 회사 전체의 한 해 금액을 적는 열
_WHOLE_COLUMN = re.compile(
    r"합계|계|총계|총액|전체|세부|연간|통기|당사|자사|회사|회사전체|(?:수정|조정|감사|결산)후|최종|확정"
)
_RATE_COLUMN = re.compile(r".*(?:율|률|비|비중|차이|차액|증감|대비)$")
_ADJACENT_YEARS = re.compile(
    r"(?<!\d)((?:19|20)\d{2})\s*(?:년도?)?\s+((?:19|20)\d{2})(?!\d)\s*(?:년도?)?"
)


def is_event(label: str) -> bool:
    """'신제품 출시', '벤처기업 인증'처럼 일어난 일을 적은 행의 이름인가."""
    return bool(_EVENT_WORD.search(compact(label)))


def is_dated_event(text: str) -> bool:
    """'설립일 2016.03.02', '공장 증설 완료(2025년)', '결산월 12월'처럼 날짜 하나를 적은 줄인가."""
    m = _ONE_DATE.fullmatch(text.strip())
    if m is None:
        return False
    label = compact(m["label"])
    if m["full"]:
        return bool(SPAN_LABEL.search(label))
    return bool(EVENT_LABEL.search(label) or _FISCAL_LABEL.search(label)) or (is_event(label))


def is_table_name(label: str) -> bool:
    """재무제표나 요약표의 이름으로 보이는가. 빈 이름도 제목일 수 있다."""
    s = compact(label)
    return not s or (bool(_TITLE_WORD.search(s)) and not is_event(label))


def headed(text: str) -> tuple[str, list[HeaderCell] | None]:
    """'손익 현황 2024년 2025년'처럼 모르는 말로 시작하는 제목 줄: 앞의 말과 나머지의 열."""
    words = text.split()
    if looks_like_period(text) and len(words) <= 24:
        for n in range(1, len(words)):
            scanned = scan_header(" ".join(words[n:]))
            if scanned and any(c.period for c in scanned):
                while is_lead_word(words[n]):  # '주요 계정 2025년 2024년'
                    n += 1
                return " ".join(words[:n]), scanned
        years = _ADJACENT_YEARS.search(text)
        if years and abs(int(years[1]) - int(years[2])) == 1:
            start = len(text[: years.start()].split())
            columns = tailed(" ".join(words[start:]))
            if columns and not re.search(r"\d", " ".join(words[start + 2 :])):
                return " ".join(words[:start]), columns
    return "", None


def led(text: str) -> list[HeaderCell] | None:
    """'과목 주기번호 2025년 2024년'처럼 이름 열과 기간 사이에 모르는 말이 있는 제목의 열.

    모르는 말은 주석 열처럼 본다. 칸이 빈 행에서 그 열의 숫자가 금액이 되지 않게 한다.
    """
    lead = lead_word(text)
    between, columns = headed(text[len(lead) :].strip()) if lead else ("", None)
    if columns is None or not between or re.search(r"\d", between) or len(between.split()) > 3:
        return None
    code = "code" if CODE_COLUMN.fullmatch(compact(between)) else ""
    return [HeaderCell(kind="word", holds="label"), HeaderCell(kind="note", holds=code), *columns]


def tailed(text: str) -> list[HeaderCell] | None:
    """'과목 2025년 2024년 업종평균'처럼 연도 뒤에 모르는 말이 붙은 줄의 열.

    모르는 말은 한 열로 적어 둔다. 그 아래 행은 증감을 계산해 맞는 것만 읽는다.
    """
    words = text.split()
    for n in range(len(words) - 1, 1, -1) if len(words) <= 24 else ():
        if looks_like_period(" ".join(words[n:])):
            return None  # 못 읽은 말에 기간이 있으면 열의 수를 모른다
        scanned = scan_header(" ".join(words[:n]))
        if scanned and sum(1 for c in scanned if c.period and not c.period.undated) > 1:
            return [*scanned, HeaderCell(kind="skip", holds="unknown")]
    return None


def newest_column(periods: Sequence[Period]) -> int:
    """가장 최근 기간의 순서. 표기가 섞여 견줄 수 없으면 첫 열로 본다."""
    for name, sign in (("year", 1), ("term", 1), ("relative", -1)):
        values = [getattr(p, name) for p in periods]
        if None not in values:
            return max(range(len(values)), key=lambda n: sign * values[n])
    return 0


def is_undated(cells: Sequence[HeaderCell]) -> bool:
    """기간 열이 모두 '9개월', '상반기'처럼 해 없이 적혔는가."""
    periods = [c.period for c in cells if c.period]
    return bool(periods) and all(p.undated and not p.only_basis for p in periods)


def overlaid(column: HeaderCell, below: Period, *, closing: bool) -> HeaderCell:
    """해가 적힌 열에 아랫줄의 결산월이나 반기·분기 표시를 더한다. 해는 그대로 둔다."""
    if column.period is None:
        return column
    month = re.fullmatch(r"(\d{1,2})월", below.note)
    if month and closing:
        below = below.model_copy(update={"month": int(month[1]), "note": ""})
    marks = {
        "month": column.period.month or below.month,
        "note": " ".join(dict.fromkeys(x for x in (column.period.note, below.note) if x)),
        "basis": column.period.basis or below.basis,
    }
    return HeaderCell(period=column.period.model_copy(update=marks))


_STATE = re.compile(
    r"(?P<done>실적치?|결산|확정치?)|(?:추정|예상|전망|계획|예산|목표|잠정)치?|가결산|가마감"
)
_QUARTERS = re.compile(
    r"(?P<head>.*?(?<!\d)1\s*(?:분기|Q)\s+2\s*(?:분기|Q)\s+3\s*(?:분기|Q)\s+4\s*(?:분기|Q))\s+"
    r"(?:(?P<year>20\d{2})\s*년?도?)?\s*(?P<whole>연간|합계|누계|계)?",
    re.IGNORECASE,
)


def state_marks(text: str) -> list[str]:
    """'(실적) (실적) (추정)' 줄에서 해마다의 표시. 결산한 해는 빈 글, 그런 줄이 아니면 빈 목록."""
    words = re.sub(r"[()\[\]]", " ", text).split()
    words = words[1:] if words and is_lead_word(words[0]) else words
    found = [_STATE.fullmatch(w) for w in words]
    if len(words) < 2 or not all(found):
        return []
    return ["" if m and m["done"] else w for m, w in zip(found, words, strict=True)]


def with_states(cells: Sequence[HeaderCell], states: Sequence[str]) -> list[HeaderCell]:
    """해마다의 '실적', '추정'을 기간 열에 더한 제목. 수가 다르면 그대로 준다."""
    if len(states) != sum(1 for c in cells if c.period):
        return list(cells)
    marks = iter(states)
    return [overlaid(c, Period(note=next(marks)), closing=False) if c.period else c for c in cells]


def quarters_and_year(text: str, known: int | None) -> list[HeaderCell]:
    """'구분 1분기 2분기 3분기 4분기 연간'의 다섯 열. 그런 줄이 아니면 빈 목록.

    known은 윗줄에 적힌 해다. 어느 해인지 모르면 끝 열은 금액으로 쓰지 않는다.
    """
    m = _QUARTERS.fullmatch(strip_unit(text).strip())
    quarters = [c for c in scan_header(m["head"]) or [] if c.kind != "word"] if m else []
    if not m or not (m["year"] or m["whole"]) or len(quarters) != 4:
        return []
    year = int(m["year"]) if m["year"] else known
    if any(c.period is None or c.period.year for c in quarters):
        return []
    dated = [
        HeaderCell(period=c.period.model_copy(update={"year": year})) for c in quarters if c.period
    ]
    whole = HeaderCell(kind="skip", holds="sum") if year is None else None
    return [*dated, whole or HeaderCell(period=Period(year=year))]


def marked_columns(words: Sequence[str], period: Period) -> list[HeaderCell]:
    """한 해 아래에 다시 나뉜 열들. '당사 | 업종평균', '상반기 | 하반기 | 합계', '금액 | 구성비'.

    회사 전체의 한 해 금액인 열만 그 해의 이름을 갖고, 뜻을 모르는 열은 그 말을 표시로 남긴다.
    """
    return [_marked(HeaderCell(period=period), w) for w in words]


def is_whole_column(word: str) -> bool:
    """'당사', '합계', '연간'처럼 회사 전체의 한 해 금액을 적는 열의 이름인가."""
    return _WHOLE_COLUMN.fullmatch(compact(word)) is not None


def _marked(column: HeaderCell, word: str) -> HeaderCell:
    text = strip_unit(word)
    bare = compact(text).strip("()[]")
    scanned = scan_header(text)
    if not bare or _WHOLE_COLUMN.fullmatch(bare) or scanned == []:
        return column
    if scanned and len(scanned) == 1:
        (c,) = scanned
        if c.period is None:
            return column if c.kind == "word" else c
        if c.period.only_basis:
            return noted(column, c)
        return overlaid(column, c.period, closing=False) if c.period.undated else column
    if _RATE_COLUMN.fullmatch(bare):
        return HeaderCell(kind="skip", holds="rate")
    if column.period is None or column.period.note == bare:
        return column
    return noted(column, HeaderCell(period=Period(note=bare[:12])))


def openings(cells: Cells) -> Cells:
    """말일로 적은 열 사이의 '2024.01.01'은 그해 결산이 아니라 기초 잔액이다.

    모든 열이 1일이면 엑셀이 '2025년'이나 '2025년 12월'을 날짜로 저장한 것이라 그대로 둔다.
    """
    dated = [c.period for _, c in cells if c.period and c.period.month and not c.period.note]
    mixed = any(p.first_day for p in dated) and not all(p.first_day for p in dated)

    def plain(p: Period) -> Period:
        note = "기초" if mixed and p.first_day and not p.note else p.note
        return p.model_copy(update={"note": note, "first_day": False})

    out = tuple((n, HeaderCell(period=plain(c.period)) if c.period else c) for n, c in cells)
    if not any(p.year and p.month is None and not p.note for _, c in out if (p := c.period)):
        return out
    return tuple((n, _part_month(c)) for n, c in out)


def _part_month(column: HeaderCell) -> HeaderCell:
    """'2023년 | 2024년 | 2025년 9월'의 끝 열은 그해의 결산이 아니라 9월까지의 값이다."""
    p = column.period
    if p is None or p.note or p.year is None or p.month in (None, 12):
        return column
    return HeaderCell(period=p.model_copy(update={"month": None, "note": f"{p.month}월"}))


def with_years(cells: Cells, above: Cells) -> Cells:
    """연도 제목 아래 같은 열에 '당기 | 전기'가 다시 나오면 그 연도를 쓴다."""
    old = {n: c.period for n, c in above if c.period}
    new = {n: c.period for n, c in cells if c.period}
    dates: dict[int, dict[str, int | None]] = {}
    current = False  # '전기 | 전전기'만 있으면 위 제목과 다른 해다
    newest = set()  # 같은 열을 견주어 정한 당기의 해. 하나로 모여야 믿는다
    for n, p in new.items():
        o = old.get(n)
        if o is None or not o.year or o.note or p.note or p.year or p.term or p.relative is None:
            return cells
        newest.add(o.year + p.relative)
        current = current or p.relative == 0
        dates[n] = {"year": o.year, "month": o.month}
    if len(new) < 2 or len(new) != len(old) or len(newest) != 1 or not current:
        return cells
    return tuple(
        (n, HeaderCell(period=c.period.model_copy(update=dates[n])) if c.period else c)
        for n, c in cells
    )


def noted(column: HeaderCell, other: HeaderCell) -> HeaderCell:
    """other에 적힌 반기·분기와 연결·별도 표시를 column의 기간에 옮긴다."""
    if column.period is None or other.period is None:
        return column
    own, more = column.period, other.period
    marks = {"note": own.note or more.note, "basis": own.basis or more.basis}
    return HeaderCell(period=own.model_copy(update=marks))


def closed(column: HeaderCell, date: Period, unread: bool) -> HeaderCell:
    """기간 열에 결산일 행에 적힌 해와 월을 채운다."""
    p = column.period
    if p is None or (p.year is None and not unread):
        return column  # 이미 '당기'로 읽은 금액이 있으면 이름을 바꾸지 않는다
    dates = {"year": p.year or date.year, "month": p.month or date.month}
    return HeaderCell(period=p.model_copy(update=dates))


def dated(column: HeaderCell, dates: Sequence[Period]) -> HeaderCell:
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


def is_split_after(scanned: Sequence[HeaderCell]) -> bool:
    """'(2025년) (2024년) 금액 비율'처럼 연도 뒤에 증감의 두 열이 적힌 줄인가."""
    last = max(n for n, c in enumerate(scanned) if c.period)
    after = [c for c in scanned[last + 1 :] if c.holds != "text"]
    return [c.holds for c in after] == ["", "rate"]


def beside(column: HeaderCell, above: HeaderCell) -> HeaderCell:
    """윗줄에 적힌 표시를 잇는다. 윗줄의 해가 다르면 다른 표의 글이다."""
    old, new = above.period, column.period
    other = old and new and old.year and new.year and old.year != new.year
    return column if other else noted(column, above)
