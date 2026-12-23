"""행 하나를 글에서 읽는 규칙: 금액 단위와 재무제표 이름, 계정 이름과 숫자를 나누는 법."""

from __future__ import annotations

import re
from collections.abc import Iterable

from ..documents.models import Block
from ..evidence.verify import compact, normalize
from .accounts import ENUM_PREFIX, join_signs, parse_number
from .columns import amount_tokens
from .periods import Period, one_period

UNIT = re.compile(r"단위\s*[:：]?\s*(원|천\s*원|백만\s*원|억\s*원)")
OTHER_UNIT = re.compile(
    r"단위\s*[:：]?\s*((?:십억|만|조)\s*원|[천백만십억\s]*(?:미국)?\s*(?:달러|불|엔|위안|유로)"
    r"|(?:천|백만)?\s*(?:USD|US\$|JPY|EUR|CNY))"
)
CELL_UNIT = re.compile(r"[(\[]\s*(원|천원|백만원|억원)\s*[)\]]")
_TEXT_NOTE = re.compile(r"\((?:주석|주)\s*[\d,\s]*\)|\(\s*\)")
LAST_NOTES = re.compile(r"(?<=\s)\d{1,2}(?:\s?,\s?\d{1,2})+$")
_STATEMENT_TITLE = re.compile(
    r"(?:요약|연결|별도|개별|중간)*"
    r"(재무상태표|대차대조표|(?:포괄)?손익계산서|현금흐름표|자본변동표|제조원가명세서)"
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


def strip_unit(text: str) -> str:
    """단위 표시와 그것을 감싼 괄호를 뺀 글."""
    bare = CELL_UNIT.sub("", UNIT.sub("", OTHER_UNIT.sub("", text)))
    return text if bare == text else re.sub(r"[(\[][\s,]*[)\]]", "", bare).strip()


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


def split_line(text: str) -> tuple[str, list[str]]:
    """글줄을 계정 이름과 금액 자리의 토큰으로 나눈다."""
    words = _TEXT_NOTE.sub(" ", join_signs(strip_unit(normalize(text)))).split()
    start = next((n for n, w in enumerate(words) if amount_tokens([w])), len(words))
    return " ".join(words[:start]), amount_tokens(words[start:])


def statement_title(text: str) -> str | None:
    bare = ENUM_PREFIX.sub("", compact(strip_unit(text)).strip("()[]<>-."))
    m = _STATEMENT_TITLE.fullmatch(bare)
    return m.group(1) if m else None


def as_period(cell: str) -> Period | None:
    if re.fullmatch(r"\(\s*\d+\s*\)", cell.strip()):
        return None  # '(2025)'는 음수다
    return one_period(strip_unit(normalize(cell)))
