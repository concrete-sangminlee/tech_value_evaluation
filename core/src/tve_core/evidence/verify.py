"""인용 검증기: 인용문이 원문에 실제로 있는지 결정론적으로 대조한다.

LLM 백엔드가 인용 기능을 지원하든 아니든 모든 문서 근거는 이 검증을 거친다
(docs/architecture/system.md §4.3). 비슷해 보여도 **숫자가 다르면 거부**한다.

판정 순서:
1. EXACT       원문 부분 문자열
2. NORMALIZED  유니코드 정규화(NFKC)·문장부호 통일·공백 제거 후 부분 문자열
3. FUZZY       정규화 문자열의 슬라이딩 윈도 유사도 ≥ 임계값, 인용의 숫자가 모두 일치
4. NUMBER_MISMATCH  유사도는 높지만 숫자가 다름
5. NOT_FOUND
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from difflib import SequenceMatcher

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
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).translate(_PUNCT)
    return _WS.sub(" ", text).strip()


def compact(text: str) -> str:
    """정규화 후 공백 제거. 한국어 띄어쓰기 차이를 흡수한다."""
    return _WS.sub("", normalize(text))


def numbers(text: str) -> Counter[str]:
    return Counter(n.replace(",", "") for n in _NUMBER.findall(normalize(text)))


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


def _block_for(blocks: list[Block], needle_compact: str) -> Block | None:
    """일치 위치를 포함하는 가장 구체적인 블록 (가능하면)."""
    for b in blocks:
        if needle_compact and needle_compact in compact(b.text):
            return b
    return None


def verify_quote(
    quote: str,
    document: Document,
    anchor: Anchor | None = None,
    *,
    threshold: float = DEFAULT_THRESHOLD,
) -> CitationCheck:
    q_norm = normalize(quote)
    q_compact = compact(quote)
    if len(q_compact) < 4:
        return CitationCheck(status=CitationStatus.NOT_FOUND, note="인용문이 너무 짧습니다")

    groups = _groups(document)
    # 앵커가 가리키는 페이지를 먼저 본다
    if anchor is not None and anchor.page is not None:
        groups.sort(key=lambda g: 0 if g[0].page == anchor.page else 1)

    best: tuple[float, str, Anchor, list[Block]] | None = None
    for group_anchor, blocks in groups:
        raw = "\n".join(b.text for b in blocks)
        if quote in raw or q_norm in normalize(raw):
            return _found(
                CitationStatus.EXACT if quote in raw else CitationStatus.NORMALIZED,
                1.0,
                q_norm,
                group_anchor,
                blocks,
                q_compact,
                anchor,
            )
        hay = compact(raw)
        if q_compact in hay:
            return _found(
                CitationStatus.NORMALIZED, 1.0, q_norm, group_anchor, blocks, q_compact, anchor
            )
        score, window = _best_window(q_compact, hay)
        if best is None or score > best[0]:
            best = (score, window, group_anchor, blocks)

    if best is None or best[0] < threshold:
        return CitationCheck(
            status=CitationStatus.NOT_FOUND,
            score=round(best[0], 4) if best else 0.0,
            note="원문에서 인용문을 찾지 못했습니다",
        )
    score, window, group_anchor, blocks = best
    if numbers(quote) != numbers(window):
        return CitationCheck(
            status=CitationStatus.NUMBER_MISMATCH,
            score=round(score, 4),
            matched_text=window,
            anchor=group_anchor,
            note="비슷한 문장이 있지만 숫자가 다릅니다",
        )
    return _found(CitationStatus.FUZZY, score, window, group_anchor, blocks, window, anchor)


def _found(
    status: CitationStatus,
    score: float,
    matched: str,
    group_anchor: Anchor,
    blocks: list[Block],
    needle_compact: str,
    requested: Anchor | None,
) -> CitationCheck:
    block = _block_for(blocks, compact(needle_compact))
    found_anchor = block.anchor if block is not None else group_anchor
    matches = None
    if requested is not None:
        matches = (
            requested.page == found_anchor.page
            if requested.page is not None
            else requested.locator == found_anchor.locator
        )
    return CitationCheck(
        status=status,
        score=round(score, 4),
        matched_text=matched,
        anchor=found_anchor,
        anchor_matches=matches,
        note=None if matches in (None, True) else "인용 위치가 지정한 앵커와 다릅니다",
    )


def _ratio(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b, autojunk=False).ratio()


def _best_window(needle: str, hay: str) -> tuple[float, str]:
    """hay에서 needle과 가장 비슷한 구간. 거친 탐색 후 주변을 1글자·길이 ±10% 단위로 다듬는다."""
    n = len(needle)
    if not hay:
        return 0.0, ""
    if len(hay) <= n:
        return _ratio(needle, hay), hay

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

    score, start, length = best
    return score, hay[start : start + length]
