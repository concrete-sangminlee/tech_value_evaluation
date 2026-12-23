"""보고서 초안 모델.

보고서는 섹션 → 문장·표로 이루어진다. 문장의 숫자는 자리표시자(``{{v:tech_value}}`` 등)로만
들어가고, 렌더링 시점에 엔진 결과로 채워진다. AI가 쓴 문장은 근거 ID를 가져야 한다.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any, Literal, TypeVar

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
    previous: list[str] = Field(
        default_factory=list,
        description="고치기 전 문장 (오래된 것부터, 보고서에는 나오지 않음). 무엇을 바꿨는지 추적",
    )
    first_origin: Origin | None = Field(
        default=None,
        description="처음 출처 (평가자가 고치면 origin이 evaluator로 바뀌므로 따로 남긴다)",
    )
    by: str | None = Field(default=None, description="마지막으로 쓰거나 고친 평가자 (L2)")

    @property
    def source(self) -> Origin:
        """처음 출처. 예전 초안에서 고친 문장(이력 있음)은 초안 문장으로 본다."""
        if self.first_origin is not None:
            return self.first_origin
        if self.origin == "evaluator" and self.previous:
            return "ai"
        return self.origin


class RemovedSentence(BaseModel):
    """평가자가 지운 문장. 보고서에는 나오지 않고 초안 활용도 측정과 추적에 쓴다."""

    id: str
    section_id: str
    text: str
    source: Origin
    edited: bool = False
    by: str
    at: datetime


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


class Signature(BaseModel):
    role: str = Field(description="평가자·검토자·승인자")
    name: str
    username: str
    at: datetime | None = None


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
    report_no: str | None = Field(default=None, description="발행 때 매기는 보고서 번호")
    issued_at: datetime | None = None
    signatures: list[Signature] = Field(default_factory=list, description="발행 때 확정")
    removed: list[RemovedSentence] = Field(
        default_factory=list, description="평가자가 지운 문장 (보고서에는 나오지 않음)"
    )

    def section(self, section_id: str) -> SectionDraft:
        for s in self.sections:
            if s.id == section_id:
                return s
        raise KeyError(section_id)

    def sentences(self) -> list[tuple[SectionDraft, Sentence]]:
        return [(s, x) for s in self.sections for x in s.sentences]

    def make_ids_unique(self) -> None:
        """문장 id가 겹치면 뒤의 것을 바꾼다. 예전에 다시 만든 초안에는 겹친 id가 남아 있다.

        같은 초안은 언제 읽어도 같은 id가 나온다 (화면에 보인 주소로 고치고 지운다).
        """
        taken = {x.id for _, x in self.sentences()}
        seen: set[str] = set()
        for _, x in self.sentences():
            if x.id in seen:
                n = 2
                while f"{x.id}-{n}" in taken:
                    n += 1
                x.id = f"{x.id}-{n}"
                taken.add(x.id)
            seen.add(x.id)


_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ufffe\uffff]")
M = TypeVar("M", bound=BaseModel)


def strip_control(text: str) -> str:
    """XML 문서(DOCX·HWPX)에 넣을 수 없는 제어 문자를 지운다 (탭·줄바꿈은 유지).

    브라우저는 줄바꿈을 CRLF로 보낸다. 같은 글이 바뀐 글로 보이지 않게 LF로 맞춘다.
    """
    return _CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))


def _clean(value: Any) -> Any:
    if isinstance(value, str):
        return strip_control(value)
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return value


def clean_model(model: M) -> M:
    """모델 안의 모든 문자열에서 제어 문자를 지운 사본."""
    return type(model).model_validate(_clean(model.model_dump(mode="python")))
