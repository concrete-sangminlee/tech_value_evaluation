"""근거(Evidence) 모델 (docs/architecture/system.md §5.2).

모든 파라미터 제안과 보고서 문장은 근거에 연결된다. 근거는 출처 유형에 따라 원문 위치
(문서·앵커·인용), URL·조회 시각, DB·질의 중 하나를 가진다.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, model_validator

from ..documents.models import Anchor


class SourceType(StrEnum):
    DOCUMENT = "document"  # 업로드 문서
    WEB = "web"  # 웹 페이지
    DATABASE = "database"  # 외부 DB·API (특허, 공시, 통계)
    EVALUATOR = "evaluator"  # 평가자 의견


class Reliability(StrEnum):
    A = "A"  # 공공통계, 공시, 법령, 공식 특허 DB
    B = "B"  # 공공기관·협회 보고서, 고객 제공 유료 보고서, 의뢰기업 감사 재무제표
    C = "C"  # 언론, 기업 홍보 자료, 의뢰기업 자체 추정

    @property
    def label(self) -> str:
        return {"A": "공식·1차 자료", "B": "공신력 있는 2차 자료", "C": "참고 자료"}[self.value]


class CitationStatus(StrEnum):
    EXACT = "exact"  # 원문 그대로 일치
    NORMALIZED = "normalized"  # 공백·문장부호 차이만 있음
    FUZZY = "fuzzy"  # 근소한 차이 (숫자는 모두 일치)
    NUMBER_MISMATCH = "number_mismatch"  # 비슷하지만 숫자가 다름 → 거부
    NOT_FOUND = "not_found"  # 원문에 없음 → 거부
    NOT_APPLICABLE = "not_applicable"  # 문서 근거가 아님 (검증 대상 아님)

    @property
    def accepted(self) -> bool:
        return self in (
            CitationStatus.EXACT,
            CitationStatus.NORMALIZED,
            CitationStatus.FUZZY,
            CitationStatus.NOT_APPLICABLE,
        )


class CitationCheck(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: CitationStatus
    score: float = 0.0
    matched_text: str | None = None
    anchor: Anchor | None = None
    anchor_matches: bool | None = None
    note: str | None = None


class Evidence(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    source_type: SourceType
    reliability: Reliability
    quote: str | None = None
    document_id: str | None = None
    anchor: Anchor | None = None
    url: str | None = None
    title: str | None = None
    retrieved_at: datetime | None = None
    database: str | None = None
    query: str | None = None
    note: str | None = None
    check: CitationCheck | None = None

    @model_validator(mode="after")
    def _fields_for_source(self) -> Evidence:
        if self.source_type == SourceType.DOCUMENT and not (self.document_id and self.quote):
            raise ValueError("문서 근거에는 document_id와 quote가 필요합니다")
        if self.source_type == SourceType.WEB and not (self.url and self.retrieved_at):
            raise ValueError("웹 근거에는 url과 retrieved_at이 필요합니다")
        if self.source_type == SourceType.DATABASE and not (self.database and self.query):
            raise ValueError("DB 근거에는 database와 query가 필요합니다")
        if self.source_type == SourceType.EVALUATOR and not self.note:
            raise ValueError("평가자 의견 근거에는 note가 필요합니다")
        return self

    @property
    def verified(self) -> bool:
        return self.check is not None and self.check.status.accepted
