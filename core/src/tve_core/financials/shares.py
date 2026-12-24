"""글줄 표의 둘째 제목 줄 '금액 구성비 금액 구성비', '금액 비율'이 어느 열을 나눈 것인지 정한다."""

from __future__ import annotations

from collections.abc import Sequence

from .periods import HeaderCell, scan_header

_SHARE = HeaderCell(kind="skip", holds="rate")
_AMOUNT_CHANGE = HeaderCell(kind="skip", change=True)
_RATE_CHANGE = HeaderCell(kind="skip", holds="rate", change=True)


def is_change_line(text: str) -> bool:
    """'증감', '전기대비 증감'만 적힌 줄인가. 병합된 제목은 연도 줄보다 위에 나오기도 한다."""
    scanned = scan_header(text) or []
    return len(scanned) == 1 and scanned[0].change and scanned[0].holds == ""


def with_change(cells: Sequence[HeaderCell]) -> list[HeaderCell]:
    """연도 뒤에 증감액과 증감률 열을 더한 제목. 끝의 비고와 주석 열은 그 뒤에 둔다."""
    last = max(n for n, c in enumerate(cells) if c.period) + 1
    return [*cells[:last], _AMOUNT_CHANGE, _RATE_CHANGE, *cells[last:]]


def _is_split(scanned: Sequence[HeaderCell]) -> bool:
    """'금액 비율', '증감액 증감률', '비율 금액'처럼 증감이 나뉜 두 열인가."""
    return sorted(c.holds for c in scanned) == ["", "rate"] and all(
        c.period is None and c.kind in ("word", "skip") for c in scanned
    )


def _split_change(
    cells: Sequence[HeaderCell], scanned: Sequence[HeaderCell], above: bool
) -> list[HeaderCell] | None:
    """'증감' 한 열 아래의 '금액 비율' 줄이면 그 열을 두 열로 나눈 제목."""
    if not _is_split(scanned):
        return None
    pair = [_AMOUNT_CHANGE if c.holds == "" else _RATE_CHANGE for c in scanned]
    at = [n for n, c in enumerate(cells) if c.change]
    if len(at) == 1 and cells[at[0]].holds == "":
        return [*cells[: at[0]], *pair, *cells[at[0] + 1 :]]
    if at or not above:
        return None
    last = max(n for n, c in enumerate(cells) if c.period) + 1
    return [*cells[:last], *pair, *cells[last:]]


def shared_columns(
    cells: Sequence[HeaderCell], scanned: Sequence[HeaderCell], above: bool
) -> list[HeaderCell] | None:
    """둘째 줄에 적힌 구성비와 증감의 열을 더한 제목. 둘째 줄이 제목을 바꾸지 않으면 None.

    above는 연도 줄 위에 '증감'이 홀로 적혀 있었다는 뜻이다. '금액' 열이 기간보다 많아 짝을 알 수
    없으면 빈 목록을 돌려준다.
    """
    if (count := sum(1 for c in cells if c.period)) == 0:
        return None
    scanned = [c for c in scanned if c.holds != "label" and c.kind != "note"]
    plain = [c for c in scanned if c.holds != "text"]
    if (count > 1 or above) and (split := _split_change(cells, plain, above)):
        return split
    kinds, more = [c.kind for c in scanned[: 2 * count]], scanned[2 * count :]
    rates = [c for c in plain if c.kind == "skip" and c.holds == "rate" and not c.change]
    if kinds == ["word", "skip"] * count:
        pairs = [[c, _SHARE] if c.period else [c] for c in cells]
    elif kinds == ["skip", "word"] * count:
        pairs = [[_SHARE, c] if c.period else [c] for c in cells]
    elif count > 1 and len(rates) == len(plain) == count:
        # '실적 % 실적 %', '구성비 구성비'
        pairs, more = [[c, _SHARE] if c.period else [c] for c in cells], []
    else:
        return None
    columns = [c for pair in pairs for c in pair]
    changes = any(c.kind == "skip" and c.holds != "text" for c in cells)
    if any(c.kind == "word" for c in more) and not (changes or above):
        return []  # 제목에 적힌 기간보다 '금액' 열이 많다
    if more:  # '증감' 아래에 '금액 비율'처럼 다시 나뉜 열
        last = max(n for n, c in enumerate(columns) if c.period or c is _SHARE)
        remark = [c for c in columns[last + 1 :] if c.holds == "text"]
        below = [
            HeaderCell(kind="skip", holds=c.holds if c.kind == "skip" else "", change=True)
            for c in more
            if c.holds != "text"
        ]
        columns = [*columns[: last + 1], *below, *remark]
    return columns


def with_left_note(cells: Sequence[HeaderCell]) -> list[HeaderCell]:
    """연도 앞의 '비고' 열에 적힌 숫자는 주석 번호다."""
    first = next((n for n, c in enumerate(cells) if c.period), 0)
    return [
        HeaderCell(kind="note") if n < first and c.holds == "text" else c
        for n, c in enumerate(cells)
    ]
