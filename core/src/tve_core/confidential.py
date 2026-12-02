"""기밀어 사전과 외부 쿼리 필터 (docs/architecture/security.md §4.2).

외부 검색·API 쿼리 자체가 기밀을 흘릴 수 있다 (예: "A사 신규 소재 ○○ 시장 규모").
프로젝트마다 의뢰기업명·제품명·인명 같은 기밀어 사전을 만들고, 외부로 나가는 모든 쿼리를
대조해 걸리면 차단한다. 사전은 업로드 문서에서 자동 추출한 뒤 평가자가 보완한다.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from .documents.models import Document
from .evidence.verify import compact

# 회사명·제품명·인명을 가리키는 흔한 표현
_PATTERNS = [
    re.compile(r"(?:\(주\)|㈜|주식회사)\s*([가-힣A-Za-z0-9&]{2,30})"),
    re.compile(r"([가-힣A-Za-z0-9&]{2,30})\s*(?:\(주\)|㈜|주식회사)"),
    re.compile(r"(?:회사명|상호|기업명|업체명)\s*[:：]\s*([^\s,()]{2,30})"),
    re.compile(r"(?:제품명|브랜드|모델명)\s*[:：]\s*([^\s,()]{2,30})"),
    re.compile(r"(?:대표이사|대표자|연구책임자|발명자)\s*[:：]?\s*([가-힣]{2,4})(?![가-힣])"),
]
_STOPWORDS = {"회사", "기업", "주식", "본사", "당사", "귀사"}


class ConfidentialQueryError(PermissionError):
    """외부 쿼리에 기밀어가 들어 있다."""

    def __init__(self, matched: list[str]) -> None:
        super().__init__(
            "외부 조회에 기밀어가 포함되어 차단했습니다. 일반 기술 용어로 바꿔 다시 조회하세요"
        )
        self.matched = matched


class ConfidentialTerms:
    def __init__(self, terms: Iterable[str] = ()) -> None:
        self._terms: dict[str, str] = {}
        self.add(*terms)

    def add(self, *terms: str) -> None:
        for term in terms:
            key = compact(term)
            if len(key) >= 2 and key not in _STOPWORDS:
                self._terms.setdefault(key, term.strip())

    def remove(self, term: str) -> None:
        self._terms.pop(compact(term), None)

    @property
    def terms(self) -> list[str]:
        return sorted(self._terms.values())

    @classmethod
    def from_documents(cls, documents: Iterable[Document]) -> ConfidentialTerms:
        found = cls()
        for doc in documents:
            text = doc.text()
            for pattern in _PATTERNS:
                found.add(*(m.group(1) for m in pattern.finditer(text)))
        return found

    def matches(self, text: str) -> list[str]:
        haystack = compact(text)
        return [original for key, original in self._terms.items() if key in haystack]

    def check(self, *texts: str) -> None:
        matched = sorted({m for t in texts for m in self.matches(t)})
        if matched:
            raise ConfidentialQueryError(matched)
