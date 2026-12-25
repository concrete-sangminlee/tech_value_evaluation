"""재무제표 기간 제목 읽기와 결산 기간 판정.

제목 표기는 회사마다 다르다: '2025', '2025년도', '2025.12.31', '제 10(당) 기', '당기', '2025(A)'.
표기를 연도·월·기수로 풀어 같은 기간을 같은 이름으로 부른다. 반기·분기나 추정 열은 이름에
표시해 두고 직전 연도 값으로 쓰지 않는다.
"""

from __future__ import annotations

import calendar
import datetime as dt
import re
from collections.abc import Callable, Iterable, Mapping, Sequence

from pydantic import BaseModel, ConfigDict

from ..evidence.verify import compact, normalize
from .spelling import title_texts as spelled

_RELATIVE = ("당기", "전기", "전전기")
_RELATIVE_WORDS = {
    "당": 0,
    "당해": 0,
    "금": 0,
    "최근": 0,
    "전": 1,
    "직전": 1,
    "전전": 2,
    "직전전": 2,
}


class Period(BaseModel):
    """제목 한 칸이 가리키는 기간. 적힌 것만 채운다."""

    model_config = ConfigDict(frozen=True)

    year: int | None = None
    month: int | None = None
    term: int | None = None  # 제N기
    relative: int | None = None  # 0 당기, 1 전기, 2 전전기
    note: str = ""  # 반기·분기·추정처럼 한 해 전체의 실적이 아니라는 표시
    basis: str = ""  # 연결, 별도, 개별
    first_day: bool = False  # 매월 1일로 적힌 날짜. 말일과 함께 있으면 기초 잔액이다
    column: str = ""  # 기간을 알 수 없는 열의 이름 ('열1')

    @property
    def only_basis(self) -> bool:
        """'연결', '별도'만 적혀 어느 해인지 모르는 칸."""
        return bool(self.basis) and self == Period(basis=self.basis)

    @property
    def undated(self) -> bool:
        """'상반기', '9개월'처럼 해도 기수도 적히지 않은 칸."""
        return self.year is None and self.term is None and self.relative is None and not self.column


class HeaderCell(BaseModel):
    """표 제목 행의 한 열. period가 없으면 금액을 읽지 않는 열이다."""

    model_config = ConfigDict(frozen=True)

    period: Period | None = None
    kind: str = "period"  # period, note(주석), skip(증감·구성비), word(과목·금액)
    # skip 열: rate(비율), sum(평균·합계), text(비고), unknown(뜻을 모르는 말), 빈 글(증감)
    # word 열: label(과목·구분), total(합계). note 열: code(계정 코드)
    holds: str = ""
    change: bool = False  # 두 해의 증감을 적는 열. 금액으로 다시 계산해 맞는지 본다
    versus: bool = False  # '전년대비', 'YoY': 증감액일 수도 증감률일 수도 있다


_MONTH = r"(?:0?[1-9]|1[0-2])(?!\d)(?!\s*(?:분기|개월|개년|Q))"
_DAY = r"(?:0?[1-9]|[12]\d|3[01])(?!\d)"
_MONTH_NAMES = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]


def _date(prefix: str) -> str:
    return (
        rf"(?:[FC]Y\s*)?(?P<{prefix}y>(?:19|20)\d{{2}})(?![\d,])"
        rf"(?:\s*(?:년도|년|Y(?![A-Za-z])|[./\-])(?:\s*(?P<{prefix}m>{_MONTH})\s*(?:월|[./\-])?"
        rf"(?:\s*(?P<{prefix}d>{_DAY})\s*일?\.?)?)?)?"
    )


def _spaced(*words: str) -> str:
    """'증 감 률'처럼 글자를 띄어 쓴 말도 찾는 정규식."""
    return "|".join(r"\s*".join(w) for w in words)


_DAY_WRITTEN = re.compile(_date("x"))
# '25.12.31'. 절 번호 '2.1.1'과 섞이지 않게 두 자리 연도의 범위를 좁힌다
_SHORT_DATE = rf"(?<![\d.])'?(?P<ty>1[5-9]|[2-4]\d)[./\-](?P<tm>{_MONTH})[./\-](?P<td>{_DAY})\.?"
_SHORT_WRITTEN = re.compile(_SHORT_DATE)
_VERSUS = (
    r"전\s*[기년]도?\s*(?:동\s*[기월]\s*)?(?:대비|비(?![가-힣]))"
    r"|직전\s*(?:연도|년도|년|기)\s*대비|대비|(?:YoY|QoQ)(?![A-Za-z])"
)
_CHANGE_RATE = (
    _spaced("증감률", "증감율", "증가율", "증가률", "성장률", "성장율", "신장률")
    + "|"
    + _spaced("변동률", "변동율")
    + r"|증감비율|차이율|CAGR|(?:\d\s*개년\s*)?(?:연\s*)?평균\s*(?:성장률|증가율|증감률)"
)
_CHANGE_AMOUNT = _spaced(
    "증감금액", "증감액", "증가액", "변동액", "증감추이", "증감", "차이", "차액"
)
_AVERAGE = r"(?:\d\s*개년\s*)?(?:연\s*)?평균"
# '증감률(%)'의 '(%)'는 따로 있는 열이 아니다. '증감액 %'는 두 열이다
_RATE_UNIT = re.compile(
    rf"({_VERSUS}|{_CHANGE_RATE}|{_CHANGE_AMOUNT}|구성비율?|비율|비중|{_AVERAGE})"
    r"\s*[(\[]\s*(?:단위\s*:?\s*)?%p?\s*[)\]]",
    re.IGNORECASE,
)
_CHANGE_UNITS = re.compile(rf"(?:{_VERSUS}|{_CHANGE_AMOUNT})", re.IGNORECASE)
_VERSUS_AFTER = re.compile(
    rf"({_CHANGE_RATE}|{_CHANGE_AMOUNT})\s*[(\[]\s*(?:{_VERSUS})\s*[)\]]", re.IGNORECASE
)
# PDF 글줄의 '당기 전기 대비(%)'는 '당기'와 '전기 대비'가 아니라 '당기, 전기, 대비' 세 열이다
_TWO_THEN_VERSUS = re.compile(
    r"^((?:(?!전\s*[기년]).)*당\s*(?:기말?|해|년도?)\s+전\s*[기년]도?)\s+(?=대비|비\s)"
)
# 계산식을 적으려고 붙인 표시: '2025년 ①', '증감률 (B/A)', '증감 ((A-B)/B)'
_FORMULA = re.compile(
    r"\(\s*\(?\s*[A-Da-d]?\s*[-−/÷]\s*[A-Da-d]?\s*\)?(?:\s*[-−/÷]\s*[A-Da-d1]?)?\s*\)"
    r"(?:\s*[/÷]\s*[A-Da-d]?(?![A-Za-z]))?"
)
_MARKED_YEAR = re.compile(r"(?<!\d)((?:19|20)\d{2})[^\d()]{0,8}\(\s*([AB])\s*\)")
_MARK = re.compile(r"\(\s*[A-Da-d]\s*\)")
_TOKENS = re.compile(
    rf"(?P<range>{_date('a')}\s*(?:~|∼|〜|-|부터)\s*{_date('b')}\s*(?:까지)?)"
    # '2025년 1월 1일부터 12월 31일까지', '2025년 1~9월'
    rf"|(?P<short>(?P<sy>(?:19|20)\d{{2}})\s*(?:년|[./\-])\s*(?P<sm>{_MONTH})\s*"
    rf"(?:(?:월|[./\-])\s*(?:{_DAY}\s*일?\.?)?)?\s*(?:~|∼|〜|-|부터)\s*"
    rf"(?P<em>{_MONTH})\s*(?:월(?:\s*{_DAY}\s*일)?|[./\-]\s*{_DAY})\.?\s*(?:까지)?)"
    # '2025.1~12'
    rf"|(?P<months>(?P<ny>(?:19|20)\d{{2}})\s*(?:년|[./])\s*(?P<n1>{_MONTH})\s*[~∼〜]\s*"
    rf"(?P<n2>{_MONTH})(?!\s*[./월]))"
    rf"|(?P<date>{_date('c')})"
    r"|(?P<ymd>(?<!\d)20\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])(?!\d))"
    # '25.3Q', '3Q25', 'Q3 25', '1H25'
    r"|(?<![\d.])'?(?P<by2>[1-4]\d)[.\s]?(?P<bq>[1-4])\s?Q"
    r"|(?P<aq>[1-4])Q'?(?P<ay2>[1-4]\d)(?!\d)"
    r"|Q\s?(?P<qa>[1-4])\s*'?(?:20)?(?P<qa2>[1-4]\d)(?!\d)"
    r"|(?P<half>[12])H'?(?:20)?(?P<hy2>[1-4]\d)(?!\d)"
    # "'25년", '25년', 'FY25'. "'25"만으로는 연도인지 알 수 없다
    rf"|(?P<ymd2>{_SHORT_DATE})|(?<!\d)'(?P<qy>\d{{2}})[./](?P<qm>{_MONTH})"
    r"|(?<!\d)(?:[FC]Y\s*'?(?P<fy>\d{2})(?!\d)|'?(?P<yy>[1-4]\d)\s*년도?)"
    rf"(?:\s*(?P<yym>{_MONTH})\s*월(?:\s*{_DAY}\s*일)?)?"
    rf"|(?P<mon>{'|'.join(_MONTH_NAMES)})(?:[-']|[-\s]\s*(?=20))(?P<mony>(?:20)?\d{{2}})(?!\d)"
    rf"|(?P<versus>{_VERSUS})|(?P<rate>{_CHANGE_RATE})|(?P<amount>{_CHANGE_AMOUNT})"
    # '12월말', '12월 31일'
    rf"|(?P<closing>{_MONTH})\s*월\s*(?:말|(?:2[89]|3[01])\s*일)"
    r"|제\s*(?P<term>\d{1,3})\s*(?:당|전전|전)?\s*기(?:말)?"
    r"|(?P<part_rel>당|전)\s*(?P<part>반기|\d?\s*분기)(?:말)?"
    r"|(?P<rel>직전전|직전|전전|당해|당|전|금|최근)\s*(?:기말?|연도|년도|년)(?P<same>\s*동기)?"
    r"|(?P<now>올해|작년)"
    # 해 없이 적힌 기간: '1~9월', '1.1~9.30', '1~3분기', '~9월'
    rf"|(?P<spare>(?<![\d.])(?P<s1>{_MONTH})\s*(?:월(?:\s*{_DAY}\s*일)?|[./]\s*{_DAY}\.?)?\s*[~∼〜\-]\s*"
    rf"(?P<s2>{_MONTH})\s*(?:월(?:\s*{_DAY}\s*일|\s*말)?|[./]\s*{_DAY}\.?)(?:\s*까지)?)"
    r"|(?P<quarters>1\s*[~∼〜\-]\s*(?P<lastq>[1-4])\s*(?:분기|Q))"
    r"|(?P<interim>[상하]?반기|[1-4]?\s*분기|[1-4]\s*Q|\d{1,2}\s*개월|누적|누계|YTD|\d{1,2}\s*월)"
    r"|(?P<forecast>(?:추정|예상|계획|전망|예산|목표|잠정)치?|가결산|가마감|가집계|미확정|재작성|기초|Forecast|Fcst|Target|Budget|F\s?/\s?C"
    r"|[EFP](?![A-Za-z]))"
    r"|(?P<plain>기말|말|현재|실적치?|결산|확정치?|사업연도|회계연도|A(?![A-Za-z])|연간|기준|까지"
    r"|(?:감사|검토)(?:\s*받은|\s*받지\s*(?:않|아니)[은음한]?|[전후])?|미(?:감사|검토)"
    r"|K-?(?:IFRS|GAAP)|IFRS|Current|Prior|\*+|주\s*\d{1,2}(?!\d))"
    r"|(?P<basis>연결|별도|개별)"
    r"|(?P<note>(?:비고\s*)?(?:(?:관련|참고)\s*)?주\s*[석기](?:\s*(?:번호|사항|No\.?))?|주(?![가-힣])"
    r"|참조|Notes?(?![A-Za-z]))"
    rf"|(?P<average>{_AVERAGE})|(?P<share>구성비율?|비율|비중|%)|(?P<remark>비\s*고)"
    r"|(?P<word>계\s*정\s*과\s*목|과\s*목|구\s*분|계\s*정(?:\s*명)?|항\s*목|내\s*역|단\s*위|금\s*액|세\s*부|합\s*계|소\s*계"
    r"|원(?![가-힣])|천원|백만원|억원)"
    r"|(?P<gap>[\s/·:,|~]+)",
    re.IGNORECASE,
)
_BRACKETS = str.maketrans("()[]〔〕<>", "        ")
_PERIOD_HINT = re.compile(
    r"(?<!\d)(?:19|20)\d{2}(?![\d,])|제\s*\d+.{0,4}기|\d{2}년|[FC]Y\s*'?\d{2}|당기|전기|금기"
    rf"|{_SHORT_DATE}|'\d{{2}}[./]{_MONTH}"
    r"|(?<!\d)20\d{2}[01]\d[0-3]\d(?!\d)"
)
_WRITTEN_YEAR = re.compile(r"(?<!\d)((?:19|20)\d{2})\s*(?:년도|년)")
_LEAD_WORDS = {"과목", "계정과목", "구분", "계정", "계정명", "항목", "내역", "주석"}
_SPACED_LEAD = re.compile(
    r"(?:계\s*정\s*과\s*목|과\s*목|구\s*분|항\s*목|내\s*역|계\s*정(?:\s*명)?|주\s*석)(?=\s|$)"
)


def title_texts(cells: Sequence[str]) -> list[str]:
    """제목 행의 칸들을 읽기 쉬운 표기로 고치고, 계산식을 적으려고 붙인 '(A)', '(A-B)'를 뺀 글."""
    texts = spelled(cells)
    found = {m[2]: int(m[1]) for m in _MARKED_YEAR.finditer(" ".join(texts))}
    # '당기(A) | 전기(B) | 증감(A-B)'. 증감 열이 없으면 B가 지난해일 때만 예산(Budget)이 아니다
    if any(_FORMULA.search(t) for t in texts) or found.get("A", 0) > found.get("B", 9999):
        texts = [_MARK.sub(" ", _FORMULA.sub(" ", t)).strip() for t in texts]
    return texts


def _one_column(text: str) -> str:
    """'증감률(전년대비)', '전년대비(%)'처럼 괄호로 덧붙인 말을 한 열의 이름으로 줄인다."""

    def rate(m: re.Match[str]) -> str:
        if not _CHANGE_UNITS.fullmatch(m[1]):
            return f"{m[1]} "
        return "증감률 " if m[1].replace(" ", "").startswith(("증", "변")) else f"{m[1]} 증감률 "

    text = re.sub(r"%\s*증\s*감(?!\s*[가-힣])", "증감률", text)  # '% 증감'
    return _RATE_UNIT.sub(rate, _VERSUS_AFTER.sub(r"\1 ", text))


def scan_header(text: str) -> list[HeaderCell] | None:
    """제목 문구를 열 단위로 푼다. 기간·제목 낱말이 아닌 글이 섞여 있으면 None."""
    s = _one_column(normalize(text)).translate(_BRACKETS)
    s = _TWO_THEN_VERSUS.sub(r"\1 | ", re.sub(r"(\d)\s00:00:00", r"\1", s))
    out: list[HeaderCell] = []
    now: dict[str, int | str] = {}
    basis_first = False  # '연결 2025년 별도 2024년'처럼 해보다 먼저 적는다
    versus = False  # 바로 앞이 '전년대비'다. 뒤의 '증감률'과 합쳐 한 열이다

    def flush() -> None:
        if now:
            out.append(HeaderCell(period=Period.model_validate(now)))
            now.clear()

    def put(values: dict[str, int | str]) -> None:
        # 이미 적힌 항목이 다시 나오면 다음 열이 시작된 것이다
        if any(k in now for k in values):
            flush()
        now.update(values)

    def span(dates: Mapping[str, str | None]) -> None:
        values = _range(dates)
        if "note" in now and "year" not in now:
            values.pop("note", None)  # '제 10 기 3분기 2025년 1월 1일부터 9월 30일까지'
        put(values)

    pos = 0
    while pos < len(s):
        m = _TOKENS.match(s, pos)
        if m is None or m.end() == pos:
            return None
        pos = m.end()
        g = m.groupdict()
        if g["gap"]:
            continue
        joined, versus = versus, bool(g["versus"])
        if g["range"]:
            span(g)
        elif g["short"]:
            span({"ay": g["sy"], "am": g["sm"], "by": g["sy"], "bm": g["em"]})
        elif g["months"]:
            span({"ay": g["ny"], "am": g["n1"], "by": g["ny"], "bm": g["n2"]})
        elif g["ymd2"]:
            first = {"first_day": True} if int(g["td"]) == 1 else {}
            put({"year": 2000 + int(g["ty"]), "month": int(g["tm"]), **first})
        elif g["qy"]:
            put({"year": 2000 + int(g["qy"]), "month": int(g["qm"])})
        elif quarter := g["bq"] or g["aq"] or g["qa"]:
            put({"year": 2000 + int(g["by2"] or g["ay2"] or g["qa2"]), "note": f"{quarter}Q"})
        elif g["half"]:
            half = "상반기" if g["half"] == "1" else "하반기"
            put({"year": 2000 + int(g["hy2"]), "note": half})
        elif g["closing"]:
            put({"month": int(g["closing"])})
        elif g["date"]:
            first = {"first_day": True} if g["cd"] and int(g["cd"]) == 1 else {}
            put({"year": int(g["cy"]), **({"month": int(g["cm"])} if g["cm"] else {}), **first})
        elif g["ymd"]:
            put({"year": int(g["ymd"][:4]), "month": int(g["ymd"][4:6])})
        elif g["fy"] or g["yy"]:
            month = {"month": int(g["yym"])} if g["yym"] else {}
            put({"year": 2000 + int(g["fy"] or g["yy"]), **month})
        elif g["mon"]:
            month_no = _MONTH_NAMES.index(g["mon"].lower()) + 1
            put({"year": 2000 + int(g["mony"][-2:]), "month": month_no})
        elif g["term"]:
            put({"term": int(g["term"])})
        elif g["part"]:
            relative = 0 if g["part_rel"] == "당" else 1
            put({"relative": relative, "note": compact(g["part"])})
        elif g["rel"]:
            put({"relative": _RELATIVE_WORDS[g["rel"]], **({"note": "동기"} if g["same"] else {})})
        elif g["now"]:
            put({"relative": 0 if g["now"] == "올해" else 1})
        elif g["spare"] or g["quarters"]:
            months = int(g["lastq"]) * 3 if g["quarters"] else int(g["s2"]) - int(g["s1"]) + 1
            if months == 12:
                now.setdefault("month", 12)
            else:
                put({"note": f"{months}개월" if months > 0 else compact(g["spare"])})
        elif g["interim"] or g["forecast"]:
            note = compact(g["interim"] or g["forecast"])
            if note == "12개월":
                continue  # 한 해 전체다
            if "note" in now and note.endswith(("누적", "누계", "개월")):
                now["note"] = f"{now['note']} {note}"  # '3분기 누적'은 한 열이다
            else:
                put({"note": note})
        elif g["basis"]:
            if now.get("basis") == g["basis"]:
                continue  # '(연결) 2025년(연결)'은 한 열이다
            split = "basis" in now and not basis_first and "note" not in now
            # '2025년 연결 별도'에서 해가 한 번만 적힌 '별도' 열에도 앞 열의 해를 준다
            shared = {k: v for k, v in now.items() if k != "basis"} if split else {}
            basis_first = basis_first or not (now or any(c.period for c in out))
            put({"basis": g["basis"], **shared})
        elif g["note"] or g["word"]:
            flush()
            word = compact(g["word"] or "")
            holds = "label" if is_lead_word(word) else "total" if word == "합계" else ""
            out.append(HeaderCell(kind="note" if g["note"] else "word", holds=holds))
        elif g["versus"] or g["rate"] or g["amount"]:
            flush()
            if joined and not g["versus"]:
                out.pop()
            holds, alone = "rate" if g["rate"] else "", bool(g["versus"])
            out.append(HeaderCell(kind="skip", holds=holds, change=True, versus=alone))
        elif g["share"]:
            flush()  # '증감 비율', '증감액 %'의 비율은 증감률이다
            change = bool(out) and out[-1].change and not out[-1].holds
            out.append(HeaderCell(kind="skip", holds="rate", change=change))
        elif g["average"] or g["remark"]:
            flush()
            out.append(HeaderCell(kind="skip", holds="sum" if g["average"] else "text"))
    flush()
    return out


def is_out_of_order(cells: Iterable[HeaderCell]) -> bool:
    """'2024년 추정 2025년'처럼 추정한 해보다 뒤의 해에 표시가 없는가. 어느 열이 추정인지 모른다."""
    periods = [c.period for c in cells if c.period and c.period.year]
    ahead = [
        p.year or 0 for p in periods if re.match(r"추정|예상|전망|Forecast|Fcst|F/C|[EF]$", p.note)
    ]
    return any((p.year or 0) > min(ahead) for p in periods if not p.note) if ahead else False


def has_event_date(text: str) -> bool:
    """'2026.03.27'처럼 월초도 월말도 아닌 날짜가 있는가. 결산일이 아니라 총회일·등록일이다."""
    s = normalize(text)
    dates = [(m["xy"], m["xm"], m["xd"]) for m in _DAY_WRITTEN.finditer(s) if m["xd"]]
    dates += [(f"20{m['ty']}", m["tm"], m["td"]) for m in _SHORT_WRITTEN.finditer(s)]
    return any(
        int(day) not in (1, calendar.monthrange(int(year), int(month))[1])
        for year, month, day in dates
    )


def _range(g: Mapping[str, str | None]) -> dict[str, int | str]:
    """'2025.1.1 ~ 2025.12.31' → 끝나는 해와 월. 한 해가 안 되면 개월 수를 표시한다."""
    values: dict[str, int | str] = {"year": int(g["by"] or 0)}
    if g["am"] and g["bm"]:
        months = (int(g["by"] or 0) - int(g["ay"] or 0)) * 12 + int(g["bm"]) - int(g["am"]) + 1
        values["month"] = int(g["bm"])
        if months < 1:
            values["note"] = f"{g['am']}월~{g['bm']}월"
        elif months != 12:
            values["note"] = f"{months}개월"
    elif g["ay"] != g["by"]:
        values["note"] = f"{g['ay']}~{g['by']}"
    return values


def one_period(text: str) -> Period | None:
    """기간 하나만 적힌 문구면 그 기간."""
    cells = [c for c in scan_header(text) or [] if c.kind != "word"]
    period = cells[0].period if len(cells) == 1 else None
    return None if period is None or period.only_basis else period


def without_years(p: Period) -> Period:
    """'손익계산서(2024~2025)'의 범위는 한 해의 일부가 아니라 열의 해를 묶은 말이다."""
    months = re.fullmatch(r"(\d+)개월", p.note)
    ranged = re.fullmatch(r"\d{4}~\d{4}", p.note) or (months and int(months[1]) % 12 == 0)
    return p.model_copy(update={"note": ""}) if ranged else p


def loose_period(text: str) -> Period | None:
    """'2025년 실적치'처럼 연도 하나에 모르는 말이 붙은 칸. 그 말을 표시로 남긴다.

    무엇을 뜻하는지 모르므로 한 해 전체의 값으로 스스로 고르지는 않는다.
    """
    s = normalize(text)
    years = _WRITTEN_YEAR.findall(s)
    rest = compact(_WRITTEN_YEAR.sub("", s)).strip("()[]")
    return Period(year=int(years[0]), note=rest) if len(years) == 1 and 0 < len(rest) <= 8 else None


def looks_like_period(text: str) -> bool:
    """풀지는 못했지만 기간을 적은 것으로 보이는 문구."""
    return _PERIOD_HINT.search(normalize(text)) is not None


def is_lead_word(text: str) -> bool:
    return compact(text) in _LEAD_WORDS


def lead_word(text: str) -> str:
    """제목 줄 첫머리의 '과목', '과 목', '구 분'. 없으면 빈 글."""
    m = _SPACED_LEAD.match(text)
    return m[0] if m else ""


def closing_month(periods: Iterable[Period]) -> int | None:
    """결산월. 날짜의 월이 서로 다르면 가장 오래된 열을 결산으로 본다(중간 결산은 최근에만 있다).

    12월이 섞여 있는데 가장 오래된 열이 아니거나, 가장 오래된 해에 여러 달이 있으면 어느 쪽이
    결산인지 알 수 없으므로 0.
    """
    dates = {(p.year, p.month) for p in periods if p.year and p.month and not p.note}
    if not dates:
        return None
    months = {m for _, m in dates if m}
    if len(months) == 1:
        return months.pop()
    year, month = min((y, m) for y, m in dates if y and m)
    if (month != 12 and 12 in months) or sum(1 for y, _ in dates if y == year) > 1:
        return 0
    return month


def is_full_year(p: Period, closing: int | None) -> bool:
    return not p.note and (p.month is None or p.month == closing) and not _is_ahead(p)


def _is_ahead(p: Period) -> bool:
    """아직 끝나지 않은 해인가. 추정이라고 적지 않은 앞날의 값을 결산으로 쓰지 않는다."""
    today = dt.date.today()
    return p.year is not None and (p.year, p.month or 0) > (today.year, today.month)


def period_namer(periods: Iterable[Period]) -> Callable[[Period], str]:
    """함께 놓인 기간들의 이름을 붙이는 함수. 연결·별도는 둘 다 있을 때만 이름에 쓴다."""
    every = list(periods)
    closing = closing_month(every)
    split = len({p.basis for p in every if p.basis}) > 1
    return lambda p: period_name(p, closing, with_basis=split)


def period_name(p: Period, closing: int | None, *, with_basis: bool = False) -> str:
    if p.column:
        return p.column
    if p.year is not None:
        base = str(p.year)
        if p.month is not None and not p.note and p.month != closing:
            base = f"{p.year}.{p.month:02d}"
    elif p.term is not None:
        base = f"제{p.term}기"
    else:
        base = _RELATIVE[p.relative] if p.relative is not None else ""
        if not base and p.month and not p.note:
            base = f"{p.month}월"
    return " ".join(x for x in (base, p.basis if with_basis or not base else "", p.note) if x)


def latest_full_year(names: Sequence[str], columns: dict[str, Period]) -> str | None:
    """가장 최근 결산 기간의 이름. 정할 수 없으면 None.

    같은 해의 열이 연결과 별도로 나뉘어 있으면 어느 쪽을 쓸지 평가자가 정한다.
    """

    def newest(found: list[tuple[int, str]]) -> str | None:
        top = [n for rank, n in found if rank == max(found)[0]]
        return top[0] if len(top) == 1 else None

    closing = closing_month(columns.values())
    full = [(n, columns[n]) for n in names if is_full_year(columns[n], closing)]
    dated = [(p.year, n) for n, p in full if p.year is not None]
    if dated:
        return newest(dated)
    terms = [(p.term, n) for n, p in full if p.term is not None]
    if terms:
        return newest(terms)
    relative = [(-p.relative, n) for n, p in full if p.relative is not None]
    if relative:
        return newest(relative)
    return full[0][0] if len(full) == 1 else None


def listed(names: Sequence[str], columns: dict[str, Period]) -> str:
    """사람이 고를 기간의 이름. 표 번호로만 부르는 열은 되도록 뺀다."""
    dated = [n for n in names if n in columns and columns[n].year] or list(names)
    closing = closing_month(columns.values())
    whole = [n for n in dated if closing != 0 and is_full_year(columns[n], closing)]
    dated = whole or dated  # 분기 열보다 한 해 전체의 열을 고르게 한다
    more = f" 외 {len(dated) - _LISTED}개" if len(dated) > _LISTED else ""
    return ", ".join(dated[:_LISTED]) + more


_LISTED = 12


def period_warnings(names: Sequence[str], columns: dict[str, Period]) -> list[str]:
    out: list[str] = []
    closing = closing_month(columns.values())
    if closing == 0:
        out.append(
            "기간 열의 월이 서로 달라 어느 달이 결산월인지 정할 수 없습니다. "
            "결산 기간을 확인해 직접 지정하세요"
        )
    elif closing not in (None, 12):
        out.append(
            f"결산월을 {closing}월로 보았습니다. 반기·분기 자료라면 한 해 전체의 값이 아니므로 "
            "연간 재무제표를 쓰세요"
        )
    partial = [n for n in names if closing != 0 and not is_full_year(columns[n], closing)]
    if partial:
        out.append(
            "한 해 전체의 결산값이 아닌 열이나 추정·일부·비교 대상의 열이 있습니다: "
            f"{', '.join(partial)}. "
            "직전 연도 값으로는 쓰지 않았습니다"
        )
    latest = latest_full_year(names, columns)
    if latest and columns[latest].month is None and columns[latest].year == dt.date.today().year:
        out.append(
            f"{latest}년은 아직 끝나지 않은 해일 수 있습니다. "
            "결산한 값인지 추정한 값인지 확인하세요"
        )
    if names and latest is None:
        out.append(
            f"가장 최근 결산 기간을 정하지 못했습니다. 읽은 열: {listed(names, columns)}. "
            "재무제표를 확인해 기간을 직접 지정하세요"
        )
    return out
