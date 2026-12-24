"""제목의 기간에 표 위아래의 글에서 알게 된 해와 표시를 더한다."""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Callable, Iterable, Sequence

from .captions import marks_of
from .periods import Period
from .scope import says_actual
from .state import Section, Source

# '2025년(실적)', '2025A': 결산한 해라고 제목에 적은 열
_DONE_YEAR = re.compile(r"((?:19|20)\d{2})\s*년?\s*\(?\s*(?:실적|결산|확정|A(?![A-Za-z]))")


def _is_forecast(note: str) -> bool:
    return note in ("E", "F", "P") or marks_of(note).forecast


def dated_period(section: Section, p: Period) -> Period:
    """표 위에 적힌 연결·별도, 추정·일부 기간 표시와 날짜를 제목의 기간에 더한다."""
    if p.column:
        return p
    marks, own = section.marks, [c for _, c in section.header.periods]
    dates = section.dates
    if section.name_dates and not any(d.year for d in dates):
        dates = section.name_dates
    year = {} if p.year is not None else _year_from(p, own, dates)
    p = p.model_copy(update={**year, "basis": p.basis or marks.basis})
    if p.note or any(c.note for c in own):
        return p
    unclosed = p.year is not None and p.year >= dt.date.today().year
    planned = marks.forecast or (marks.plan and unclosed)
    if planned and not section.outside:  # 장의 제목이면 표의 해를 모두 읽고 정한다
        return p.model_copy(update={"note": "추정"})
    years = {c.year for c in own if c.year}
    if marks.partial and p.month is None and (not marks.year or not years or marks.year in years):
        return p.model_copy(update={"note": marks.partial})
    span = section.span
    if (
        span is None
        or span.year not in years
        or p.year is None
        or p.month not in (None, span.month)
    ):
        return p
    if span.note and p.year <= (span.year or 0):
        return p.model_copy(update={"note": span.note})  # 견주어 적은 지난해도 같은 기간이다
    if span.month not in (None, 12) and p.year == span.year and not span.note:
        return p.model_copy(update={"month": span.month})  # '2025년 9월 30일 현재'
    return p


def mark_chapters(sources: Sequence[Source], periods: Iterable[tuple[int, Period]]) -> None:
    """'추정'이나 '계획'의 장에 있는 표를 그 표에 적힌 해로 가려 표시하고 알린다.

    끝나지 않은 해나 회사의 결산한 표에 없는 뒤의 해가 있으면 표 전체가 추정한 값이다. 모두 끝난
    해이면 값은 그대로 두고, 결산한 값이라고 적혀 있지 않으면 확인하라고 알린다.
    """
    found: dict[int, list[Period]] = {}
    for n, p in periods:
        if p.year:
            found.setdefault(n, []).append(p)
    this_year = dt.date.today().year
    last = max(
        (
            p.year or 0
            for n, columns in found.items()
            for p in columns
            if n >= 0 and not sources[n].chapter and not p.note and (p.year or 0) < this_year
        ),
        default=this_year,
    )
    for n, columns in found.items():
        if n < 0 or not (chapter := sources[n].chapter):
            continue
        source, years = sources[n], {p.year or 0 for p in columns}
        done = {int(y) for y in _DONE_YEAR.findall(source.heading)}
        if any(_is_forecast(p.note) for p in columns):
            # '실적 | 계획'처럼 열마다 나누어 적었다. 그래도 끝나지 않은 해는 추정한 값이다
            later = [y for y in years if y >= this_year]
            source.effects = {**dict.fromkeys(later, "추정"), **source.effects}
            continue
        if says_actual(source.heading) and not done:
            continue
        if max(years) >= this_year or max(years) > last:
            source.effects = {**dict.fromkeys(years - done, "추정"), **source.effects}
            if min(years) < this_year and years - done:
                source.doubts.append(
                    f"'{chapter}' 아래에 있어 끝난 해의 값도 추정한 값으로 보았습니다. "
                    "결산한 값이면 원문을 보고 직접 입력하세요"
                )
        elif not source.actual:
            source.doubts.append(
                f"'{chapter}' 아래에 있는 값입니다. 모두 끝난 해여서 결산한 값으로 보았으니 "
                "추정하거나 계획한 값이 아닌지 확인하세요"
            )


def noted_period(p: Period, source: Source) -> Period:
    """표 아래의 각주가 알려 준 표시를 더한 기간."""
    note = source.effects.get(p.year or 0, "")
    if p.column or not (note or source.basis):
        return p
    return p.model_copy(update={"note": p.note or note, "basis": p.basis or source.basis})


def _year_from(p: Period, own: Sequence[Period], dates: Sequence[Period]) -> dict[str, object]:
    """'당기 | 전기' 위에 적힌 '2025년 1월 1일부터 …'에서 그 열의 해를 정한다."""
    dates = [d for d in dates if d.year is not None]
    if not dates or p.undated:
        return {}
    newest = max(dates, key=lambda d: d.year or 0)
    terms = [c.term for c in own if c.term is not None]
    if p.term is not None and newest.term is not None:
        back = newest.term - p.term
    elif p.relative is not None and (newest.relative or any(c.relative == 0 for c in own)):
        back = p.relative - (newest.relative or 0)
    elif p.term is not None and p.relative is None and len(terms) == len(own):
        back = max(terms) - p.term
    else:
        return {}
    note = p.note or newest.note
    return {"year": (newest.year or 0) - back, "month": newest.month, "note": note}


def year_finder(known: Iterable[Period]) -> Callable[[Period], Period]:
    """기수와 당기·전기를 해로 바꾸는 함수. 문서 안에서 하나로 정해질 때만 바꾼다."""
    known = list(known)
    first = {p.year - (p.term or 0) for p in known if p.year and p.term is not None}
    current = {p.year + p.relative for p in known if p.year and p.relative is not None}
    months = {p.month for p in known if p.month}
    if not current and len(first) == 1:
        # 재무제표에 '제38기 2024년'만 있으면 주석의 '당기'는 그 가운데 가장 늦은 해다
        whole = [p.year for p in known if p.year and p.term is not None and not p.note]
        current = {max(whole)} if whole else current

    def settled(p: Period) -> Period:
        year = None
        if p.year is None and p.term is not None and len(first) == 1:
            year = min(first) + p.term
        elif p.year is None and p.relative is not None and len(current) == 1:
            year = min(current) - p.relative
        if year is None:
            return p
        month = p.month or (min(months) if len(months) == 1 and not p.note else None)
        return p.model_copy(update={"year": year, "month": month})

    return settled
