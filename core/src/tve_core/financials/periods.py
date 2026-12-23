"""재무제표 기간 제목 읽기와 결산 기간 판정.

제목 표기는 회사마다 다르다: '2025', '2025년도', '2025.12.31', '제 10(당) 기', '당기', '2025(A)'.
표기를 연도·월·기수로 풀어 같은 기간을 같은 이름으로 부른다. 반기·분기나 추정 열은 이름에
표시해 두고 직전 연도 값으로 쓰지 않는다.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence

from pydantic import BaseModel, ConfigDict

from ..evidence.verify import compact, normalize

_RELATIVE = ("당기", "전기", "전전기")


class Period(BaseModel):
    """제목 한 칸이 가리키는 기간. 적힌 것만 채운다."""

    model_config = ConfigDict(frozen=True)

    year: int | None = None
    month: int | None = None
    term: int | None = None  # 제N기
    relative: int | None = None  # 0 당기, 1 전기, 2 전전기
    note: str = ""  # 반기·분기·추정처럼 한 해 전체의 실적이 아니라는 표시
    column: str = ""  # 기간을 알 수 없는 열의 이름 ('열1')


class HeaderCell(BaseModel):
    """표 제목 행의 한 열. period가 없으면 금액을 읽지 않는 열이다."""

    model_config = ConfigDict(frozen=True)

    period: Period | None = None
    kind: str = "period"  # period, note(주석), skip(증감·구성비), word(과목·금액)


def _date(prefix: str) -> str:
    month = r"(?:0?[1-9]|1[0-2])(?!\d)(?!\s*(?:분기|개월|Q))"
    day = r"(?:0?[1-9]|[12]\d|3[01])(?!\d)"
    return (
        rf"(?:FY\s*)?(?P<{prefix}y>(?:19|20)\d{{2}})(?![\d,])"
        rf"(?:\s*(?:년도|년|[./\-])(?:\s*(?P<{prefix}m>{month})\s*(?:월|[./\-])?"
        rf"(?:\s*(?P<{prefix}d>{day})\s*일?\.?)?)?)?"
    )


_TOKENS = re.compile(
    rf"(?P<range>{_date('a')}\s*(?:~|∼|〜|-|부터)\s*{_date('b')}\s*(?:까지)?)"
    rf"|(?P<date>{_date('c')})"
    r"|(?P<versus>전[기년]\s*대비)"
    r"|제\s*(?P<term>\d{1,3})\s*(?:당|전전|전)?\s*기(?:말)?"
    r"|(?P<part_rel>당|전)\s*(?P<part>반기|\d?\s*분기)(?:말)?"
    r"|(?P<rel>전전|당해|당|전)\s*(?:기말?|연도|년도|년)(?P<same>\s*동기)?"
    r"|(?P<interim>[상하]?반기|[1-4]?\s*분기|[1-4]\s*Q|\d{1,2}\s*개월|누적|\d{1,2}\s*월)"
    r"|(?P<forecast>추정|예상|계획|전망|예산|목표|잠정|[EFP](?![A-Za-z]))"
    r"|(?P<plain>기말|말|현재|실적|결산|확정|사업연도|회계연도|A(?![A-Za-z]))"
    r"|(?P<note>주석|주(?![가-힣])|Note)"
    r"|(?P<skip>증감[률율액]?|증가[율액]|성장률|구성비율?|비율|비중|비고|%)"
    r"|(?P<word>계정\s*과목|과\s*목|구\s*분|계정명?|항\s*목|내\s*역|금\s*액|세\s*부|합\s*계|소\s*계"
    r"|원(?![가-힣])|천원|백만원|억원)"
    r"|(?P<gap>[\s/·:,|~]+)",
    re.IGNORECASE,
)
_BRACKETS = str.maketrans("()[]〔〕<>", "        ")
_PERIOD_HINT = re.compile(r"(?<!\d)(?:19|20)\d{2}(?![\d,])|제\s*\d+.{0,4}기|\d{2}년|당기|전기")
_LEAD_WORDS = {"과목", "계정과목", "구분", "계정", "계정명", "항목", "내역", "주석"}


def scan_header(text: str) -> list[HeaderCell] | None:
    """제목 문구를 열 단위로 푼다. 기간·제목 낱말이 아닌 글이 섞여 있으면 None."""
    s = normalize(text).translate(_BRACKETS)
    s = re.sub(r"(\d)\s00:00:00", r"\1", s)
    out: list[HeaderCell] = []
    now: dict[str, int | str] = {}

    def flush() -> None:
        if now:
            out.append(HeaderCell(period=Period.model_validate(now)))
            now.clear()

    def put(values: dict[str, int | str]) -> None:
        # 이미 적힌 항목이 다시 나오면 다음 열이 시작된 것이다
        if any(k in now for k in values):
            flush()
        now.update(values)

    pos = 0
    while pos < len(s):
        m = _TOKENS.match(s, pos)
        if m is None or m.end() == pos:
            return None
        pos = m.end()
        g = m.groupdict()
        if g["range"]:
            put(_range(g))
        elif g["date"]:
            put({"year": int(g["cy"]), **({"month": int(g["cm"])} if g["cm"] else {})})
        elif g["term"]:
            put({"term": int(g["term"])})
        elif g["part"]:
            relative = 0 if g["part_rel"] == "당" else 1
            put({"relative": relative, "note": compact(g["part"])})
        elif g["rel"]:
            relative = {"당": 0, "당해": 0, "전": 1, "전전": 2}[g["rel"]]
            put({"relative": relative, **({"note": "동기"} if g["same"] else {})})
        elif g["interim"] or g["forecast"]:
            note = compact(g["interim"] or g["forecast"])
            if "note" in now and note.endswith(("누적", "개월")):
                now["note"] = f"{now['note']} {note}"  # '3분기 누적'은 한 열이다
            else:
                put({"note": note})
        elif g["note"] or g["word"]:
            flush()
            out.append(HeaderCell(kind="note" if g["note"] else "word"))
        elif g["skip"] or g["versus"]:
            flush()
            out.append(HeaderCell(kind="skip"))
    flush()
    return out


def _range(g: dict[str, str | None]) -> dict[str, int | str]:
    """'2025.1.1 ~ 2025.12.31' → 끝나는 해와 월. 한 해가 안 되면 개월 수를 표시한다."""
    values: dict[str, int | str] = {"year": int(g["by"] or 0)}
    if g["am"] and g["bm"]:
        months = (int(g["by"] or 0) - int(g["ay"] or 0)) * 12 + int(g["bm"]) - int(g["am"]) + 1
        values["month"] = int(g["bm"])
        if months != 12:
            values["note"] = f"{months}개월"
    elif g["ay"] != g["by"]:
        values["note"] = f"{g['ay']}~{g['by']}"
    return values


def one_period(text: str) -> Period | None:
    """기간 하나만 적힌 문구면 그 기간."""
    cells = [c for c in scan_header(text) or [] if c.kind != "word"]
    return cells[0].period if len(cells) == 1 else None


def looks_like_period(text: str) -> bool:
    """풀지는 못했지만 기간을 적은 것으로 보이는 문구."""
    return _PERIOD_HINT.search(normalize(text)) is not None


def is_lead_word(text: str) -> bool:
    return compact(text) in _LEAD_WORDS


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
    return not p.note and (p.month is None or p.month == closing)


def period_name(p: Period, closing: int | None) -> str:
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
    return " ".join(x for x in (base, p.note) if x)


def latest_full_year(names: Sequence[str], columns: dict[str, Period]) -> str | None:
    """가장 최근 결산 기간의 이름. 정할 수 없으면 None."""
    closing = closing_month(columns.values())
    full = [(n, columns[n]) for n in names if is_full_year(columns[n], closing)]
    dated = [(p.year, n) for n, p in full if p.year is not None]
    if dated:
        return max(dated)[1]
    terms = [(p.term, n) for n, p in full if p.term is not None]
    if terms:
        return max(terms)[1]
    relative = [(p.relative, n) for n, p in full if p.relative is not None]
    if relative:
        return min(relative)[1]
    return full[0][0] if len(full) == 1 else None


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
            f"한 해 전체의 결산값이 아닌 열이 있습니다: {', '.join(partial)}. "
            "직전 연도 값으로는 쓰지 않았습니다"
        )
    if names and latest_full_year(names, columns) is None:
        out.append(
            f"가장 최근 결산 기간을 정하지 못했습니다. 읽은 열: {', '.join(names)}. "
            "재무제표를 확인해 기간을 직접 지정하세요"
        )
    return out
