"""보고서 사양 (섹션 구성, 필수 문구, 점검 기준).

사양은 YAML 파일(``reports/specs/*.yaml``)로 둔다. 기관별 양식은 같은 형식의 파일로 바꿔 끼운다.
"""

from __future__ import annotations

from importlib import resources
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator

SectionKind = Literal["template", "narrative", "tables", "appendix"]


class TemplateLine(BaseModel):
    text: str
    clause: str | None = None


class SectionSpec(BaseModel):
    id: str
    title: str
    kind: SectionKind
    topics: list[str] = Field(default_factory=list, description="이 섹션에 쓰일 분석(Finding) 주제")
    template: list[TemplateLine] = Field(default_factory=list)
    tables: list[str] = Field(default_factory=list)
    instructions: str = ""
    required: bool = True
    requires_evaluator: bool = False
    requires_result: list[str] = Field(
        default_factory=list,
        description="이 결과 항목(예: royalty, conclusion)이 있을 때만 넣는 섹션",
    )

    def applies(self, result: object) -> bool:
        return all(getattr(result, key, None) is not None for key in self.requires_result)


class ConservatismRules(BaseModel):
    """낙관적 가정 점검 기준 (경험적 기준, 기관 기준으로 조정)."""

    max_revenue_cagr: float = 0.30
    max_share_multiple: float = 3.0
    max_contribution: float = 0.50


class ReportSpec(BaseModel):
    id: str
    title: str
    purpose: str
    form_status: str
    validity: str = "1년"
    clauses: dict[str, str] = Field(description="필수 문구 ID → 문장")
    sections: list[SectionSpec]
    conservatism: ConservatismRules = Field(default_factory=ConservatismRules)

    @model_validator(mode="after")
    def _unique_sections(self) -> ReportSpec:
        ids = [s.id for s in self.sections]
        dup = sorted({i for i in ids if ids.count(i) > 1})
        if dup:  # 승인·편집이 섹션 id로 이어지므로 겹치면 다른 섹션이 섞인다
            raise ValueError(f"보고서 사양의 섹션 id가 겹칩니다: {dup}")
        return self

    @classmethod
    def load(cls, path: str | Path) -> ReportSpec:
        return cls.model_validate(yaml.safe_load(Path(path).read_text(encoding="utf-8")))

    @classmethod
    def builtin(cls, spec_id: str) -> ReportSpec:
        text = (resources.files("tve_core.reports") / "specs" / f"{spec_id}.yaml").read_text(
            encoding="utf-8"
        )
        return cls.model_validate(yaml.safe_load(text))

    def section(self, section_id: str) -> SectionSpec:
        return next(s for s in self.sections if s.id == section_id)
