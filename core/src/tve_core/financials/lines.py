"""행 하나를 글에서 읽는 규칙: 재무제표 이름, 계정 이름과 숫자를 나누는 법."""

from __future__ import annotations

import re
from collections.abc import Iterable

from ..documents.models import Block
from ..evidence.verify import normalize
from .accounts import join_signs, parse_number
from .columns import amount_tokens
from .periods import CIRCLED, Period, one_period
from .units import strip_unit

_TEXT_NOTE = re.compile(r"\((?:주석|주)\s*[\d,\s]*\)|\(\s*\)")
LAST_NOTES = re.compile(r"(?<=\s)\d{1,2}(?:\s?,\s?\d{1,2})+$")
_BULLET_NUMBER = re.compile(r"^(?:\(\d{1,2}\)|\d{1,2}\))\s*(?=[가-힣A-Z])")
# 숫자 사이에 와도 다른 계정의 이름이 아닌 말
_REMARK_WORD = re.compile(
    r"(?:흑자|적자)?(?:전환|지속|축소|확대)|신규|해당|없음|해당없음|순증|순감|증가|감소|변동|이상|미만"
    r"|(?:천|백만|억)?원|주석.*|전년.*|전기.*|.*대비"
)


def section_key(block: Block) -> str:
    """표·시트를 구분하는 위치. 글줄이면 빈 문자열."""
    if block.cells is None:
        return ""
    locator = block.anchor.locator
    if locator.startswith("sheet:"):
        return locator.rpartition("!")[0]
    if locator.startswith("line:"):
        return "csv"  # 행마다 다른 표가 아니라 파일 전체가 한 표다
    return re.sub(r"r\d+$", "", locator)


def row_label(cells: Iterable[str]) -> str:
    """숫자나 기간이 나오기 전까지의 글. 병합된 칸은 같은 글이 반복되므로 한 번만 쓴다."""
    parts: list[str] = []
    for c in cells:
        if not c.strip():
            continue
        if parse_number(c) is not None or one_period(c) is not None:
            break
        if c not in parts:
            parts.append(c)
    return " ".join(parts)


def plain_line(text: str) -> str:
    """글줄 앞의 '①', '1)', '(1)'을 뗀 글. 그대로 두면 첫 금액으로 읽힌다."""
    return _BULLET_NUMBER.sub("", normalize(CIRCLED.sub(" ", text)))


def split_line(text: str) -> tuple[str, list[str]]:
    """글줄을 계정 이름과 금액 자리의 토큰으로 나눈다."""
    words = _words(text)
    start = next((n for n, w in enumerate(words) if amount_tokens([w])), len(words))
    return " ".join(words[:start]), amount_tokens(words[start:])


def _words(text: str) -> list[str]:
    return _TEXT_NOTE.sub(" ", join_signs(strip_unit(plain_line(text)))).split()


def segments(text: str) -> list[str]:
    """'매출채권 210,000 매입채무 90,000'처럼 이름과 금액이 되풀이되는 줄을 나눈다."""
    out: list[list[str]] = [[]]
    words = _words(text)
    for n, w in enumerate(words):
        numbered = bool(amount_tokens(out[-1])) and out[-1][0] not in amount_tokens(out[-1])
        name = re.search(r"[가-힣]{2}", w) and not _REMARK_WORD.fullmatch(w)
        if numbered and name and amount_tokens(words[n:]):
            out.append([])
        out[-1].append(w)
    return [" ".join(part) for part in out]


def as_period(cell: str) -> Period | None:
    if re.fullmatch(r"\(\s*\d+\s*\)", cell.strip()):
        return None  # '(2025)'는 음수다
    return one_period(strip_unit(normalize(cell)))
