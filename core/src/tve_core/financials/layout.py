"""한 줄에 두 표가 나란하거나 행과 열이 바뀐 표를 위에서 아래로 읽는 차례로 고쳐 놓는다.

'과목 | 2025년 | 2024년 | 과목 | 2025년 | 2024년'은 왼쪽 표와 오른쪽 표로 나누고, '연도 | 매출액 |
매출원가'처럼 해마다 한 행인 표는 해마다 한 표로 바꾼다. 원문 위치와 행 원문은 그대로 둔다.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from itertools import groupby

from ..documents.models import Block
from ..evidence.verify import compact, normalize
from .accounts import label_part, match_account, parse_number
from .captions import halves, statement_title
from .lines import as_period, section_key, segments
from .notes import cell_mark, is_state_label
from .periods import is_lead_word, scan_header
from .title_rows import title_row
from .units import find_unit, strip_unit

_SIDE = re.compile(r"(?:계정)?과목|구분|항목|계정|자산|부채|자본|부채(?:및|와|·)자본|차변|대변")
_SIDE_WORD = (
    r"(?:(?:계\s*정\s*)?과\s*목|구\s*분|항\s*목|자\s*산|부\s*채(?:\s*(?:및|와)\s*자\s*본)?|자\s*본)"
)
_TEXT_SIDES = re.compile(rf"({_SIDE_WORD})\s+(\S.*?)\s+({_SIDE_WORD})\s+(\S.*)")


def arranged(blocks: Sequence[Block]) -> list[Block]:
    """읽기 쉬운 차례로 고친 블록."""
    out: list[Block] = []
    for key, group in groupby(blocks, section_key):
        rows = list(group)
        out.extend(_tables(rows) if key else _lines(rows))
    return out


# ----- 좌우로 놓인 두 표 -----


def _merged(row: Block) -> Block:
    """가로로 병합해 같은 글이 칸마다 되풀이된 행을 한 칸으로 줄인다: 회사 이름이나 표의 제목."""
    cells = [c.strip() for c in row.cells or ()]
    if len(cells) < 2 or len(set(cells)) > 1 or not cells[0]:
        return row
    if parse_number(cells[0]) is not None or as_period(cells[0]) or is_lead_word(cells[0]):
        return row
    blank = ("",) * (len(cells) - 1)
    return row.model_copy(update={"text": cells[0], "cells": (cells[0], *blank)})


def _open_corners(rows: list[Block]) -> list[Block]:
    """두 줄 제목에서 되풀이된 '구분'을 비운다. DOCX는 세로로 병합한 칸의 글이 행마다 나온다."""
    out: list[Block] = []
    for n, row in enumerate(rows):
        cells, above = row.cells or (), (rows[n - 1].cells or ()) if n else ()
        first = cells[0] if cells else ""
        again = is_lead_word(first) and above[:1] and compact(above[0]) == compact(first)
        if again and [compact(c) for c in cells] != [compact(c) for c in above]:
            same = compact(first)
            left = next((i for i, c in enumerate(cells) if compact(c) != same), len(cells))
            row = row.model_copy(update={"cells": ("",) * left + tuple(cells[left:])})
        out.append(row)
    return out


def _tables(rows: list[Block]) -> list[Block]:
    rows = _open_corners([title_row(_merged(row)) for row in rows])
    out: list[Block] = []
    right: list[Block] = []
    at = 0
    accounts: dict[int, str] = {}
    titles: Sequence[str] = ()  # 해마다 한 행인 표의 제목 행
    for i, row in enumerate(rows):
        cells = row.cells or ()
        filled = [n for n, c in enumerate(cells) if c.strip()]
        if accounts and (year := _one_year(row, accounts, titles)):
            out.extend(year)
            continue
        accounts = _account_columns(cells)
        if accounts and i + 1 < len(rows) and _one_year(rows[i + 1], accounts, cells):
            titles = cells
            continue  # 해마다 한 행인 표의 제목
        accounts = {}
        found = _side(rows, i)
        header = bool(found) or _is_header(cells)
        if header or (len(filled) == 1 and statement_title(row.text)):
            out, right, at = [*out, *right], [], found
            if found:
                out, right = _split_titles(out, found)
        if at and len(filled) > 1:
            # '자산 | 금액 | 부채 및 자본 | 금액'의 왼쪽 이름 열도 과목이다
            left = (
                ("과목", *cells[1:at])
                if header and _SIDE.fullmatch(compact(cells[0]))
                else cells[:at]
            )
            out.append(row.model_copy(update={"cells": left}))
            if any(c.strip() for c in cells[at:]):
                title = ("과목", *cells[at + 1 :]) if header else cells[at:]
                right.append(row.model_copy(update={"cells": title}))
        else:
            out.append(row)
    return [*out, *right]


def _split_titles(out: list[Block], at: int) -> tuple[list[Block], list[Block]]:
    """나란한 두 표 바로 위의 '당사 | … | 경쟁사' 줄을 두 표에 나누어 준다."""
    first = len(out)
    while first and len(out) - first < 4 and _is_title_row(out[first - 1]):
        first -= 1
    left: list[Block] = []
    right: list[Block] = []
    for row in out[first:]:
        cells = row.cells or ()
        parts = [list(dict.fromkeys(c for c in p if c.strip())) for p in (cells[:at], cells[at:])]
        only_unit = bool(parts[1]) and not strip_unit(" ".join(parts[1])).strip("()[] ")
        both = parts[0] == parts[1]
        if not parts[1] or both or (only_unit and not find_unit(" ".join(parts[0]))):
            left.append(row)  # 두 표에 함께 걸리는 제목과 단위
            continue
        for part, side in zip(parts, (left, right), strict=True):
            if part:
                cut = {"text": " ".join(part), "cells": (*part, "")}
                side.append(row.model_copy(update=cut))
    if right and not any(find_unit(r.text) for r in right):
        right.extend(r for r in left if find_unit(r.text))  # 단위는 두 표에 함께 걸린다
    return [*out[:first], *left], right


def _is_title_row(row: Block) -> bool:
    cells = dict.fromkeys(c for c in row.cells or () if c.strip())
    if not cells or any(parse_number(c) is not None or match_account(c) for c in cells):
        return False
    return len(cells) < 3 or not any(as_period(c) for c in cells)  # '2025년 결산 | 2025년 추정'


def _is_header(cells: Sequence[str]) -> bool:
    return any(as_period(c) for c in cells[1:]) and is_lead_word(cells[0])


def _side(rows: list[Block], i: int) -> int:
    """오른쪽 표가 시작하는 열. 같은 열 제목이 이름 열을 사이에 두고 되풀이될 때만 준다."""
    cells = [compact(c) for c in rows[i].cells or ()]
    if any(match_account(c) for c in cells):
        return 0
    for at in range(2, len(cells) - 1):
        left = [c for c in cells[1:at] if c]
        if not left or left != [c for c in cells[at + 1 :] if c][: len(left)]:
            continue
        if not any(as_period(c) or c == "금액" for c in left):
            continue
        if _SIDE.fullmatch(cells[at]) or statement_title(cells[at]):
            return at
        names = [(b.cells or ())[at : at + 1] for b in rows[i + 1 : i + 8]]
        if (not cells[at] or scan_header(cells[at]) is None) and (
            sum(1 for n in names if n and match_account(n[0])) > 0
        ):
            return at
    return 0


# ----- 해마다 한 행인 표 -----

_PLAIN_STATE = re.compile(
    r"당사|자사|실적치?|결산|확정|감사|미감사|연간|완료|(?:감사|결산|실적)필?|합계|전체"
)


def _account_columns(cells: Sequence[str]) -> dict[int, str]:
    """'연도 | 매출액 | 매출원가' 제목이면 열마다의 계정 이름."""
    bare = {n: _plain_name(c) for n, c in enumerate(cells) if n}
    names = {n: cells[n] for n, c in bare.items() if match_account(c) and not label_part(c)}
    numbers = any(parse_number(c) is not None for c in cells)
    return names if len(names) > 1 and not numbers else {}


def _plain_name(cell: str) -> str:
    """'매출액(천원)'의 단위를 뗀 이름. '매출액(%)'처럼 금액이 아니면 그대로 둔다."""
    mark = find_unit(cell)
    return strip_unit(cell) if mark and mark.money else cell


def _one_year(row: Block, accounts: dict[int, str], titles: Sequence[str]) -> list[Block]:
    """한 해의 행을 '과목 | 2025년'과 '매출액 | 1,500' 행들로 바꾼다.

    해 옆의 '실적', '추정'이나 비고의 '9월 누적'은 그 해의 표시로 옮긴다. 순번이나 인원처럼 숫자만
    적힌 열은 건너뛰고, 뜻을 모르는 글이 있으면 회사나 제품마다의 행일 수 있어 바꾸지 않는다.
    """
    cells = [normalize(c) for c in row.cells or ()]
    lead = {n: c for n, c in enumerate(cells[: min(accounts)]) if c}
    years = {
        n: p for n, c in lead.items() if (p := as_period(c)) and (p.year or p.term or p.relative)
    }
    if len(years) != 1:
        return []
    at = next(iter(years))
    marks: list[str] = []
    for n, c in lead.items():
        if n == at or compact(c) == compact(cells[at]) or parse_number(c) is not None:
            continue
        if mark := cell_mark(c):
            marks.append(mark)
        elif not _PLAIN_STATE.fullmatch(compact(c)):
            return []
    remarks = [
        cells[n]
        for n, title in enumerate(titles)
        if min(accounts) < n < len(cells)
        and n not in accounts
        and is_state_label(title)
        and cells[n]
    ]
    known = [mark for r in remarks if (mark := cell_mark(r))]
    period = " ".join(dict.fromkeys([cells[at], *marks, *known]))
    pairs = [("과목", period if as_period(period) else cells[at])] + [
        (name, cells[n]) for n, name in accounts.items() if n < len(cells) and cells[n]
    ]
    return [row.model_copy(update={"cells": pair}) for pair in pairs]


# ----- 글줄 -----


def _lines(rows: list[Block]) -> list[Block]:
    out: list[Block] = []
    sides = False
    right: list[Block] = []  # 오른쪽 표의 주인이 다르면 왼쪽 표를 다 적은 뒤에 적는다
    rows = [title_row(row) for row in rows]
    for n, row in enumerate(rows):
        text = normalize(row.text)
        m = _TEXT_SIDES.fullmatch(text)
        if m and compact(m[2]) == compact(m[4]) and scan_header(m[2]):
            sides = True
            out.extend(right)
            right = []
            for back in (1, 2):
                owners = halves(rows[n - back].text) if back <= n and len(out) >= back else None
                if owners:
                    out[-back] = out[-back].model_copy(update={"text": owners[0]})
                    right = [rows[n - back].model_copy(update={"text": owners[1]})]
                    right.append(row.model_copy(update={"text": f"과목 {m[4]}"}))
                    break
            out.append(row.model_copy(update={"text": f"과목 {m[2]}"}))
            continue
        if statement_title(text) or (scan_header(text) and is_lead_word(text.split()[0])):
            sides = False
        if not sides and right:
            out.extend(right)
            right = []
        parts = segments(text) if sides else []
        if right and len(parts) == 2:
            out.append(row.model_copy(update={"text": parts[0]}))
            right.append(row.model_copy(update={"text": parts[1]}))
        elif len(parts) > 1:
            out.extend(row.model_copy(update={"text": p}) for p in parts)
        else:
            out.append(row)
    return [*out, *right]
