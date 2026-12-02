"""문서 유형 분류 (규칙 기반).

키워드 점수로 유형을 정한다. 평가자가 언제든 바꿀 수 있는 제안값이며, 신뢰도와 근거
키워드를 함께 남긴다. 규칙으로 애매한 문서는 M4에서 LLM 분류로 보완한다.
"""

from __future__ import annotations

from .models import DocumentType

# (키워드, 가중치)
_RULES: dict[DocumentType, list[tuple[str, float]]] = {
    DocumentType.FINANCIAL_STATEMENT: [
        ("재무상태표", 3),
        ("손익계산서", 3),
        ("포괄손익계산서", 3),
        ("현금흐름표", 2),
        ("자본변동표", 2),
        ("대차대조표", 3),
        ("자산총계", 2),
        ("부채총계", 2),
        ("매출원가", 1),
        ("판매비와관리비", 1),
        ("영업이익", 1),
        ("감사보고서", 2),
    ],
    DocumentType.BUSINESS_PLAN: [
        ("사업계획서", 4),
        ("사업계획", 2),
        ("추진 일정", 1),
        ("매출 계획", 2),
        ("매출계획", 2),
        ("사업화 전략", 2),
        ("투자 계획", 1),
        ("인력 계획", 1),
        ("목표 시장", 1),
        ("판매 전략", 1),
    ],
    DocumentType.TECH_DESCRIPTION: [
        ("기술설명서", 4),
        ("기술 개요", 2),
        ("기술개요", 2),
        ("기술의 구성", 2),
        ("핵심 기술", 1),
        ("기술 수준", 1),
        ("기술 차별성", 2),
        ("선행기술", 1),
        ("개발 현황", 1),
    ],
    DocumentType.PATENT: [
        ("청구범위", 3),
        ("청구항", 3),
        ("특허청구범위", 3),
        ("출원번호", 2),
        ("등록번호", 2),
        ("발명의 명칭", 3),
        ("발명의 설명", 2),
        ("요약서", 1),
        ("IPC", 1),
        ("공개번호", 2),
    ],
    DocumentType.MARKET_REPORT: [
        ("시장 규모", 2),
        ("시장규모", 2),
        ("연평균 성장률", 2),
        ("CAGR", 2),
        ("시장 전망", 2),
        ("점유율", 1),
        ("수요 전망", 1),
        ("시장 동향", 1),
    ],
}

_FILENAME_HINTS: dict[DocumentType, tuple[str, ...]] = {
    DocumentType.FINANCIAL_STATEMENT: ("재무", "감사보고서", "financial"),
    DocumentType.BUSINESS_PLAN: ("사업계획", "business"),
    DocumentType.TECH_DESCRIPTION: ("기술설명", "기술개요"),
    DocumentType.PATENT: ("특허", "공보", "patent"),
    DocumentType.MARKET_REPORT: ("시장", "market"),
}

MIN_SCORE = 3.0


def classify(
    filename: str, text: str, *, max_chars: int = 20_000
) -> tuple[DocumentType, float, list[str]]:
    """Returns: (유형, 신뢰도 0~1, 근거 신호 목록)"""
    sample = text[:max_chars]
    name = filename.lower()
    scores: dict[DocumentType, float] = {}
    signals: dict[DocumentType, list[str]] = {}
    for doc_type, rules in _RULES.items():
        score = 0.0
        hits: list[str] = []
        for keyword, weight in rules:
            count = sample.count(keyword)
            if count:
                score += weight * min(count, 3)
                hits.append(keyword)
        for hint in _FILENAME_HINTS.get(doc_type, ()):
            if hint in name:
                score += 3
                hits.append(f"파일명:{hint}")
        scores[doc_type] = score
        signals[doc_type] = hits

    best = max(scores, key=lambda t: scores[t])
    total = sum(scores.values())
    if scores[best] < MIN_SCORE or total == 0:
        return DocumentType.OTHER, 0.0, []
    confidence = round(scores[best] / total, 3)
    return best, confidence, signals[best]
