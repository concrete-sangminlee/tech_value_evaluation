from __future__ import annotations

import re
from datetime import UTC, datetime

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from tve_core.documents import Anchor, ingest
from tve_core.evidence import CitationStatus, Evidence, Reliability, SourceType, verify_quote
from tve_core.search import SearchIndex, tokenize

from .builders import make_docx, make_pdf

PDF_LINES = [
    [
        "1. 시장 현황",
        "국내 고체전해질 시장 규모는 2025년 1,250억 원으로 추정된다.",
        "연평균 성장률은 18.5%로 전망된다.",
    ],
    ["2. 경쟁 현황", "주요 경쟁사는 3개사이며 국내 점유율은 합계 62%이다."],
]


@pytest.fixture(scope="module")
def doc():  # type: ignore[no-untyped-def]
    return ingest(make_pdf(PDF_LINES), "market.pdf")


def test_exact_quote(doc) -> None:  # type: ignore[no-untyped-def]
    check = verify_quote("연평균 성장률은 18.5%로 전망된다.", doc)
    assert check.status == CitationStatus.EXACT
    assert check.anchor == Anchor(page=1, locator="p.1:l3")


def test_spacing_and_punctuation_differences(doc) -> None:  # type: ignore[no-untyped-def]
    check = verify_quote("국내 고체 전해질 시장규모는 2025년 1,250억원으로 추정된다", doc)
    assert check.status == CitationStatus.NORMALIZED
    assert check.anchor is not None and check.anchor.page == 1


def test_fuzzy_small_typo_keeps_numbers(doc) -> None:  # type: ignore[no-untyped-def]
    check = verify_quote("주요 경쟁자는 3개사이며 국내 점유율은 합계 62%이다.", doc)
    assert check.status == CitationStatus.FUZZY
    assert check.status.accepted
    assert check.anchor is not None and check.anchor.page == 2


def test_changed_number_is_rejected(doc) -> None:  # type: ignore[no-untyped-def]
    check = verify_quote("국내 고체전해질 시장 규모는 2025년 1,350억 원으로 추정된다.", doc)
    assert check.status == CitationStatus.NUMBER_MISMATCH
    assert not check.status.accepted


def test_not_found(doc) -> None:  # type: ignore[no-untyped-def]
    check = verify_quote("해외 시장은 연 30% 성장하여 2030년 10조 원에 이를 것이다.", doc)
    assert check.status == CitationStatus.NOT_FOUND


def test_anchor_mismatch_flagged(doc) -> None:  # type: ignore[no-untyped-def]
    check = verify_quote("주요 경쟁사는 3개사이며", doc, Anchor(page=1, locator="p.1:l2"))
    assert check.status == CitationStatus.EXACT
    assert check.anchor_matches is False
    assert check.anchor is not None and check.anchor.page == 2


def test_docx_without_pages() -> None:
    d = ingest(
        make_docx("기술설명서", ["본 기술은 저온 소결 공정으로 생산 비용을 30% 낮춘다."]), "t.docx"
    )
    check = verify_quote("저온 소결 공정으로 생산 비용을 30% 낮춘다", d)
    assert check.status == CitationStatus.EXACT
    assert check.anchor is not None and check.anchor.locator == "para:2"


@settings(max_examples=200, deadline=None)
@given(st.data())
def test_any_substring_of_a_line_is_found_unless_it_cuts_a_number(doc, data) -> None:  # type: ignore[no-untyped-def]
    line = data.draw(st.sampled_from([b.text for b in doc.blocks]))
    start = data.draw(st.integers(0, max(0, len(line) - 8)))
    end = data.draw(st.integers(start + 8, len(line))) if len(line) >= start + 8 else len(line)
    quote = line[start:end]
    if len(quote.replace(" ", "")) < 4:
        return
    cut = any(
        m.start() < start < m.end() or m.start() < end < m.end()
        for m in re.finditer(r"\d+(?:[.,]\d+)*", line)
    )
    expected = CitationStatus.NUMBER_MISMATCH if cut else CitationStatus.EXACT
    assert verify_quote(quote, doc).status == expected


def test_evidence_requires_source_fields() -> None:
    with pytest.raises(ValidationError, match="document_id"):
        Evidence(id="e1", source_type=SourceType.DOCUMENT, reliability=Reliability.B)
    with pytest.raises(ValidationError, match="url"):
        Evidence(id="e2", source_type=SourceType.WEB, reliability=Reliability.C, url="https://x")
    web = Evidence(
        id="e3",
        source_type=SourceType.WEB,
        reliability=Reliability.A,
        url="https://kosis.kr",
        retrieved_at=datetime(2026, 12, 2, tzinfo=UTC),
    )
    assert not web.verified


def test_tokenize_korean_bigrams() -> None:
    assert tokenize("고체전해질 시장") == ["고체", "체전", "전해", "해질", "시장"]
    assert tokenize("CAGR 18.5% 1,250억") == ["cagr", "18.5", "1250", "억"]


def test_search_finds_relevant_block(doc) -> None:  # type: ignore[no-untyped-def]
    index = SearchIndex.from_documents([doc])
    hits = index.search("고체 전해질 시장규모")
    assert hits and "시장 규모는" in hits[0].text
    assert hits[0].anchor.page == 1
    assert index.search("경쟁사 점유율")[0].anchor.page == 2
    assert index.search("") == []
