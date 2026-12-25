"""자산과 부채를 좌우로 나란히 적은 재무상태표를 한 줄에 한 계정이 되도록 나눈다.

신문이나 홈페이지의 결산공고는 '계정과목 금액 계정과목 금액'처럼 같은 제목을 두 번 적고 왼쪽에 자산,
오른쪽에 부채와 자본을 적는다. 나눈 줄은 원래 줄의 일부이고 위치도 그대로다.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from ..documents.models import Block
from ..evidence.verify import compact

_LEAD = re.compile(r"(?:계정)?과목|계정(?:명)?|자산|차변")
_AMOUNT = r"[(△▲\-]?\d{1,3}(?:,\d{3})+\)?"
# 금액 뒤에 새 이름이 오는 자리: '유동자산 141,456 Ⅰ 유동부채', '807,566 3.미지급비용'
_NEXT_NAME = re.compile(
    rf"(?<=\s)(?P<amount>{_AMOUNT}|-)\s+"
    r"(?=(?:[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩIVX]{1,4}[\s.]|\(?\d{1,2}[.)]|[가-힣①-⑳]))"
)


_BOTH_SPANS = re.compile(
    r"(당\s*기\s*\(?.*?\d{4}\s*년.*?(?:현재|까지))\s+(전\s*기\s*\(?.*?\d{4}\s*년.*(?:현재|까지))\s*$"
)


def split_spans(blocks: Sequence[Block]) -> list[Block]:
    """'당기(제17기) 2024년 … 현재 전기(제16기) 2023년 … 현재'처럼 한 줄에 적은 두 기간을 나눈다."""
    out: list[Block] = []
    for b in blocks:
        m = _BOTH_SPANS.match(b.text.strip()) if b.cells is None else None
        out.extend([_text(b, [m[1]]), _text(b, [m[2]])] if m else [b])
    return out


def split_sides(blocks: Sequence[Block]) -> list[Block]:
    """제목이 좌우로 되풀이되는 표의 행을 왼쪽과 오른쪽으로 나눈다. 다른 줄은 그대로 둔다."""
    out: list[Block] = []
    right: list[Block] = []  # 표가 끝나면 왼쪽 뒤에 잇는다
    key, plain = "", 0
    for b in blocks:
        where = _table_of(b)
        head = _halves(b)
        if head is not None:
            out.extend(right)
            right, key, plain = [], where, 0
            out.append(head)
            continue
        if not key:
            out.append(b)
            continue
        parts = _split(b) if where == key else None
        if parts is None:
            if where != key or not re.search(r"\d,\d{3}", b.text):
                out.extend(right)  # 표가 끝난 뒤의 글보다 오른쪽 값이 뒤에 오지 않게 한다
                right, plain = [], plain + 1
            key = "" if where != key or plain > _MOST_PLAIN else key
            out.append(b)
            continue
        plain = 0
        out.append(parts[0])
        right.append(parts[1])
    return [b for b in (*out, *right) if b.text.strip()]


_MOST_PLAIN = 5  # 금액이 없는 줄이 이만큼 이어지면 표가 끝난 것이다


def _table_of(b: Block) -> str:
    if b.cells is None:
        return f"{b.anchor.page}"
    if b.anchor.locator.startswith("line:"):
        return "csv"  # 파일 전체가 한 표다
    return re.sub(r"(?:r\d+|[A-Z]+\d+.*)$", "", b.anchor.locator)


def _halves(b: Block) -> Block | None:
    """'계정과목 금액 계정과목 금액'처럼 앞뒤가 같은 제목이면 그 왼쪽 반."""
    if b.cells is not None:
        n = len(b.cells) // 2
        left, right = b.cells[:n], b.cells[n:]
        same = [compact(c) for c in left] == [compact(c) for c in right]
        if len(b.cells) % 2 or n < 2 or not same or not _LEAD.fullmatch(compact(left[0])):
            return None
        return _cells(b, left)
    text = compact(b.text)
    n = len(text) // 2
    if len(text) % 2 or text[:n] != text[n:] or not re.match(rf"(?:{_LEAD.pattern})금액", text):
        return None
    words = b.text.split()
    for at in range(1, len(words)):
        if compact(" ".join(words[:at])) == text[:n]:
            return _text(b, words[:at])
    return None


def _split(b: Block) -> tuple[Block, Block] | None:
    if b.cells is not None:
        n = len(b.cells) // 2
        return None if len(b.cells) % 2 else (_cells(b, b.cells[:n]), _cells(b, b.cells[n:]))
    m = _NEXT_NAME.search(b.text)
    if m is None:
        return None
    return _text(b, [b.text[: m.end("amount")]]), _text(b, [b.text[m.end("amount") :].strip()])


def _cells(b: Block, cells: Sequence[str]) -> Block:
    text = " ".join(c for c in cells if c)
    return b.model_copy(update={"cells": list(cells), "text": text})


def _text(b: Block, words: Sequence[str]) -> Block:
    return b.model_copy(update={"text": " ".join(words)})
