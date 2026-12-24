"""기간 제목의 여러 표기를 하나로 고치기.

"'25 | '24", '10기 9기', '24A 25A', '2025년(10기)'는 한 칸만 보면 연도인지 알 수 없지만,
해가 이어지는 칸이 나란하면 분명하다. 풀지 못하는 줄에 기간이 둘 이상 적혀 있는지도 여기서 센다.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from itertools import pairwise

from ..evidence.verify import normalize

# 계산식이나 순번으로 붙인 표시: '2025년 ①'
CIRCLED = re.compile("[\u2460-\u2487\u24d0-\u24ff\u2776-\u2793\u3251-\u325f\u32b1-\u32bf]")
# '2025년1)'처럼 연도 뒤에 붙은 각주 번호
_YEAR_NOTE = re.compile(
    r"(\d{4}\s*(?:년도?|[./\-]\s*\d{1,2}\s*[./\-]\s*\d{1,2}\s*)|기말?)\s*\d{1,2}\)"
)
_TERM_BESIDE = re.compile(r"(?<=[년\d])\s*\(\s*(\d{1,3}\s*기말?)\s*\)")  # '2025년(10기)'
# 나란히 있고 해가 하나씩 이어질 때만 연도나 기수로 보는 표기와 고쳐 쓴 모습
_RUNS = (
    (re.compile(r"(?<![\w.,])'(\d{2})(?![\w.,/%\-]|\s*(?:년|\d))"), "20{0}년"),
    (re.compile(r"(?<![\w.,'])'?(\d{2})(?=[AEFP](?![A-Za-z\d]))"), "20{0}"),
    (re.compile(r"(?<![제\w.,(])(?<!제\s)(\d{1,3})(?=\s*기(?![가-힣]))"), "제{0}"),
)
# '24.12', '25.6': 비율일 수도 있으므로 앞에 제목의 첫머리만 있고 해가 이어질 때 연도와 월로 본다
_SHORT_MONTH = re.compile(r"'?([1-4]\d)[./](0?[1-9]|1[0-2])(?=월|말|\(|$)")
_TITLE_LEAD = re.compile(
    r"(?:계\s*정\s*)?(?:과\s*목|항\s*목|구\s*분|계\s*정(?:\s*명)?|내\s*역)?(?:\s*(?:주\s*석|비\s*고))?"
    r"|(?:요\s*약|주\s*요)?\s*(?:손\s*익|재\s*무(?:\s*상\s*태)?|실\s*적)(?:\s*현\s*황|\s*계\s*산\s*서|\s*표)?"
)
_BARE_PAIR = re.compile(r"\d{2}(?:\s+\d{2})+")
# 양쪽 맞춤으로 글자가 벌어진 '2 0 2 5 년', '제 1 0 기'
_SPACED_YEAR = re.compile(r"(?<![\d.,])(2) (0) (\d) (\d)(?=\s*(?:년|$|2 0 \d \d|[.(]))")
_SPACED_TERM = re.compile(r"(?<=제) (\d) (\d)(?=\s*기)")
# 표기를 가리지 않고 기간 하나를 적은 것으로 보이는 조각
_PERIOD_PIECE = re.compile(
    r"(?<![\d.,])(?:19|20)\d{2}(?![\d,])(?:\s*(?:년도?|[./\-]))?(?:\s*\d{1,2}\s*[월./\-])?"
    r"|'\d{2}(?!\d)|(?<![\d.,'])[1-4]\d\.\s?\d{1,2}\.\s?\d{1,2}(?![\d,])|(?<![\d.,])[1-4]\d\s*년|(?:제\s*)?(?<![\d.,])\d{1,3}\s*기(?![가-힣])"
    r"|(?<!\d)\d{2}[.\s]?[1-4]\s?Q|[1-4]\s?Q\s?'?\d{2}|Q[1-4]\s?'?\d{2}|[12]\s?H\s?'?\d{2}"
    r"|[FC]Y\s*'?\d{2}|(?<![\d.,])\d{2}[AEFP](?![A-Za-z\d])"
    r"|(?<![가-힣])(?:당|전|전전)(?:기|분기|반기|년도?)(?![가-힣])|\b[YNDT](?:\s?-\s?\d)?\s?년?(?=\s|$)",
    re.IGNORECASE,
)


_LONG_LEAD = re.compile(
    r"^(?:(?:주요|재무|요약)\s*(?:재무\s*)?(?:계정\s*과목|계정|과목|항목)|요약\s*재무\s*정보)(?=\s|$)"
)


def title_texts(cells: Sequence[str]) -> list[str]:
    """제목 행의 칸들에서 계산식을 적으려고 붙인 표시를 빼고 기간 표기를 고친 글.

    '①'은 정규화하면 숫자 1이 되어 '2025년 ①'이 2025년 1월로 읽힌다.
    """
    texts = [normalize(CIRCLED.sub(" ", c).replace("年", "년")) for c in cells]
    texts = [_YEAR_NOTE.sub(r"\1", t) if "(" not in t else t for t in texts]
    texts = [re.sub(r"[‘’`´′](?=\d{2}(?!\d))", "'", t) for t in texts]
    texts = [re.sub(r"(?<![\w.,'])(\d{2})'(?=\s|$)", r"'\1", t) for t in texts]  # "24' 25'"
    texts = [_SPACED_TERM.sub(r"\1\2", _SPACED_YEAR.sub(r"\1\2\3\4", t)) for t in texts]
    texts = [_TERM_BESIDE.sub(r"(제\1)", t) for t in texts]
    texts = _plain_lead(texts)
    for pattern, written in _RUNS:
        texts = _written_out(texts, pattern, written)
    if len(texts) == 1:
        texts = [_with_months(texts[0])]
    return texts


def _plain_lead(texts: list[str]) -> list[str]:
    """'주요 계정 2025년', '요약 재무정보 | 2025년'의 첫머리를 '과목'으로 고친다."""
    lead = _LONG_LEAD.match(texts[0]) if texts else None
    if lead is None:
        return texts
    rest = [texts[0][lead.end() :], *texts[1:]]
    if (len(texts) > 1 and rest[0].strip()) or not any(re.search(r"\d", t) for t in rest):
        return texts
    return [f"과목 {rest[0]}".strip(), *rest[1:]]


def _written_out(texts: list[str], pattern: re.Pattern[str], written: str) -> list[str]:
    found = [int(m[1]) for t in texts for m in pattern.finditer(t)]
    distinct = [n for i, n in enumerate(found) if i == 0 or n != found[i - 1]]
    if len(texts) > 1 and "20" in written and len(distinct) == 2 and distinct[0] < distinct[1]:
        return texts  # 칸에 "'24 | '25" 둘만 있으면 어느 쪽이 최근인지 평가자에게 묻는다
    if len(distinct) < 2 or any(abs(a - b) != 1 for a, b in pairwise(distinct)):
        return texts
    return [pattern.sub(lambda m: written.format(m[1]), t) for t in texts]


def _with_months(text: str) -> str:
    """'25.06 24.12', '구분 24.12 25.12 증감'에 적힌 해를 네 자리로 적는다."""
    words = text.split()
    at = [n for n, w in enumerate(words) if _SHORT_MONTH.match(w)]
    if not at or any(re.search(r"\d", w) for n, w in enumerate(words) if n not in at):
        return text
    lead = " ".join(words[: at[0]])
    if lead and not _TITLE_LEAD.fullmatch(lead):
        return text
    years = [int(words[n].strip("'")[:2]) for n in at]
    if len(at) < 2 and not lead:
        return text
    if not all(15 <= y <= 49 for y in years) or any(abs(a - b) > 1 for a, b in pairwise(years)):
        return text
    for n in at:
        words[n] = _SHORT_MONTH.sub(r"20\1.\2", words[n])
    return " ".join(words)


def period_count(text: str) -> int:
    """풀지 못한 글에 적힌 기간의 수. 어떤 표기이든 기간으로 보이면 센다."""
    s = normalize(text)
    if _BARE_PAIR.fullmatch(s):
        numbers = [int(w) for w in s.split()]
        same = all(abs(a - b) == 1 and a >= 15 for a, b in pairwise(numbers))
        return len(numbers) if same else 0
    return sum(1 for _ in _PERIOD_PIECE.finditer(s))
