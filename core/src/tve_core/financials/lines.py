"""행 하나를 글에서 읽는 규칙: 재무제표 이름, 계정 이름과 숫자를 나누는 법."""

from __future__ import annotations

import re
from collections.abc import Iterable

from ..documents.models import Block
from ..evidence.verify import compact, normalize
from .accounts import join_signs, match_account, parse_number
from .columns import amount_tokens
from .periods import Period, one_period
from .spelling import CIRCLED
from .units import strip_unit

_TEXT_NOTE = re.compile(r"\((?:주석?|註|Notes?|\*)\s*[\d,.\s]*\)|\(\s*\)", re.IGNORECASE)
# 글자를 벌려 쓴 줄이나 문자 인식 결과에서 쉼표 앞뒤가 벌어진 금액: '1 ,520,000', '905, 000'
_GAP_BEFORE = re.compile(r"(?<=\d)\s+,(?=\d{3}(?!\d))")
_GAP_AFTER = re.compile(r"(?<![\d,.])((?:\d{1,3},)*\d{3}),\s+(?=\d{3}(?:,\d{3})*(?![\d,]))")
_CODE_FIRST = re.compile(r"^\d{1,6}\s+(?=[가-힣ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ])")  # '401 매출액 1,500,000'
_NOTE_WORD = re.compile(
    r"[(\[]?(?:주석?|註|Notes?|\*)?\d{1,2}(?:[,.~∼\-]\d{1,2})*(?:\([가-힣\d]\))?[)\]]?",
    re.IGNORECASE,
)
_CUT_AMOUNT = re.compile(r"\d{1,3},\d{3}|\d{3},$|^,\d|\d(?:원|천원|백만원|억원?)$|[₩￦\\]\d")
# 금액에 붙여 적은 구성비 '1,500,000(100.0%)', '1,500,000(100)'
_SHARE_AFTER = re.compile(
    r"(?:(?<=\d,\d{3})|(?<=\d{4}\))|(?<=,\d{3}\)))\((\d{1,3}(?:\.\d+)?)\s*%?\)(?=\s|$)"
)
_UNIT_AFTER = re.compile(r"(?<=\d)\)?(천원|백만원|억원|원)(?=\s|$)")
_AMOUNT_LIKE = re.compile(r"(?<!\S)[(△▲\-]*\d[\d,.]*")
# 두 줄에 나뉜 이름의 첫 줄이면 다른 계정이 되는 말: '계속영업' / '영업이익'
_FIRST_PART = re.compile(r"(?:계속|중단)영업|매각예정|비|법인세(?:비용)?차감[전후]|장기성?")
LAST_NOTES = re.compile(r"(?<=\s)\d{1,2}(?:\s?,\s?\d{1,2})+$")
_BULLET_NUMBER = re.compile(r"^(?:\(\d{1,2}\)|\d{1,2}\))\s*(?=[가-힣A-Z])")
_DASHED_NAME = re.compile(r"^\s*[\-·•◦○●□■▶]\s*(?=[가-힣\[(])")  # '- 매출액 1,500,000'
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
    line = _BULLET_NUMBER.sub("", _DASHED_NAME.sub("", normalize(CIRCLED.sub(" ", text))))
    return _CODE_FIRST.sub("", line)


def split_line(text: str) -> tuple[str, list[str]]:
    """글줄을 계정 이름과 금액 자리의 토큰으로 나눈다."""
    words = _words(text)
    start = next((n for n, w in enumerate(words) if amount_tokens([w])), len(words))
    return " ".join(words[:start]), amount_tokens(words[start:])


def broken_name(above: str, label: str) -> tuple[str, str]:
    """이름이 두 줄에 나뉘어 적힌 행이면 그 계정과 까닭.

    '판매비와' 아래의 '관리비', '계속영업' 아래의 '영업이익'은 윗줄까지 읽어야 뜻을 안다.
    """
    first, account = compact(above), match_account(label) if label else None
    if not first or re.search(r"\d", first):
        return "", ""
    if account:
        named = _FIRST_PART.fullmatch(first)
        return (account, f"윗줄의 '{first}'까지 이름이면 다른 계정이어서") if named else ("", "")
    whole = match_account(above + label) or match_account(f"{above} {label}")
    return (whole, "이름이 두 줄에 나뉘어 적혀 있어") if whole else ("", "")


def is_note_word(word: str) -> bool:
    """'5,6', '주4', '(3)'처럼 주석 번호로 보이는 글인가."""
    return _NOTE_WORD.fullmatch(word) is not None


def unread_pieces(text: str) -> list[str]:
    """계정 행에서 숫자로 읽지 못한 조각. 있으면 남은 숫자가 어느 해의 것인지 알 수 없다."""
    words = _words(text)
    start = next((n for n, w in enumerate(words) if amount_tokens([w])), len(words))
    before, after = words[:start], words[start:]
    out = [w for w in before if _CUT_AMOUNT.search(w) and one_period(w) is None]
    if (
        before
        and re.search(r"\d,$", before[-1])
        and after
        and not re.fullmatch(r"\d{1,2}", after[0])
    ):
        out.append(before[-1])
    known = amount_tokens(after)
    last = max((n for n, w in enumerate(after) if w in known), default=-1)
    for n, w in enumerate(after):
        if n > last and re.search(r"[가-힣]", w) and not _CUT_AMOUNT.search(w):
            continue  # 금액을 모두 적은 뒤의 '2025년 신규 계약 3건'
        if w not in known and re.search(r"\d", w) and not is_note_word(w):
            out.append(w)
    return list(dict.fromkeys(out))


def _words(text: str) -> list[str]:
    line = _SHARE_AFTER.sub(r" (\1%)", strip_unit(plain_line(text)))
    return joined(_TEXT_NOTE.sub(" ", join_signs(line))).split()


def attached_unit(text: str) -> tuple[str, str]:
    """'매출액 1,500,000천원 1,200,000천원'에서 뗀 글과 단위. 금액마다 단위가 다르면 그대로 둔다."""
    found = _UNIT_AFTER.findall(text)
    if len(set(found)) != 1 or len(found) != len(_AMOUNT_LIKE.findall(text)):
        return text, ""
    return _UNIT_AFTER.sub("", text), found[0]


def joined(text: str) -> str:
    """쉼표 앞뒤가 벌어진 금액 '1 ,520,000'을 붙인 글."""
    return _GAP_AFTER.sub(r"\1,", _GAP_BEFORE.sub(",", text))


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
