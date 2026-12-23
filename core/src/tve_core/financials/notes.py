"""표 위아래의 각주 읽기: '* 2025년은 추정치임', '주) 2025년은 1~9월 누적 실적임'.

어느 해의 값이 무엇인지 분명하면 그 해에 표시를 붙이고, 뜻을 바꿀 수 있는 말이 있지만 어느 열을 두고
한 말인지 모르면 각주를 그대로 옮겨 경고하게 한다.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from ..evidence.verify import compact, normalize
from .accounts import match_account
from .captions import marks_of
from .lines import split_line
from .periods import scan_header

_MARK = re.compile(
    r"\s*(\*+\d{0,2}\)?|※|†|(?:주|註)\s*\d{0,2}\s*[):.]|\((?:주\s*|\*)\d{1,2}\)|\d{1,2}\))\s*"
)
_NUMBERED = re.compile(r"\d{1,2}\)")
_YEAR = re.compile(r"(?<!\d)(?:(20\d{2})(?!\d)|'?([1-4]\d)(?=\s*년))\s*(?:년도?)?")
_ONLY_JOINED = re.compile(r"\s*(?:[,·/~∼및와과]|그리고)?\s*")
_FORECAST = re.compile(r"추정|예상|예측|전망|계획치|목표치|계획\s?(?:임|값|기준)")
_PROVISIONAL = re.compile(r"가결산|가마감|잠정|미확정|확정\s?전")
_MONTHS = (
    r"\d{1,2}\s*월?\s*[~∼\-]\s*\d{1,2}\s*월|\d{1,2}월\s*(?:말\s*)?까지"
    r"|(?<!\d)(?:[1-9]|1[01])\s*개월"
)
_PARTIAL = re.compile(
    rf"(?:{_MONTHS}|제?\s*[1-4]\s*/?4?\s*분기|[1-4]\s?Q|(?<!일)[상하]?반기(?!업)|중간)"
    r"\s*(?:말\s*)?(?:누(?:적|계)|까지|기준|실적|금액|자료|수치|합계|집계|치|분(?=[\s임])|임|이다|입니다|만|$)"
    r"|(?:연|기간)?\s?(?<![가-힣])누(?:적|계)(?!\s*(?:액|결손|적자|이익|손실|상각))"
)
# 표시를 붙이기에는 뜻이 분명하지 않아도 알려야 하는 말
_WATCHED = re.compile(
    r"추정|예상|예측|전망|계획|목표|가결산|가마감|잠정|미확정|누적|누계(?!액)|분기(?!점)|(?<!일)반기(?!업)|개월|\d\s*월"
)
_FULL_YEAR = re.compile(
    r"12\s*개월|12월\s*(?:31일|말)|12[.\-/]\s*31|1월\s*1일.{0,8}12월\s*31일|1\s*~\s*12월"
)
_DENIED = re.compile(r"아니|아님|않|제외|없음|확정치|확정된")
_ABOUT_YEAR = re.compile(
    r"(?:20\d{2}|'?[1-4]\d)\s*년도?\s*(?:실적|금액|수치|자료|값|재무제표|손익)?\s*(?:은|는|의)\s"
)
_MONTH_DAY = re.compile(r"[(~∼]?\s*(0?[1-9]|1[0-2])[./](?:2[89]|3[01])\.?\s*\)?")  # '9.30'
_HEAD_MARK = re.compile(
    r"(20\d{2})\s*(?:년도?)?[^\d*†]{0,8}?\s*(\*+\d{0,2}\)?|†|(?<!\()(?:주\s?)?(?<![\d(])\d{1,2}\))(?!\d)"
)


@dataclass(frozen=True)
class Note:
    """각주 한 줄."""

    text: str
    mark: str = ""  # '*', '1)'
    effects: tuple[tuple[int, str], ...] = ()  # 해와 그 해에 붙일 표시
    kind: str = ""  # 해를 적지 않은 '* 추정치'의 표시
    basis: str = ""
    watched: bool = False  # 뜻을 바꿀 수 있는 말이 있다
    numbered: bool = False  # '1)'로 시작한다. 제목의 번호일 수도 있다


def read_note(text: str) -> Note | None:
    """각주로 보이는 줄이면 그 내용. 금액이 적힌 계정 행이나 표의 이름이면 None."""
    s = normalize(text)
    m = _MARK.match(s)
    watched = bool(_WATCHED.search(s)) and not _FULL_YEAR.search(s)
    if m is None and not (watched and _ABOUT_YEAR.search(s)):
        return None
    if m and _NUMBERED.fullmatch(m[1]) and not (watched or "감사" in s):
        return None
    body = s[m.end() :] if m else s
    label, tokens = split_line(body)
    if tokens and (match_account(label) or any("," in t for t in tokens)):
        return None
    denied = bool(_DENIED.search(body))
    return Note(
        text=s,
        mark=compact(m[1]) if m else "",
        effects=() if denied or not watched else _effects(body),
        kind="" if denied else _kind(body),
        basis=marks_of(body).basis,
        watched=watched,
        numbered=bool(m and _NUMBERED.fullmatch(m[1])),
    )


def _effects(body: str) -> tuple[tuple[int, str], ...]:
    """'2024년과 2025년은 추정치'처럼 해 바로 뒤에 적힌 표시."""
    found = list(_YEAR.finditer(body))
    out: list[tuple[int, str]] = []
    waiting: list[int] = []
    for n, m in enumerate(found):
        rest = body[m.end() : found[n + 1].start() if n + 1 < len(found) else len(body)]
        waiting.append(int(m[1] or f"20{m[2]}"))
        if n + 1 < len(found) and _ONLY_JOINED.fullmatch(rest):
            continue
        if kind := _kind(rest):
            out.extend((year, kind) for year in waiting)
        waiting = []
    return tuple(out)


def _kind(text: str) -> str:
    if _FULL_YEAR.search(text):
        return ""
    if _FORECAST.search(text):
        return "추정"
    if _PROVISIONAL.search(text):
        return "가결산"
    partial = _PARTIAL.search(text)
    return re.sub(r"(?:임|이다|입니다)$", "", compact(partial[0])) if partial else ""


# 해마다의 값이 어떤 값인지 적는 행이나 열의 이름
_STATE_LABEL = re.compile(
    r"(?:(?:결산|자료|작성|회계|사업|실적|영업|감사|산출|집계|대상|제출|확정)?"
    r"(?:구분|기준|기간|상태|여부|월수|개월수|형태|성격|종류|유형|출처|개월)|비고|참고|자료|적요|결산|감사"
    r"|(?:실적|확정|결산)(?:[/·]|및)?(?:추정|예상|계획|잠정|가결산)(?:여부|구분)?)(?:\(.*\))?"
)
_COUNTED = re.compile(r"월수|개월")


def is_state_label(label: str) -> bool:
    """'결산구분', '개월수', '비고'처럼 값의 성격을 적는 행이나 열의 이름인가."""
    return _STATE_LABEL.fullmatch(compact(label)) is not None


def cell_mark(text: str, label: str = "") -> str:
    """해 아래나 비고 칸에 적힌 '1~9월', '추정', '가결산'이 알려 주는 표시. 한 해 전체이면 빈 글."""
    s = normalize(text).strip()
    if not s or _FULL_YEAR.search(s) or _DENIED.search(s):
        return ""
    if _COUNTED.search(compact(label)) and re.fullmatch(r"\d{1,2}", s):
        return "" if int(s) in (0, 12) else f"{int(s)}개월"
    if day := _MONTH_DAY.fullmatch(s):
        return "" if day[1] == "12" else f"{int(day[1])}월"
    cells = [c.period for c in scan_header(s) or [] if c.period]
    if len(cells) == 1 and cells[0].undated:
        period = cells[0]
        return period.note or (f"{period.month}월" if period.month not in (None, 12) else "")
    return _kind(s) if len(s) <= 30 else ""


def heading_marks(titles: Sequence[str]) -> dict[str, set[int]]:
    """기간 제목의 해에 붙은 각주 표시: '2025년*' → {'*': {2025}}."""
    out: dict[str, set[int]] = {}
    for title in titles:
        for m in _HEAD_MARK.finditer(normalize(title)):
            out.setdefault(compact(m[2]), set()).add(int(m[1]))
    return out
