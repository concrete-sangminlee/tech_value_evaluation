"""행의 숫자를 제목의 열에 맞추기.

칸 위치를 아는 표는 열 번호로 맞춘다. PDF 글줄은 빈 칸이 사라져 순서만 알 수 있으므로, 증감 열이
있으면 먼저 적힌 증감과 다시 계산한 증감이 같아지는 자리를 찾는다. 그렇게 정하지 못하면 맞추는
방법이 하나일 때만 읽고, 다르게 볼 여지가 남으면 무엇이 불확실한지 함께 돌려준다.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from itertools import combinations
from typing import TypeVar

from .accounts import parse_number
from .periods import HeaderCell, Period

PERCENT = re.compile(r"^[(]?[△▲−\-]?\s*[\d,.]+(?:\s*%[)]?|[)]\s*%)$")
SMALL = re.compile(r"^\d{1,2}$")
_NOTE_DOT = re.compile(r"^\d{1,2}\.\d{1,2}$")  # 주석 번호 '3.1'
_DECIMAL = re.compile(r"[(△▲\-]?\d{1,3}\.\d+\)?")

Cells = tuple[tuple[int, HeaderCell], ...]
Assigned = list[tuple[Period, float | None]]  # None이면 한 기간의 금액을 가리지 못했다


def amount_tokens(tokens: Iterable[str]) -> list[str]:
    """금액 자리에 오는 토큰 (숫자, '-', 백분율)."""
    return [t for t in tokens if parse_number(t) is not None or PERCENT.match(t)]


@dataclass(frozen=True)
class Header:
    """기간 제목. 표에서 읽었으면 열 번호를 알고, 글줄에서 읽었으면 순서만 안다."""

    cells: Cells = ()
    width: int = 0  # 제목 행의 칸 수. 0이면 글줄
    shifted: str = ""  # 기간 제목이 금액 칸과 맞지 않으면 그 까닭

    @property
    def known(self) -> bool:
        return any(c.period for _, c in self.cells)

    @property
    def periods(self) -> list[tuple[int, Period]]:
        return [(n, c.period) for n, c in self.cells if c.period]

    @property
    def has_note(self) -> bool:
        """금액 앞에 주석 번호 열이 있는가."""
        first = next((n for n, c in enumerate(self.cells) if c[1].period), len(self.cells))
        return any(c.kind == "note" for _, c in self.cells[:first])

    def order(self) -> list[HeaderCell]:
        """왼쪽부터의 열. 병합된 제목이 반복된 칸은 하나로 보고, 앞쪽 주석 열은 뺀다."""
        out: list[HeaderCell] = []
        for _, c in self.cells:
            if c.kind == "note" and not any(o.period for o in out):
                continue
            if not (out and c.period and out[-1] == c):
                out.append(c)
        return out

    def spans(self) -> list[tuple[Period, range]]:
        """기간마다 차지하는 열. 한 기간 아래에 세부·합계 두 열이 있을 수 있다."""
        cells = [c for i, c in enumerate(self.cells) if i == 0 or c[1] != self.cells[i - 1][1]]
        found: list[tuple[Period, int, int | None]] = []
        for n, (start, c) in enumerate(cells):
            # 같은 기간이 떨어져 또 나오면 옆에 놓인 다른 표다 (자산 | 부채)
            if c.period is not None and all(c.period != p for p, _, _ in found):
                found.append((c.period, start, cells[n + 1][0] if n + 1 < len(cells) else None))
        widths = [end - start for _, start, end in found if end is not None]
        # 마지막 기간의 끝은 적혀 있지 않다. 다른 기간보다 넓게 잡으면 제목 없는 증감 열이 섞인다
        last = max(widths, default=self.width + 8)
        return [(p, range(a, b if b is not None else a + last)) for p, a, b in found]


@dataclass(frozen=True)
class Fit:
    """기간에 맞춘 금액. doubt는 다르게 볼 여지가 남았을 때 경고에 쓸 말이다."""

    amounts: Assigned
    doubt: str = ""
    paired: bool = False  # 한 기간의 숫자 둘 중 오른쪽을 합계로 보았다
    sure: bool = False  # 적힌 증감이 계산과 맞는다


NOTE_DOUBT = (
    "첫 숫자를 주석 번호가 아니라 금액으로 읽었습니다. 주석 번호이면 기간이 틀리니 확인하세요"
)
_LAST_NOTE_DOUBT = (
    "마지막 숫자를 주석 번호가 아니라 금액으로 읽었습니다. 주석 번호이면 기간이 틀리니 확인하세요"
)
_RATE_DOUBT = (
    "마지막 숫자를 증감률이 아니라 금액으로 읽었습니다. "
    "빈 칸이 있는 행이면 기간이 틀리니 확인하세요"
)
_CHANGE_DOUBT = "적힌 증감이 읽은 금액으로 계산한 값과 다릅니다. 금액과 기간을 원문과 비교하세요"
_PAIR_DOUBT = (
    "제목에 없는 열이 있어 기간마다 숫자 둘 중 오른쪽을 합계로 읽었습니다. 금액을 원문과 비교하세요"
)


_BLANK_CHANGE = "한 해의 금액이 비고 증감액이 그 자리에 온 것으로 보여"
MIXED_DOUBT = (
    "한 기간의 숫자 둘 중 오른쪽을 합계로 읽었습니다. 왼쪽이 더 큰 행도 있어 다른 열일 수 있으니 "
    "금액을 원문과 비교하세요"
)


def is_paired(spans: Sequence[tuple[Period, range]], cells: Sequence[str]) -> bool:
    """한 기간에 숫자가 둘 이상 적힌 행인가."""
    numbers = [n for n, c in enumerate(cells) if parse_number(c) is not None]
    return any(sum(1 for n in numbers if n in columns) > 1 for _, columns in spans)


def by_column(spans: Sequence[tuple[Period, range]], cells: Sequence[str]) -> Assigned:
    out: Assigned = []
    for period, columns in spans:
        numbers = [
            v for n in columns if n < len(cells) and (v := parse_number(cells[n])) is not None
        ]
        if numbers:
            out.append((period, _total(numbers)))
    return out


def spread(header: Header, width: int) -> list[tuple[Period, range]]:
    """제목 칸만 병합되어 금액 행의 칸이 더 많은 표(HWPX): 기간마다 같은 수의 칸을 준다."""
    start = header.cells[0][0] + (1 if header.cells[0][1].kind == "note" else 0)
    periods = [c.period for n, c in header.cells if n >= start]
    each, rest = divmod(width - start, len(periods))
    if header.width - start != len(periods) or None in periods or rest or each < 1:
        return []
    return [
        (p, range(start + i * each, start + (i + 1) * each))
        for i, p in enumerate(periods)
        if p is not None
    ]


def _total(numbers: Sequence[float]) -> float | None:
    """세부·합계 열이 함께 채워진 행의 합계 (오른쪽). 세부보다 작으면 합계인지 알 수 없다."""
    last = numbers[-1]
    return last if all(abs(n) <= abs(last) for n in numbers) else None


# ---------------------------------------------------------------------------
# 순서만 아는 행
# ---------------------------------------------------------------------------


def by_order(header: Header, tokens: Sequence[str], noted: bool = False) -> Fit | str:
    """열 위치를 모르는 행의 숫자를 기간에 맞춘다. 정하지 못하면 까닭을 돌려준다.

    noted는 앞쪽 주석 번호를 이미 떼어 냈다는 뜻이다.
    """
    written = header.order()
    notes = _leading_notes(tokens, header.has_note or noted, dotted=header.has_note)
    confirmed = _by_change(written, tokens, notes)
    if confirmed is not None:
        if _is_change_from_blank(header, tokens, confirmed):
            return _BLANK_CHANGE
        if _is_note_and_year(tokens, confirmed):
            return "첫 숫자가 주석 번호이고 한 해의 금액이 빈 것으로 보여"
        return Fit(confirmed, sure=True)
    if any(c.holds == "unknown" for c in written):
        return "제목에 뜻을 모르는 열이 있고 증감을 계산해 보아도 맞는 자리가 없어"
    if _is_blank_year(written, tokens, notes):
        return _BLANK_CHANGE
    found = _by_position(header, tokens, notes, noted)
    if isinstance(found, str):
        return found
    if _is_change_from_blank(header, tokens, found):
        return _BLANK_CHANGE
    if reason := rate_for_year(written, tokens, found):
        return reason
    return _doubted(header, tokens, notes, found, noted)


def _is_note_and_year(tokens: Sequence[str], found: Assigned) -> bool:
    """'매출채권 13 18,288 △100%': 13은 주석 번호이고 올해가 빈 행이다. 비율만으로는 맞아 보인다."""
    amounts = [abs(v or 0) for _, v in found]
    rate = parse_number(tokens[-1].replace("%", ""))
    return (
        len(amounts) == 2
        and len(tokens) == 3
        and tokens[0].strip("0") != ""
        and bool(SMALL.match(tokens[0]))
        and amounts[0] == parse_number(tokens[0])
        and amounts[1] >= 1000
        and rate is not None
        and abs(rate) == 100
    )


def _is_change_from_blank(header: Header, tokens: Sequence[str], found: Assigned) -> bool:
    """세 해 이상인 표에서 지난해가 비면 증감액이 올해 금액과 같다: '27.8 (빈 칸) 24.5 27.8 -'."""
    order = header.order()
    written = [c for c in order if c.kind != "note" and c.holds != "text"]
    others = any(c.holds == "sum" or (c.change and c.holds != "rate") for c in written)
    amounts = [v or 0 for _, v in found]
    # 끝의 주석 번호도 숫자의 수에서 뺀다. 그대로 세면 칸이 모두 찬 행으로 보인다
    first = next((n for n, c in enumerate(order) if c.period), 0)
    end = any(c.kind == "note" or c.holds == "text" for c in order[first:]) and bool(
        SMALL.match(tokens[-1])
    )
    if not others or len(amounts) < 3 or len(tokens) - header.has_note - end >= len(written):
        return False
    *years, last = amounts
    if not last or len(set(amounts)) < 2:
        return False
    noted = amounts[0] != parse_number(tokens[0])  # 앞에 주석 번호가 있으면 다른 칸이 빈 행이다
    if len(tokens) == len(written) and not noted and _is_full_row(written, tokens, found):
        return False
    unit = _unit(last)
    pairs = [abs(a - b) for a, b in combinations(years, 2)]
    known = [*pairs, sum(years), sum(years) / len(years)]
    return amounts[0] == last or any(abs(abs(last) - abs(k)) <= unit for k in known)


def _is_full_row(written: Sequence[HeaderCell], tokens: Sequence[str], found: Assigned) -> bool:
    """주석 번호만 빈 행인가: 증감액이나 합계가 제자리에 있고 계산도 맞는다."""
    at = next((n for n, c in enumerate(written) if c.holds == "sum" or c.change), 0)
    value = parse_number(tokens[at])
    years = [v or 0 for _, v in sorted(found, key=lambda f: f[0].year or 0)]
    if not at or value is None:
        return False
    if written[at].holds == "sum":
        fits = [sum(years), sum(years) / len(years)]
    else:
        fits = [years[-1] - years[-2]]
    return any(abs(value - k) <= _unit(value) for k in fits)


def rate_for_year(
    written: Sequence[HeaderCell], tokens: Sequence[str], found: Assigned, *, rated: bool = False
) -> str:
    """한 해가 비어 증감률이 마지막 해의 금액 자리에 온 것으로 보이면 그 까닭.

    '재고자산 150,000 △100'은 올해가 비고 지난해가 150,000인 행이다. rated는 제목에 '증감'이라고만
    적은 열이 비율임을 다른 행에서 확인했다는 뜻이다.
    """
    rates = rated or any(c.change and (c.holds == "rate" or c.versus) for c in written)
    amounts = [v for _, v in found if v is not None]
    full = sum(1 for c in written if c.kind != "note" and c.holds != "text")
    if not any(c.change for c in written) or len(amounts) < 2:
        return ""
    if any(PERCENT.match(t) for t in tokens):
        return ""
    *others, last = amounts
    if len(tokens) >= full or last != parse_number(tokens[-1]) or not last or "," in tokens[-1]:
        return ""
    reason = "한 해의 금액이 비고 증감률이 그 자리에 온 것으로 보여"
    if abs(last) == 100 and (rates or max(abs(v) for v in others) >= 1000):
        return reason
    pairs = [(a, b) for x, y in combinations(others, 2) for a, b in ((x, y), (y, x)) if b]
    fits = [abs((a / b - 1) * 100 - last) <= 0.51 for a, b in pairs]
    if len(others) > 1:  # 여러 해의 연평균 증가율
        ends = ((others[0], others[-1]), (others[-1], others[0]))
        fits += [_is_compound(tokens[-1], a, b, len(others)) for a, b in ends]
    large = max(abs(v) for v in others) >= 1000 > abs(last)
    turned = others[0] > 0 > last  # 흑자·적자가 바뀌면 증감률을 적지 않기도 한다
    return reason if any(fits) or (rates and large and not turned) else ""


def _leading_notes(tokens: Sequence[str], declared: bool, *, dotted: bool) -> list[int]:
    """앞에서 떼어 볼 주석 번호의 수. 주석 열이 없으면 하나까지만 떼어 본다."""
    notes = [0]
    while len(notes) < len(tokens) and (declared or notes == [0]):
        first = tokens[notes[-1]]
        if not (SMALL.match(first) or (dotted and notes == [0] and _NOTE_DOT.match(first))):
            break
        notes.append(len(notes))
    return notes


def _by_position(
    header: Header, tokens: Sequence[str], notes: Sequence[int], noted: bool
) -> Assigned | str:
    """숫자를 순서대로 열에 맞춘다. 맞추는 방법이 하나일 때만 쓴다."""
    written = header.order()
    last_note = written[-1].kind == "note"
    full = [c for c in written if c.holds != "text"]  # 비고에는 보통 숫자가 없다
    columns = [c for c in full if c.kind != "note"]
    layouts = [x for n, x in enumerate((written, full, columns)) if x not in (written, full)[:n]]
    if last_note and len(tokens) < len(full) and SMALL.match(tokens[-1]):
        return "끝 숫자가 주석 번호인지 금액인지 알 수 없어"
    has_note = header.has_note or noted
    unclear = header.has_note and not noted and _maybe_note(tokens)

    found = [
        (n, _in_columns(layout, tokens[n:]))
        for n in (notes if has_note else notes[:1])
        for layout in layouts
    ]
    fits = [(n, r) for n, r in found if r]
    if fits and fits[0][0] == 0 and unclear:
        # '4 1,200 1,500'에서 1,500이 4와 1,200의 증감액이 아니면 4는 주석 번호다
        two_years = [bool(c.period) for c in columns] == [True, True, False]
        if not (two_years and _has_change(columns) and "," in tokens[2] and not _is_change(tokens)):
            return "첫 숫자가 주석 번호인지 금액인지 알 수 없어"
        fits = fits[1:]
    if fits:
        same = all(r == fits[0][1] for _, r in fits)
        return fits[0][1] if same else "숫자를 기간에 맞추는 방법이 둘 이상이라"
    for n in notes:
        if n == 0 and unclear:
            continue
        rest = tokens[n:]
        if n and not has_note and (_rate_among(rest) or _is_change(tokens)):
            continue  # '12 15 25.0'의 12는 주석 번호가 아니라 금액이다
        fit = (_in_columns(columns, rest) if n else None) or _with_gaps(columns, rest)
        if fit is not None:
            return fit
    periods = sum(1 for c in columns if c.period)
    amounts = sum(1 for t in tokens if not PERCENT.match(t))
    if amounts == periods:
        return "빈 칸이 있거나 금액이 아닌 숫자가 섞여 있어 어느 기간의 값인지 알 수 없어"
    kind = "백분율이 아닌 숫자는" if amounts < len(tokens) else "숫자는"
    return f"기간은 {periods}개인데 {kind} {amounts}개라 어느 기간의 값인지 알 수 없어"


def _doubted(
    header: Header, tokens: Sequence[str], notes: Sequence[int], found: Assigned, noted: bool
) -> Fit | str:
    """순서로 맞춘 결과에 다르게 볼 여지가 있으면 그 말을 붙인다. 증감과 어긋나면 버리기도 한다."""
    written = header.order()
    first = _NOTE_DOT.match(tokens[0]) and float(tokens[0]) < 50 and not noted
    for n in notes:
        for layout in (written, [c for c in written if c.holds != "text"]):
            if len(layout) != len(tokens) - n or _in_columns(layout, tokens[n:]) != found:
                continue
            checked = [_agrees(c, t, found) for c, t in zip(layout, tokens[n:], strict=True)]
            if False not in checked:
                continue
            if _is_reversed(layout, tokens[n:], found):
                return "적힌 증감률이 두 해의 금액을 서로 바꾸어야 맞아"
            if n == 0 and (first or SMALL.match(tokens[0])):
                return "적힌 증감이 계산한 값과 다르고 첫 숫자가 주석 번호일 수도 있어"
            return Fit(found, _CHANGE_DOUBT)
    values = [v for _, v in found]
    if header.has_note and first and values[0] == parse_number(tokens[0]):
        return Fit(found, NOTE_DOUBT)
    if len(found) > 1 and values[-1] == parse_number(tokens[-1]):
        if written[-1].kind == "note" and _NOTE_DOT.match(tokens[-1]):
            return Fit(found, _LAST_NOTE_DOUBT)
        full = sum(1 for c in written if c.kind != "note" and c.holds != "text")
        rates = any(c.change and (c.holds == "rate" or c.versus) for c in written)
        rates = rates and len(tokens) < full
        small = "," not in tokens[-1] and 0 < abs(values[-1] or 0) < 1000
        if rates and (small or _DECIMAL.fullmatch(tokens[-1])):
            return Fit(found, _RATE_DOUBT)
    pairs = all(c.period for c in written) and len(tokens) >= 2 * len(written) > 2
    if pairs and not any(PERCENT.match(t) for t in tokens):
        return Fit(found, _PAIR_DOUBT)
    return Fit(found)


# ---------------------------------------------------------------------------
# 적힌 증감과 계산한 증감 견주기
# ---------------------------------------------------------------------------

_EXTRA = HeaderCell(kind="skip", change=True)
_Number = TypeVar("_Number", float, float | None)


def _by_change(
    written: Sequence[HeaderCell], tokens: Sequence[str], notes: Sequence[int]
) -> Assigned | None:
    """적힌 증감(또는 평균)이 읽은 금액으로 계산한 값과 같아지는 자리가 하나일 때의 금액.

    주석 번호나 빈 칸 때문에 한 칸 밀리면 증감이 맞지 않으므로 다른 해의 값이 되지 않는다.
    """
    years = sum(1 for c in written if c.period)
    if years < 2:
        return None
    if not any(c.change or c.holds in ("sum", "unknown") for c in written):
        if written[-1].holds != "rate" or not all(c.period for c in written[:-1]):
            return None
        written = [*written[:-1], _EXTRA]  # '2025년 2024년 %'
    if len(notes) > 1 and len(tokens) > 2 and tokens[1] == tokens[2]:
        return None  # '4 2 2'는 4와 2의 차이일 수도, 주석 4와 변동 없는 두 해일 수도 있다
    # '전년대비' 한 칸 아래가 증감액과 증감률 두 열로 나뉜 표도 있다
    last = max(n for n, c in enumerate(written) if c.period) + 1
    layouts = [written, [*written, _EXTRA], [*written[:last], _EXTRA, *written[last:]]]
    out: list[Assigned] = []
    for n in notes:
        rest = tokens[n:]
        for layout in layouts:
            # 금액마다 붙는 구성비는 비지 않는다고 본다
            shares = [c.holds == "rate" and not c.change for c in layout]
            others = [i for i, c in enumerate(layout) if not (c.period or shares[i])]
            blanks = len(layout) - len(rest)
            if not 0 <= blanks < len(others) or len(others) > 12:
                continue
            if len(rest) < years + 2 and _is_blank_year(written, rest, [0]):
                continue
            for blank in combinations(others, blanks):
                kept = [c for i, c in enumerate(layout) if i not in blank]
                found = _in_columns(kept, rest)
                if not found:
                    continue
                if n == 0 and len(notes) > 1 and found[0] not in _newest_first(found)[:2]:
                    continue  # 증감은 최근 두 해만 확인한다. 첫 숫자는 주석 번호일 수 있다
                checked = [_agrees(c, t, found) for c, t in zip(kept, rest, strict=True)]
                if True in checked and False not in checked and found not in out:
                    out.append(found)
    return out[0] if len(out) == 1 else None


def has_rates(header: Header, tokens: Sequence[str], fit: Fit) -> bool:
    """칸이 모두 찬 행의 '증감' 열에 적힌 숫자가 증감액이 아니라 증감률인가."""
    written = [c for c in header.order() if c.kind != "note" and c.holds != "text"]
    rest = tokens[len(tokens) - len(written) :]
    if len(written) < 3 or len(tokens) < len(written):
        return False
    if not (written[-1].change or written[1].change):
        return False
    known = _newest_first([(p, v) for p, v in fit.amounts if v is not None])
    at = 1 if written[1].change else -1
    return len(known) > 1 and bool(
        _is_growth(rest[at], known[0][1], known[1][1], rate_only=True)
        and not _is_near(rest[at], known[0][1] - known[1][1])
    )


def _agrees(column: HeaderCell, token: str, amounts: Assigned) -> bool | None:
    """증감이나 평균을 적는 열의 숫자가 금액과 맞는가. 견줄 수 없으면 None."""
    known = _newest_first([(p, v) for p, v in amounts if v is not None])
    if len(known) < 2 or not (column.change or column.holds in ("sum", "unknown")):
        return None
    rate_only = column.holds == "rate"
    pairs = [(new, old) for (_, new), (_, old) in combinations(known, 2)]
    latest = known[0][1], known[1][1]
    results = [_is_growth(token, *latest, rate_only=rate_only)]
    if column.holds in ("sum", "unknown"):
        values = [v for _, v in known]
        results += [_is_near(token, sum(values)), _is_near(token, sum(values) / len(values))]
    if len(known) > 2 and column.holds:
        results.append(_is_compound(token, known[-1][1], known[0][1], len(known) - 1))
    if True in results:
        return True
    # 최근 두 해가 아닌 짝의 증감일 수도 있다. 자리를 확정하는 근거로는 쓰지 않는다
    results += [_is_growth(token, *pair, rate_only=rate_only) for pair in pairs]
    return False if set(results) == {False} else None


def _newest_first(known: Sequence[tuple[Period, _Number]]) -> list[tuple[Period, _Number]]:
    """최근 기간부터 놓은 금액. 앞뒤를 견줄 수 없으면 왼쪽을 최근으로 본다."""

    def rank(p: Period) -> tuple[int, int] | None:
        if p.year is not None:
            return p.year, p.month or 12
        if p.term is not None:
            return p.term, 0
        return None if p.relative is None else (-p.relative, 0)

    ranks = [rank(p) for p, _ in known]
    if None in ranks or len({p.year is None for p, _ in known}) > 1:
        return list(known)
    return sorted(known, key=lambda k: rank(k[0]) or (0, 0), reverse=True)


def _is_blank_year(
    written: Sequence[HeaderCell], tokens: Sequence[str], notes: Sequence[int]
) -> bool:
    """끝의 두 숫자가 앞의 한 금액에 대한 증감액과 증감률인가. 그러면 다른 한 해는 빈 칸이다."""
    kinds = [(c.change, c.holds) for c in written]
    if (True, "rate") not in kinds or (False, "rate") in kinds or len(tokens) < 3:
        return False
    full = sum(1 for c in written if c.holds != "text")
    if (True, "") in kinds and any(len(tokens) - n >= full for n in notes[:2]):
        return False  # 칸이 모두 찬 행이다
    amounts = [n for t in tokens[:-2] if (n := parse_number(t))]
    change = parse_number(tokens[-2])
    if not amounts or not change:
        return False
    # 남은 금액이 지난해이면 그 금액이, 올해이면 증감액을 뺀 금액이 증감률의 분모다
    rate = abs(parse_number(tokens[-1].replace("%", "")) or 0)
    ratios = [abs(change / base) * 100 for a in amounts for base in (a, a - change) if base]
    return rate > 0 and any(abs(rate - r) <= 0.11 + 0.001 * r for r in ratios)


def _is_reversed(columns: Sequence[HeaderCell], tokens: Sequence[str], amounts: Assigned) -> bool:
    """두 해를 바꾸면 증감률이 맞는가. 기간 제목이 잘못 읽혔다는 뜻이다."""
    if len(amounts) != 2:
        return False
    swapped = [(amounts[0][0], amounts[1][1]), (amounts[1][0], amounts[0][1])]
    pairs = zip(columns, tokens, strict=True)
    return any(_agrees(c, t, swapped) for c, t in pairs if c.change and c.holds == "rate")


def _unit(value: float) -> float:
    """적힌 금액의 끝자리 크기 (정수면 1, '88.2'면 0.1)."""
    return next((10.0**-d for d in range(4) if abs(round(value, d) - value) < 1e-9), 1e-4)


def _is_near(token: str, value: float) -> bool:
    number = parse_number(token)
    return number is not None and abs(number - value) <= _unit(number)


def _is_growth(token: str, new: float, old: float, *, rate_only: bool) -> bool | None:
    """token이 old에서 new로 바뀐 금액이나 비율인가. 반올림 때문에 단정할 수 없으면 None."""
    percent = bool(PERCENT.match(token))
    number = parse_number(token.replace("%", ""))
    if number is None or token in {"-", "−", "–"}:
        return None  # '-'는 증감이 없다는 뜻인지 셀 수 없다는 뜻인지 모른다
    unsigned = token.startswith("▲")  # 늘었다는 뜻으로도 쓴다
    change, given = new - old, abs(number) if unsigned else number
    if unsigned:
        change = abs(change)
    if not rate_only and not percent:
        unit = min(_unit(new), _unit(old))
        # 천원 아래를 버리고 적으면 끝자리가 하나 다를 수 있다
        if abs(given - change) <= (1.01 * unit if abs(change) >= 20 * unit else unit / 10):
            return True
    if old == 0 or (old < 0 and new > 0) or (old > 0 and new < 0):
        return None  # 흑자·적자 전환의 증감률은 회사마다 다르게 적는다
    rate = change / abs(old) * 100
    digits = token.strip("()%").partition(".")[2]
    error = 1.01 * 10.0 ** -len(digits) if digits else 0.51
    rounding = 50 * (_unit(new) / abs(old) + abs(new) * _unit(old) / old**2)
    if abs(given - rate) <= error + min(rounding, 1.0):
        return True
    return None if abs(given - rate) <= error + 1.5 * rounding else False


def _is_compound(token: str, first: float, last: float, years: int) -> bool:
    """여러 해의 연평균 증가율(CAGR)인가."""
    number = parse_number(token.replace("%", ""))
    if number is None or first <= 0 or last <= 0:
        return False
    rate = (float((last / first) ** (1 / years)) - 1) * 100
    return bool(abs(number - rate) <= max(0.11, _unit(number)))


# ---------------------------------------------------------------------------
# 순서와 숫자 모양으로 맞추기
# ---------------------------------------------------------------------------


def _rate_among(tokens: Sequence[str]) -> bool:
    """'1,908,084 25.0'처럼 금액 사이에 소수로 적은 작은 수(증감률)가 섞였는가."""
    rates = [t for t in tokens if re.fullmatch(r"[(△▲\-]?\d{1,3}\.\d+\)?", t)]
    return 0 < len(rates) < len(tokens) or len(rates) == len(tokens) == 1


def _is_large(tokens: Sequence[str]) -> bool:
    return any(abs(parse_number(t) or 0) >= 10_000 for t in tokens)


def _maybe_note(tokens: Sequence[str]) -> bool:
    """첫 숫자가 주석 번호일 수 있는가: '4', 그리고 정수 금액 앞의 '3.1'."""
    amounts = [t for t in tokens[1:] if not PERCENT.match(t)]
    whole = not amounts or any("." not in t and parse_number(t) for t in amounts)
    return bool(SMALL.match(tokens[0]) or (_NOTE_DOT.match(tokens[0]) and whole))


def _in_columns(columns: Sequence[HeaderCell], tokens: Sequence[str]) -> Assigned | None:
    """숫자 수가 제목의 열 수와 같고 열마다 올 수 있는 숫자가 왔을 때의 기간별 금액."""
    if len(tokens) != len(columns):
        return None
    for c, t in zip(columns, tokens, strict=True):
        if c.period and PERCENT.match(t):
            return None
        if c.holds == "text" and not SMALL.match(t):
            return None
        if c.kind == "note" and not (SMALL.match(t) or _NOTE_DOT.match(t)):
            return None
        if c.holds == "rate" and "," in t and "." not in t and not PERCENT.match(t):
            return None  # '1,200,000'은 증감률이 아니다. 비율이 빠진 행이다
    if all(c.period for c in columns) and _is_large(tokens) and _rate_among(tokens):
        return None  # 빠진 금액 자리에 비율이 왔을 수 있다
    pairs = zip(columns, tokens, strict=True)
    return [(c.period, n) for c, t in pairs if c.period and (n := parse_number(t)) is not None]


def _is_change(tokens: Sequence[str]) -> bool:
    """셋째 숫자가 앞 두 금액의 차이인가 (제목에 없는 증감액 열)."""
    a, b, c = (abs(parse_number(t) or 0) for t in (*tokens, "", "", "")[:3])
    return c > 0 and abs(abs(a - b) - c) <= 1


def _ends_with_change(tokens: Sequence[str]) -> bool:
    """마지막 숫자가 앞 금액들의 차이인가. 빈 칸은 0으로 보고 뺀 값도 살핀다."""
    if not tokens:
        return False
    *amounts, change = (parse_number(t) or 0 for t in tokens)
    pairs = combinations([*amounts, 0], 2)
    return any(abs(abs(a - b) - abs(change)) <= 1 for a, b in pairs)


def _with_gaps(columns: Sequence[HeaderCell], tokens: Sequence[str]) -> Assigned | None:
    """비율 칸이 비었거나 제목에 없는 열이 있는 행. 금액이 기간마다 하나로 정해질 때만 준다."""
    periods = [HeaderCell(period=c.period) for c in columns if c.period]
    if any(PERCENT.match(t) for t in tokens) and len(periods) > 1 and SMALL.match(tokens[0]):
        return None  # 주석 번호일 수 있다
    if any(c.holds == "sum" for c in columns):
        return None  # 빈 해의 자리에 평균이 올 수 있다
    if columns[: len(periods)] == periods:
        fit = _without_rates(columns, periods, tokens)
        if fit is None and len(columns) == len(periods) > 1 and len(tokens) == 2 * len(periods):
            return _in_pairs(columns, tokens)
        return fit
    # 금액과 구성비가 번갈아 온다. 끝의 증감 열만 비었거나 '흑자전환'처럼 글로 적힌 행은 읽는다
    end = max(n for n, c in enumerate(columns) if c.period) + (1 if columns[0].period else 0)
    if not end < len(tokens) < len(columns):
        return None
    amounts = [t for c, t in zip(columns, tokens, strict=False) if c.period]
    if _rate_among(amounts) or (_has_change(columns) and _ends_with_change(amounts)):
        return None  # 한 해가 비어 증감액이나 증감률이 그 자리에 왔다
    return _in_columns(columns[: len(tokens)], tokens)


def _has_change(columns: Sequence[HeaderCell]) -> bool:
    """금액일 수 있는 증감 열이 있는가."""
    return any(c.kind == "skip" and not c.holds for c in columns)


def _without_rates(
    columns: Sequence[HeaderCell], periods: Sequence[HeaderCell], tokens: Sequence[str]
) -> Assigned | None:
    """기간 열 뒤에 증감 열이 오는 표에서 증감률이 빠졌거나 제목에 없는 백분율이 있는 행."""
    amounts = [t for t in tokens if not PERCENT.match(t)]
    percent = len(amounts) < len(tokens)
    change = _has_change(columns)
    if len(amounts) == len(periods):
        if _rate_among(amounts) and (not percent or _is_large(amounts)):
            return None
        if change and _ends_with_change(amounts):
            return None  # 한 해의 금액이 비고 증감액이 그 자리에 왔다
        return _in_columns(periods, amounts)
    kept = [c for c in columns if c.holds != "rate"]
    if change and (not _ends_with_change(amounts) or _ends_with_change(amounts[:-1])):
        return None
    if change or percent:
        return _in_columns(kept, amounts)
    return None


def _in_pairs(columns: Sequence[HeaderCell], tokens: Sequence[str]) -> Assigned | None:
    """제목에 없는 열이 기간마다 하나씩 더 있는 행: 금액과 구성비, 또는 세부와 합계."""
    if any(PERCENT.match(t) for t in tokens):
        shares = {n % 2 for n, t in enumerate(tokens) if PERCENT.match(t)}
        if len(shares) > 1 or not any(PERCENT.match(t) for t in tokens[: len(columns)]):
            return None  # '전기, 당기, 증감액, 증감률%'일 수 있다
        return _in_columns(columns, [t for n, t in enumerate(tokens) if n % 2 not in shares])
    if SMALL.match(tokens[0]) or _rate_among(tokens) or _is_change(tokens):
        return None
    numbers = [n for t in tokens if (n := parse_number(t)) is not None]
    totals = [_total(numbers[i : i + 2]) for i in range(0, len(numbers), 2)]
    if None in totals:
        return None
    return [(c.period, n) for c, n in zip(columns, totals, strict=True) if c.period]
