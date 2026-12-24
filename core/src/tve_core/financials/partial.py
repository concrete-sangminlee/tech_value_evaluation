"""제목에 적힌 달·분기·반기 찾기: '손익 현황 (2025.01~09)', '9월말 손익현황', '2025 1H 실적'.

제목의 모양을 하나하나 적어 두지 않고, 달이나 한 해의 일부를 뜻하는 말이 있는지를 본다. 열두 달을
덮는 범위와 12월(말)은 한 해 전체이므로 먼저 지운다.
"""

from __future__ import annotations

import calendar
import re

from ..evidence.verify import compact, normalize

_MONTH = r"(?:0?[1-9]|1[0-2])"
_YEAR = r"(?:(?<!\d)(?:19|20)\d{2}|(?<![\d.,])'?[1-4]\d)"
_DAY = r"(?:0?[1-9]|[12]\d|3[01])"
_UNTIL = r"(?:\s*(?:~|∼|〜|부터)\s*|\s+[\-–]\s+|(?<=월)\s*[\-–]\s*)"
_FROM = (
    rf"(?:(?P<ay>{_YEAR})\s*(?:년도?|[./\-])\s*)?(?<!\d)(?P<am>{_MONTH})(?!\d)"
    rf"\s*(?:월\s*(?:{_DAY}\s*일)?|[./\-]\s*(?:{_DAY}(?!\d)\s*[.일]?)?)?"
)
_TO = (
    rf"(?:(?P<by>{_YEAR})\s*(?:년도?|[./\-])\s*)?(?<!\d)(?P<bm>{_MONTH})(?!\d)"
    r"(?!\s*(?:분기|반기|Q|H|개|차|년|위|호|급|번|쪽|페이지))"
    rf"(?P<tail>\s*(?:월\s*(?:{_DAY}\s*일|말)?|[./\-]\s*(?:{_DAY}(?!\d)\s*[.일]?)?)?)"
)
_RANGE = re.compile(_FROM + _UNTIL + _TO)
_DASHED = re.compile(rf"(?<![\d.\-])(?P<am>{_MONTH})\s*[\-–]\s*(?P<bm>{_MONTH})\s*월")  # '1-9월'
# 한 해 전체를 뜻하는 말
_WHOLE = re.compile(
    r"12\s*개월|(?<!\d)12\s*월\s*(?:말|31\s*일)?|1\s*[~∼〜\-]\s*4\s*(?:분기|Q)|1\s*Q\s*[~∼〜\-]\s*4\s*Q"
    rf"|{_YEAR}\s*[./\-]\s*12(?!\d)(?:\s*[./\-]\s*31)?|연간|통년",
    re.IGNORECASE,
)
_POINT = re.compile(
    rf"(?:(?P<y>{_YEAR})\s*(?:년도?|[./\-])\s*)?(?<!\d)(?P<m>{_MONTH})\s*월"
    rf"(?:\s*(?P<d>{_DAY})\s*일)?"
    rf"|(?P<y2>(?<![\d.])20\d{{2}})\s*[./\-]\s*(?P<m2>{_MONTH})(?!\d)"
    rf"(?:\s*[./\-]\s*(?P<d2>{_DAY})(?!\d))?"
    rf"|(?<![\d.,])(?P<m3>{_MONTH})[./](?P<d3>2[89]|3[01])(?!\d)"
)
_PART_WORD = re.compile(
    r"월차|월간|월\s*결산|YTD|[12]\s?H(?![A-Za-z])|(?<![A-Za-z])H[12](?!\d)|(?:1st|2nd|first|second)\s*half"
    r"|(?<!\d)[1-4]\s?Q(?!\d)|(?<![A-Za-z])Q[1-4](?!\d)|interim",
    re.IGNORECASE,
)
# 결산 기간이 아니라 글을 쓰거나 일이 일어난 때를 적는 말
_HAPPENED = re.compile(
    r"작성|제출|출력|인쇄|발행|(?:보고|승인|확정|기준|등록|취득|계약|접수|발급|시행)일|설립|창립|등록|출원|취득"
    r"|체결|계약|준공|이사회|총회|인증|출시|예정|만기|납기|개정|시행|수정|접수|발급|입주|이전|착공|채용|투자\s?유치"
    r"|결산월|결산\s*(?:법인|기업|회사)|업데이트|현재\s*주주"
)
_SHORT_NAME = re.compile(r"_(2\d)(0[1-9]|1[0-2])(?!\d)")  # '재무상태표_2506'
_AS_OF = re.compile(
    r"(?:월\s*말?|\d[./]\s*\d{1,2}\.?|일)\s*(?:기준(?!일)|현재)"
)  # '9월말 기준으로 작성'
_ENDED = re.compile(r"[.。]$|[가-힣](?:다|음|임|함|됨|며|고)$")
# 기간을 뺀 글이 재무 표를 두고 한 말인지 가린다. 우리말은 이름의 끝에 온 말이 무엇인지를 정한다
_FINANCE = re.compile(
    r"실적|손익|재무|매출|결산|금액|누적|누계|시산표|잔액|계산서|명세서|대차|현금흐름|원가|비용|자산|부채|자본|이익"
    r"|경영|영업|회계|월차|월간"
)
_GENERIC = re.compile(
    r"(?:\(주\)|주식회사|유한회사)\s*[가-힣A-Za-z0-9&]+|[가-힣A-Za-z0-9&]+\s*(?:\(주\)|주식회사|유한회사)"
    r"|(?:현황|상황|상태표?|자료|정보|내역|요약|보고서?|추이|추세|비교|표|제표|기준|현재|기말|기간|당기|전기|당사|자사"
    r"|제|기|신청|대상|기업|회사|단위|연결|별도|개별|감사|주요|최근|별|말|월|년도?|분|일|부터|까지|및|의|와|과|원|천원"
    r"|백만원|억원|분기|반기)(?![가-힣])"
)
_OTHER_SPAN = re.compile(r"(?!회계|결산|대상|해당)[가-힣]{2,}\s?기간|종업원|임직원|인원|\d\s?명")
_ABOUT_AMOUNT = re.compile(r"실적|손익|재무|매출|기준|누적|누계|결산|금액")


_WRITTEN_MONTH = re.compile(rf"{_DASHED.pattern}|{_SHORT_NAME.pattern}|\d+")

_YEAR_RANGE = re.compile(r"(?<![\d.])(?:19|20)\d{2}\s*년?\s*[~∼〜\-–]\s*(?=(?:19|20)\d{2}\s*년)")


def _year(text: str | None) -> int | None:
    return None if text is None else int(text.strip("'")) % 100 + 2000


def _months(m: re.Match[str]) -> int:
    """범위가 덮는 달의 수. 해를 적지 않은 '4월~3월'은 다음 해 3월까지로 본다."""
    g = m.groupdict()
    count = int(g["bm"]) - int(g["am"]) + 1
    start, end = _year(g.get("ay")), _year(g.get("by"))
    if start and end:
        return count + (end - start) * 12
    return count if count > 0 else count + 12


def without_range(text: str) -> str:
    """'2025.1.1~2025.9.30 손익'에서 범위를 뺀 글. 시작과 끝을 두 기간으로 세지 않게 한다."""
    return _RANGE.sub(" ", normalize(text))


def without_years_range(text: str) -> str:
    """'2024~2025년 자회사 손익계산서'의 두 해는 열이 아니라 표가 덮는 범위다. 뒤의 해만 남긴다."""
    return _YEAR_RANGE.sub(" ", text)


def is_other_matter(text: str) -> bool:
    """'연구기간 2025.4~2025.12', '종업원 23명(2025년 9월)'처럼 금액의 기간이 아닌 글인가."""
    s = normalize(text)
    if _HAPPENED.search(s) and not _AS_OF.search(s):
        return True
    return bool(_OTHER_SPAN.search(s)) and not _FINANCE.search(s)


def names_amounts(text: str) -> bool:
    """기간을 뺀 글이 재무 표의 이름인가: '한빛테크 9월 손익현황'. 기간만 적힌 줄도 그렇다."""
    s = _WRITTEN_MONTH.sub(" ", _POINT.sub(" ", _PART_WORD.sub(" ", without_range(text))))
    words = re.findall(r"[가-힣]+", _GENERIC.sub(" ", s))
    return not words or bool(_FINANCE.search(words[-1]))


def part_of_year(text: str) -> tuple[str, int | None]:
    """제목이 한 해의 일부를 가리키면 그 표시와 적힌 해. 아니면 ('', None).

    범위는 '9개월', 한 달만 적혔으면 '9월'처럼 돌려준다.
    """
    s = normalize(text)
    if _ENDED.search(s) and not _ABOUT_AMOUNT.search(s):
        return "", None
    for pattern in (_DASHED, _RANGE):
        for m in pattern.finditer(s):
            g = m.groupdict()
            written = "월" in m[0] or g.get("ay") or g.get("by") or re.search(r"[./]\s*\d", m[0])
            if not written or (count := _months(m)) <= 0:
                continue
            if count % 12:
                return f"{count}개월", _year(g.get("by")) or _year(g.get("ay"))
            s = s.replace(m[0], " ")
    if (short := _SHORT_NAME.search(s)) and short[2] != "12":
        return f"{int(short[2])}월", _year(short[1])
    if _HAPPENED.search(s) and not _AS_OF.search(s):
        return "", None
    rest = _WHOLE.sub(" ", s)
    if word := _PART_WORD.search(rest):
        years = {_year(y) for y in re.findall(rf"{_YEAR}(?=\s*(?:년|[1-4]\s?Q|[12]\s?H|\s))", s)}
        point = _POINT.search(rest)
        named = f"{int(point['m'] or point['m2'] or point['m3'])}월" if point else compact(word[0])
        return named, years.pop() if len(years) == 1 else None
    for m in _POINT.finditer(rest):
        year = _year(m["y"] or m["y2"])
        month = int(m["m"] or m["m2"] or m["m3"])
        day = m["d"] or m["d2"] or m["d3"]
        if day and int(day) != calendar.monthrange(year or 2024, month)[1] and int(day) != 28:
            continue  # 월말이 아닌 날짜는 글을 쓴 날이다
        return f"{month}월", year
    return "", None
