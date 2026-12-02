"""보고서 초안 모델.

보고서는 섹션 → 문장·표로 이루어진다. 문장의 숫자는 자리표시자(``{{v:tech_value}}`` 등)로만
들어가고, 렌더링 시점에 엔진 결과로 채워진다. AI가 쓴 문장은 근거 ID를 가져야 한다.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field
from tve_engine.models import AssumptionNote

from ..evidence.models import Evidence

Origin = Literal["ai", "finding", "evaluator", "template"]


class Sentence(BaseModel):
    id: str
    text: str
    evidence_ids: list[str] = Field(default_factory=list)
    origin: Origin = "ai"
    clause: str | None = Field(default=None, description="필수 문구 ID (예: usage_restriction)")


class TableBlock(BaseModel):
    id: str
    title: str
    columns: list[str]
    rows: list[list[str]]
    note: str | None = None
    source: Literal["engine", "input", "evidence", "assumptions"] = "engine"


class SectionDraft(BaseModel):
    id: str
    title: str
    sentences: list[Sentence] = Field(default_factory=list)
    tables: list[TableBlock] = Field(default_factory=list)
    requires_evaluator: bool = False
    approved: bool = False


class ReportDraft(BaseModel):
    id: str
    spec_id: str
    title: str
    form_status: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    engine_version: str
    input_hash: str
    tech_value: float
    currency_unit: str
    sections: list[SectionDraft]
    evidence: dict[str, Evidence] = Field(default_factory=dict)
    assumptions: list[AssumptionNote] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    status: Literal["draft", "reviewed", "issued"] = "draft"

    def section(self, section_id: str) -> SectionDraft:
        for s in self.sections:
            if s.id == section_id:
                return s
        raise KeyError(section_id)

    def sentences(self) -> list[tuple[SectionDraft, Sentence]]:
        return [(s, x) for s in self.sections for x in s.sentences]
