"""인용 검증기: 인용문이 원문에 실제로 있는지 결정론적으로 대조한다.

LLM 백엔드가 인용 기능을 지원하든 아니든 모든 문서 근거는 이 검증을 거친다
(docs/architecture/system.md §4.3). 비슷해 보여도 **숫자가 다르면 거부**한다. 숫자는 부호와 단위까지
같아야 같은 숫자다('1,500백만원'과 '1,500억원', '△500'과 '500'은 다르다). 인용이 숫자 중간에서
시작하거나 끝나면 원문에 있는 글자라도 거부한다.

판정 순서:
0. 숫자를 자르지 않은 위치만 일치로 본다. 잘린 위치뿐이면 NUMBER_MISMATCH
1. EXACT       원문 부분 문자열
2. NORMALIZED  유니코드 정규화(NFKC)·문장부호 통일·공백 제거 후 부분 문자열
3. FUZZY       정규화 문자열의 슬라이딩 윈도 유사도 ≥ 임계값, 인용의 숫자가 모두 일치
4. NUMBER_MISMATCH  유사도는 높지만 숫자가 다름
5. NOT_FOUND

matched_text는 언제나 원문에서 옮긴 글이다. FUZZY일 때는 인용문 대신 이것을 보여야 한다.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from difflib import SequenceMatcher
from functools import lru_cache

from ..documents.models import Anchor, Block, Document
from .models import CitationCheck, CitationStatus

DEFAULT_THRESHOLD = 0.92

_PUNCT = str.maketrans(
    {
        "‘": "'",
        "’": "'",
        "“": '"',
        "”": '"',
        "「": '"',
        "」": '"',
        "『": '"',
        "』": '"',
        "–": "-",
        "—": "-",
        "―": "-",
        "−": "-",
        "·": "·",
        "ㆍ": "·",
        "∙": "·",
        "…": "...",
    }
)
_WS = re.compile(r"\s+")
# 부호는 숫자에 붙은 '-'(앞 글자가 숫자·문자면 범위나 번호의 붙임표), △·▲, 금액을 감싼 괄호
_NUMBER = re.compile(
    r"(?P<sign>(?<![\w)\-])-(?=\d)|[△▲]\s*-?\s*|\((?=\d[\d,.]*\)))?"
    # '2025. 3. 5.'는 '2025.3.5.'와 같은 날짜 하나다
    r"(?P<digits>(?:19|20)\d{2}\.\s*\d{1,2}\.\s*\d{1,2}(?!\d|[.,]\d)|\d+(?:[.,]\d+)*)"
    r"(?:\s*(?P<unit>(?:[십백천만억조]\s*)*(?:원|달러|불|유로|엔|위안)|%p|%|퍼센트|배)"
    r"|(?P<scale>[십백천만억조]+))?"
)
_YEAR_NEXT = re.compile(r"(?:19|20)\d{2}\s*년")
# '▲ 3개국 수출 계약 체결': 줄 첫머리에서 개수를 세는 말 앞에 띄어 쓴 △·▲는 글머리표다
_BULLET = re.compile(
    r"^([^\S\n]*)[△▲](?=[^\S\n]+\d[\d,]*[^\S\n]*(?:여[^\S\n]*)?"
    r"(?:개|명|건|곳|종|회|차|가지|단계|년|인|대)[^\n]*[^\W\d]{2})",
    re.MULTILINE,
)


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).translate(_PUNCT)
    return _WS.sub(" ", text).strip()


def compact(text: str) -> str:
    """정규화 후 공백 제거. 한국어 띄어쓰기 차이를 흡수한다."""
    return _WS.sub("", normalize(text))


def _plain_bullets(text: str) -> str:
    """글머리표로 쓴 △·▲를 음수 표시로 보지 않게 바꾼 글. 글자 위치는 그대로다."""
    return _BULLET.sub(r"\1•", text)


def _number_key(m: re.Match[str]) -> str:
    """부호·숫자·단위를 한 표기로. '1,250억 원'과 '1,250억'은 같다."""
    digits = re.sub(r"[,\s]", "", m["digits"])
    unit = _WS.sub("", m["unit"] or m["scale"] or "").replace("퍼센트", "%").removesuffix("원")
    sign = m["sign"] or ""
    if sign == "(" and len(digits) <= 2:
        sign = ""  # '(1)' 같은 번호
    if _YEAR_NEXT.match(m.string, m.start("digits")):
        sign = ""  # '▲ 2025년'처럼 글머리표로 쓴 기호
    return f"{'-' if sign else ''}{digits}{unit}"


def numbers(text: str) -> Counter[str]:
    return Counter(_number_key(m) for m in _NUMBER.finditer(normalize(_plain_bullets(text))))


@lru_cache(maxsize=8192)
def _compact_char(chars: str) -> str:
    return compact(chars)


class _Source:
    """검색 단위의 원문과, 공백 없는 문자열의 위치를 원문 위치로 되돌리는 표."""

    def __init__(self, blocks: list[Block]) -> None:
        self.blocks = blocks
        self.raw = "\n".join(b.text for b in blocks)
        self.unbulleted = _plain_bullets(self.raw)
        self.compact = compact(self.raw)
        self._starts: list[int] | None = None
        self._ends: list[int] = []

    def raw_span(self, start: int, end: int) -> tuple[int, int]:
        """compact[start:end]에 해당하는 원문 구간."""
        if self._starts is None:
            self._index()
        assert self._starts is not None
        last = len(self._starts) - 1
        return self._starts[min(start, last)], self._ends[min(end - 1, last)]

    def _index(self) -> None:
        # 글자 단위로 정규화하되, 합쳐지는 글자(자모·결합 부호)는 앞 글자와 함께 본다
        self._starts = []
        pieces: list[str] = []
        for m in re.finditer(r"[\s\S][\u0300-\u036f\u1160-\u11ff\u3099\u309a]*", self.raw):
            piece = _compact_char(m.group())
            pieces.append(piece)
            self._starts.extend([m.start()] * len(piece))
            self._ends.extend([m.end()] * len(piece))
        self.compact = "".join(pieces)

    def block_at(self, start: int, end: int) -> Block | None:
        """원문 구간을 모두 담은 블록. 여러 블록에 걸치면 None."""
        offset = 0
        for b in self.blocks:
            if offset <= start and end <= offset + len(b.text):
                return b
            offset += len(b.text) + 1
        return None

    def cuts_number(self, start: int, end: int) -> bool:
        """원문 구간의 양 끝이 숫자 중간이거나, 첫 숫자의 음수 표시를 뺐는가."""
        raw = unicodedata.normalize("NFKC", self.unbulleted[max(0, start - 12) : start])
        inside = unicodedata.normalize("NFKC", self.raw[start:end])
        after = unicodedata.normalize("NFKC", self.raw[end : end + 12])
        if _joined(raw, inside) or _joined(inside, after):
            return True
        # 만·억 앞에서 끊으면 '5백만'이 '5백'이 된다
        if re.search(r"\d\s*[십백천만억조]+\Z", inside) and re.match(r"[십백천만억조]", after):
            return True
        if not inside[:1].isdigit() or _YEAR_NEXT.match(inside):
            return False
        return re.search(r"[△▲][^\S\n]*\Z|(?:^|[^\w)\-])[-−–]\Z", raw) is not None


def _joined(left: str, right: str) -> bool:
    """두 글 사이가 한 숫자의 중간인가 ('1,2|00', '1|,200', '12|.5').

    줄이 바뀌면 다른 숫자다. 표는 행마다 연도나 번호로 시작하는 일이 많다. 다만 '1,' 다음 줄이
    '500'이면 줄에 걸쳐 나뉜 한 숫자로 본다.
    """
    if re.search(r"\d\Z", left) and re.match(r"\d|[.,]\d", right):
        return True
    if re.search(r"\d[.,]\Z", left) and right[:1].isdigit():
        return True
    # 나뉜 자리가 '1|,⏎500', '1,|⏎500', '1,⏎|500' 가운데 어디든 같다
    around = f"{left[-12:]}|{right[:12]}"
    wrapped = r"(?<![\d,.])\d{1,3}(?:,\d{3})*(?:\|,\s*\n\s*|,\|\s*\n\s*|,\s*\n\s*\|)\d{3}(?!\d)"
    return re.search(wrapped, around) is not None


def _groups(document: Document) -> list[tuple[Anchor, list[Block]]]:
    """검색 단위: 페이지가 있으면 페이지별, 없으면 문서 전체를 한 묶음으로."""
    pages = document.page_numbers()
    if pages and all(p is not None for p in pages):
        groups = []
        for page in pages:
            blocks = document.blocks_on_page(page)
            groups.append((Anchor(page=page, locator=f"p.{page}"), blocks))
        return groups
    return [(Anchor(locator="document"), list(document.blocks))]


def verify_quote(
    quote: str,
    document: Document,
    anchor: Anchor | None = None,
    *,
    threshold: float = DEFAULT_THRESHOLD,
) -> CitationCheck:
    q_compact = compact(quote)
    if len(q_compact) < 4:
        return CitationCheck(status=CitationStatus.NOT_FOUND, note="인용문이 너무 짧습니다")

    groups = _groups(document)
    # 앵커가 가리키는 페이지를 먼저 본다
    if anchor is not None and anchor.page is not None:
        groups.sort(key=lambda g: 0 if g[0].page == anchor.page else 1)

    best: tuple[float, int, int, Anchor, _Source] | None = None
    cut: tuple[str, Anchor] | None = None
    for group_anchor, blocks in groups:
        source = _Source(blocks)
        spans = _occurrences(quote.strip(), q_compact, source)
        clean = [span for span in spans if not source.cuts_number(*span)]
        if clean:
            # 그대로 일치하는 곳, 한 블록 안에 온전히 있는 곳을 앞세운다
            start, end = min(
                clean,
                key=lambda s: (source.raw[s[0] : s[1]] != quote.strip(), not source.block_at(*s)),
            )
            exact = source.raw[start:end] == quote.strip()
            status = CitationStatus.EXACT if exact else CitationStatus.NORMALIZED
            return _found(status, 1.0, source, start, end, group_anchor, anchor)
        if spans:
            cut = cut or (source.raw[slice(*spans[0])], group_anchor)
            continue
        score, at, length = _best_window(q_compact, source.compact)
        if best is None or score > best[0]:
            best = (score, at, at + length, group_anchor, source)

    if cut is not None:
        return CitationCheck(
            status=CitationStatus.NUMBER_MISMATCH,
            score=1.0,
            matched_text=cut[0],
            anchor=cut[1],
            note="인용문이 숫자를 중간에서 자르거나 음수 표시를 뺐습니다",
        )
    if best is None or best[0] < threshold:
        return CitationCheck(
            status=CitationStatus.NOT_FOUND,
            score=round(best[0], 4) if best else 0.0,
            note="원문에서 인용문을 찾지 못했습니다",
        )
    score, first, last, group_anchor, source = best
    # 구간 양 끝에 묻어온 이웃 글자는 뺀다
    window = SequenceMatcher(None, q_compact, source.compact[first:last], autojunk=False)
    same = [m for m in window.get_matching_blocks() if m.size]
    start, end = source.raw_span(first + same[0].b, first + same[-1].b + same[-1].size)
    if not _same_numbers(quote, source.unbulleted, start, end):
        return CitationCheck(
            status=CitationStatus.NUMBER_MISMATCH,
            score=round(score, 4),
            matched_text=_whole_words(source.raw, start, end),
            anchor=group_anchor,
            note="비슷한 문장이 있지만 숫자나 단위, 부호가 다릅니다",
        )
    return _found(CitationStatus.FUZZY, score, source, start, end, group_anchor, anchor)


def _occurrences(quote: str, q_compact: str, source: _Source) -> list[tuple[int, int]]:
    """공백·문장부호 차이를 빼고 인용문과 일치하는 원문 구간 모두."""
    out: list[tuple[int, int]] = []
    at = source.compact.find(q_compact)
    while at >= 0:
        start, end = source.raw_span(at, at + len(q_compact))
        found = source.raw[start:end]
        # 공백을 없애면 이웃한 칸의 숫자가 붙는다. 줄이 바뀌며 나뉜 숫자는 한 숫자로 본다
        unwrapped = re.sub(r"(?<=[\d.,])\n(?=[\d.,])", "", found)
        if found == quote or numbers(quote) in (numbers(found), numbers(unwrapped)):
            out.append((start, end))
        at = source.compact.find(q_compact, at + 1)
    return out


def _same_numbers(quote: str, raw: str, start: int, end: int) -> bool:
    """인용문의 숫자가 원문 구간의 숫자와 같은가.

    구간 끝에 걸친 숫자는 원문에서 온전히 읽는다. 인용문에 없어도 되지만 다르게 적으면 안 된다.
    """
    # 정규화하면 위치가 달라지므로 구간 앞뒤를 나누어 정규화한다
    before = normalize(raw[max(0, start - 40) : start] + "|")[:-1]
    inside = normalize(raw[start:end] + "|")[:-1]
    text = before + inside + normalize("|" + raw[end : end + 40])[1:]
    left, right = len(before), len(before) + len(inside)
    touching: Counter[str] = Counter()
    within: Counter[str] = Counter()
    for m in _NUMBER.finditer(text):
        a, b = m.span("digits")
        if b > left and a < right:
            touching[_number_key(m)] += 1
            if a >= left and b <= right:
                within[_number_key(m)] += 1
    quoted = numbers(quote)
    return within <= quoted <= touching


def _whole_words(raw: str, start: int, end: int) -> str:
    """원문 구간을 낱말 단위로 넓혀 한 줄로 옮긴다."""
    while start > 0 and not raw[start - 1].isspace():
        start -= 1
    while end < len(raw) and not raw[end].isspace():
        end += 1
    return _WS.sub(" ", raw[start:end]).strip()


def _found(
    status: CitationStatus,
    score: float,
    source: _Source,
    start: int,
    end: int,
    group_anchor: Anchor,
    requested: Anchor | None,
) -> CitationCheck:
    block = source.block_at(start, end)
    found_anchor = block.anchor if block is not None else group_anchor
    matches = None
    if requested is not None:
        matches = (
            requested.page == found_anchor.page
            if requested.page is not None
            else requested.locator == found_anchor.locator
        )
    notes = []
    if status == CitationStatus.FUZZY:
        notes.append("인용문의 표현이 원문과 조금 다릅니다")
    if matches is False:
        notes.append("인용 위치가 지정한 앵커와 다릅니다")
    fuzzy = status == CitationStatus.FUZZY
    return CitationCheck(
        status=status,
        score=round(score, 4),
        matched_text=_whole_words(source.raw, start, end) if fuzzy else source.raw[start:end],
        anchor=found_anchor,
        anchor_matches=matches,
        note=" / ".join(notes) or None,
    )


def _ratio(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b, autojunk=False).ratio()


def _best_window(needle: str, hay: str) -> tuple[float, int, int]:
    """hay에서 needle과 가장 비슷한 구간 (점수, 시작, 길이).

    거친 탐색 후 주변을 1글자·길이 ±10% 단위로 다듬는다.
    """
    n = len(needle)
    if not hay:
        return 0.0, 0, 0
    if len(hay) <= n:
        return _ratio(needle, hay), 0, len(hay)

    step = max(1, n // 4)
    best = (0.0, 0, n)  # (점수, 시작, 길이)
    for start in range(0, len(hay) - n + 1, step):
        score = _ratio(needle, hay[start : start + n])
        if score > best[0]:
            best = (score, start, n)

    center = best[1]
    lengths = sorted({n, max(1, int(n * 0.9)), int(n * 1.1)})
    for start in range(max(0, center - step), min(len(hay), center + step + 1)):
        for length in lengths:
            if start + length > len(hay):
                continue
            score = _ratio(needle, hay[start : start + length])
            if score > best[0]:
                best = (score, start, length)

    return best
