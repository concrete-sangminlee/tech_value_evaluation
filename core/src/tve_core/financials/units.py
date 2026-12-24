"""금액 단위 표시 읽기: '(단위: 천원)', '(단 위 : 백만원)', '(백만원)', '(단위: %)'."""

from __future__ import annotations

import re
from dataclasses import dataclass

from tve_engine.models import CurrencyUnit

from ..evidence.verify import compact

_WON = r"(?:십\s*억|백\s*만|천\s*만|천|만|억|조|K|M)?\s*(?:원|₩|￦|KRW)(?![가-힣])"
_SHORT = r"(?:십\s*억|백\s*만|천|억)(?=\s*(?:[)\],/]|$))"  # '(단위: 백만)'
_FOREIGN = (
    r"[천백만십억]*\s*(?:미국)?\s*(?:달러|불|엔|위안|유로)|(?:천|백만)?\s*(?:USD|US\$|JPY|EUR|CNY)"
)
_COUNT = r"%p?|퍼센트|won(?![A-Za-z])|(?!Unit|주당)[가-힣A-Za-z㎡]{1,4}"
# 'KRW million', 'million won', '(in thousands of Korean won)', 'KRW 1,000', "KRW'000"
_EN_WON = r"(?:KRW|(?:Korean\s*)?won(?![A-Za-z])|₩|￦|원)"
_EN_SCALE = (
    r"(?:(?:hundred|100)\s*millions?|billions?|bn|millions?|mill?|mln|mn|MM|M|thousands?|thous?|K"
    r"|1,000,000|1,000|['’]?000['’]?s?|B)(?![A-Za-z\d,])\.?"
)
_ENGLISH = (
    rf"(?:in\s+)?(?:{_EN_WON}\s*[,(]?\s*(?:in\s+)?{_EN_SCALE}|{_EN_SCALE}\s*(?:of\s+)?{_EN_WON}"
    r"(?![A-Za-z]))"
)
_EN_ALONE = r"(?:in\s+)?(?:hundred\s*millions?|billions?|millions?|mil|thousands?)(?![A-Za-z])"
_EN_ITEM = re.compile(rf"{_ENGLISH}|{_EN_ALONE}", re.IGNORECASE)
_EN_BRACKET = re.compile(rf"(?:amounts?\s+|expressed\s+|figures\s+)?{_ENGLISH}", re.IGNORECASE)
_EN_NAMES = (
    (re.compile(r"hundred|100\s*m", re.IGNORECASE), CurrencyUnit("억원")),
    (re.compile(r"b(?:illions?|n)?(?![a-z])", re.IGNORECASE), None),
    (
        re.compile(r"m(?:illions?|ill?|ln|n|m)?(?![a-z])|1,000,000", re.IGNORECASE),
        CurrencyUnit("백만원"),
    ),
    (re.compile(r"th|k(?!rw|orean)|000", re.IGNORECASE), CurrencyUnit("천원")),
)
_ITEM = rf"(?:{_ENGLISH}|{_EN_ALONE}|{_WON}|{_SHORT}|{_FOREIGN}|{_COUNT})"
# '(단위: 백만원, 주당이익: 원)', '(단위: 천원, 단 주당손익은 원)'. 표의 단위는 앞에 적힌 것이다
_PER_SHARE = (
    r"(?:\s*[,/·;]?\s*(?P<open>\()?\s*(?:단\s*,?\s*)?(?:1\s*)?주당\s*(?:순|경상|영업|계속사업)?(?:이익|손익|손실|금액|배당금)?"
    r"\s*(?:은|는)?\s*[:：]?\s*(?:원|₩|￦|KRW)(?(open)\s*\)))"
)
_WRITTEN = re.compile(
    rf"(?:금액\s*)?(?:단\s*위|單\s*位|Unit)\s*(?P<sep>[:：;=\-–]?)\s*"
    rf"(?P<items>{_ITEM}(?:\s*[,/·]\s*{_ITEM})*){_PER_SHARE}?",
    re.IGNORECASE,
)
_BRACKET = re.compile(r"[(\[]([^()\[\]]{1,40})[)\]]")
_ALONE = re.compile(
    r"(?:(?:기준|금액|통화)\s*[:：]?\s*)?(원|천\s*원|백\s*만\s*원|억\s*원)(?:\s*단위)?"
)
_WORD = re.compile(r"\s(원|천\s?원|백만\s?원|억\s?원|십억\s?원|%|명|개|건|주|배|회)$")
_NAMES = {u.value: u for u in CurrencyUnit} | {
    "₩": CurrencyUnit("원"),
    "￦": CurrencyUnit("원"),
    "KRW": CurrencyUnit("원"),
    "won": CurrencyUnit("원"),
    "Won": CurrencyUnit("원"),
    "천": CurrencyUnit("천원"),
    "백만": CurrencyUnit("백만원"),
    "억": CurrencyUnit("억원"),
}


_CURRENCY = {"₩", "￦", "KRW", "won", "Won"}


@dataclass(frozen=True)
class UnitMark:
    """글에 적힌 단위 표시 하나."""

    name: str  # 적힌 대로의 이름
    start: int
    end: int
    unit: CurrencyUnit | None  # 다루지 않는 단위이거나 금액이 아니면 None
    money: bool = True  # False면 %, 명처럼 금액이 아닌 단위만 적혀 있다
    alone: bool = False  # '단위'라는 말 없이 괄호 안에 단위만 적혀 있다


def find_unit(text: str) -> UnitMark | None:
    """'단위'라고 적은 표시를 먼저 찾고, 없으면 괄호 안에 금액 단위만 적은 표시를 찾는다."""
    for m in _WRITTEN.finditer(text):
        if english := _EN_ITEM.search(m["items"]):
            return UnitMark(english[0], m.start(), m.end(), _english_unit(english[0]))
        items = [compact(x) for x in re.split(r"[,/·]", m["items"])]
        known = [x for x in items if x in _NAMES]
        # '(단위: KRW, 백만원)', '₩, 백만원'은 통화와 배수를 나누어 적은 것이다
        found = next((x for x in known if x not in _CURRENCY), known[0] if known else None)
        if found == "KRW" and re.match(r"\s*['’]?[A-Za-z\d]", text[m.end() :]):
            return UnitMark(found, m.start(), m.end(), None)  # 뒤의 배수를 읽지 못했다
        if found:
            return UnitMark(found, m.start(), m.end(), _NAMES[found])
        other = next((x for x in items if re.fullmatch(rf"{_WON}|{_SHORT}|{_FOREIGN}", x)), None)
        if other:
            return UnitMark(other, m.start(), m.end(), None)
        # '단위 사업부'처럼 단위 표시가 아닌 말을 거르려고 ':'이나 '%'가 있을 때만 믿는다
        if m["sep"] or "%" in items[0]:
            return UnitMark(items[0], m.start(), m.end(), None, money=False)
    if _is_english(text):
        return UnitMark(text.strip(), 0, len(text), _english_unit(text), alone=True)
    for m in _BRACKET.finditer(text):
        if _is_english(m[1]):
            return UnitMark(m[1].strip(), m.start(), m.end(), _english_unit(m[1]), alone=True)
        for item in re.split(r"[,/·]", m[1]):
            if alone := _ALONE.fullmatch(item.strip()):
                name = compact(alone[1])
                return UnitMark(name, m.start(), m.end(), _NAMES[name], alone=True)
    return None


def _is_english(text: str) -> bool:
    """'(in millions of KRW)'처럼 영문 단위만 적은 글인가. '(1,000원)'은 금액이다."""
    return bool(re.search(r"[A-Za-z]", text) and _EN_BRACKET.fullmatch(text.strip()))


def _english_unit(name: str) -> CurrencyUnit | None:
    """'KRW million'의 단위. 'million'처럼 돈의 이름이 없거나 십억 단위이면 None."""
    if not re.search(_EN_WON, name, re.IGNORECASE):
        return None
    return next((unit for pattern, unit in _EN_NAMES if pattern.search(name)), None)


def find_units(text: str) -> list[UnitMark]:
    """글에 적힌 단위 표시 모두: '2025년(천원) 2024년(백만원)'."""
    out: list[UnitMark] = []
    while (m := find_unit(text)) is not None:
        out.append(m)
        text = text[: m.start] + text[m.end :]
    return out


def strip_unit(text: str) -> str:
    """단위 표시와 그것을 감싼 괄호를 뺀 글."""
    bare = text
    while (m := find_unit(bare)) is not None:
        bare = bare[: m.start] + bare[m.end :]
    if bare == text:
        return text
    return re.sub(r"\s{2,}", " ", re.sub(r"[(\[][\s,/·]*[)\]]", "", bare)).strip()


def split_unit_word(label: str) -> tuple[str, UnitMark | None]:
    """단위 열이 따로 있는 표의 '매출액 백만원'을 이름과 단위로 나눈다."""
    m = _WORD.search(label)
    if m is None:
        return label, None
    name = compact(m[1])
    unit = _NAMES.get(name)
    mark = UnitMark(name, m.start(), m.end(), unit, money=name.endswith("원"))
    return label[: m.start()], mark
