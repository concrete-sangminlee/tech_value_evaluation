"""에이전트 실행 컨텍스트: 프로젝트 문서, 검색 색인, 외부 연동, 근거·제안 저장소."""

from __future__ import annotations

import secrets
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from itertools import count
from typing import Any

from ..audit import AuditLog, AuditSink
from ..confidential import ConfidentialTerms
from ..connectors.base import EgressPolicy, EgressProxy
from ..documents.models import Document, DocumentType
from ..evidence.models import Evidence, Reliability
from ..search import SearchIndex
from .proposals import Finding, Proposal

# 문서 유형별 기본 신뢰도 (docs/architecture/system.md §4.3)
DOCUMENT_RELIABILITY: dict[DocumentType, Reliability] = {
    DocumentType.PATENT: Reliability.A,
    DocumentType.FINANCIAL_STATEMENT: Reliability.B,
    DocumentType.MARKET_REPORT: Reliability.B,
    DocumentType.BUSINESS_PLAN: Reliability.C,  # 의뢰기업 자체 계획
    DocumentType.TECH_DESCRIPTION: Reliability.C,  # 의뢰기업 자체 설명
    DocumentType.OTHER: Reliability.C,
}


@dataclass
class AgentContext:
    project_id: str
    documents: dict[str, Document]
    index: SearchIndex
    terms: ConfidentialTerms
    egress: EgressProxy
    audit: AuditSink
    connectors: dict[str, Any] = field(default_factory=dict)
    proposals: list[Proposal] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    evidence: dict[str, Evidence] = field(default_factory=dict)
    current_agent: str = "agent"
    # 평가 조건 설명 (기준일·목적·금액 단위 등). 에이전트의 첫 메시지 맨 앞에 붙는다
    project_facts: str = ""
    # 프로젝트 금액 단위 (원·천원·백만원·억원). 금액 제안은 이 단위로 환산해 저장한다
    currency_unit: str | None = None
    # 웹 문서 ID → (URL, 조회 시각, 신뢰도, 제목)
    web_pages: dict[str, tuple[str, datetime, Reliability, str]] = field(default_factory=dict)
    _ids: Any = field(default_factory=lambda: count(1))

    @classmethod
    def create(
        cls,
        project_id: str,
        documents: Iterable[Document],
        *,
        policy: EgressPolicy | None = None,
        terms: ConfidentialTerms | None = None,
        audit: AuditSink | None = None,
        transport: Any | None = None,
        connectors: dict[str, Any] | None = None,
        project_facts: str = "",
        currency_unit: str | None = None,
    ) -> AgentContext:
        docs = {d.id: d for d in documents}
        sink: AuditSink = audit or AuditLog()
        terms = terms or ConfidentialTerms.from_documents(docs.values())
        egress = EgressProxy(
            policy or EgressPolicy(enabled=False),
            terms,
            audit=sink,
            transport=transport,
            project_id=project_id,
        )
        return cls(
            project_id=project_id,
            documents=docs,
            index=SearchIndex.from_documents(docs.values()),
            terms=terms,
            egress=egress,
            audit=sink,
            connectors=dict(connectors or {}),
            project_facts=project_facts,
            currency_unit=currency_unit,
        )

    def new_id(self, prefix: str) -> str:
        """여러 번의 분석 실행 결과가 한 프로젝트에 쌓여도 겹치지 않는 ID."""
        next(self._ids)
        return f"{prefix}_{secrets.token_hex(6)}"

    def register(self, evidence: Evidence) -> Evidence:
        self.evidence[evidence.id] = evidence
        return evidence

    def reliability_of(self, document_id: str) -> Reliability:
        if document_id in self.web_pages:
            return self.web_pages[document_id][2]
        doc = self.documents.get(document_id)
        return DOCUMENT_RELIABILITY.get(doc.doc_type, Reliability.C) if doc else Reliability.C
