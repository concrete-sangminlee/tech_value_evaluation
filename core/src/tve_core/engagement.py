"""평가 기본사항: 보고서 필수 기재사항 중 계산 입력이 아닌 것 (Phase F1).

「기술평가기준 운영지침」 제71조와 기술가치평가 실무가이드(2021) <표 7>(p.41)은 평가보고서에
최소한 다음을 넣도록 한다.

- 일반사항: 평가기준일과 보고일, 평가의 목적·용도, 의뢰자의 요구사항, 평가결과와 산출근거, 유효기간
- 평가대상의 설명: 평가대상과 평가범위의 식별, 기술적·경제적 속성과 권리 상황, 적용 법규·기준
- 분석내용: 가치 기준, 적용된 평가방법, 제반 가정 및 제한조건, 사용된 정보와 근거, 의견·결론
- 평가자의 적격성: 평가자의 전문성과 자격, 기술평가기관장과 평가자의 서명날인

계산 입력(평가기준일·평가방법·결과)은 엔진 입력에 있고, 나머지(의뢰자·범위·가치 기준·선택 사유·
제한조건)는 이 모델에 둔다. 평가자가 프로젝트 화면에서 적는다.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, field_validator

from .reports.models import strip_control

MAX_TEXT = 2000
MAX_LIMITATIONS = 20

# 실무가이드(2021) p.22: 기술가치평가에 가장 공통적으로 쓰는 평가기준
DEFAULT_VALUE_BASIS = (
    "공정시장가치(Fair Market Value): 자발적인 수요자와 공급자가 거래 대상에 대한 모든 정보를 "
    "이해하고, 거래에 대한 강요가 없는 상황에서 쌍방이 거래할 수 있는 가액"
)

COMMON_STANDARDS = "「기술평가기준 운영지침」, 산업통상자원부 「기술가치평가 실무가이드」(2021)"
PURPOSE_STANDARDS = {
    "in_kind_contribution": COMMON_STANDARDS + ", 「상법」 제299조의2·제422조 (현물출자 조사)",
}

# 기본 제한조건. 둘째 문장은 운영지침 제17조(평가의 범위, 가정 및 한계)가 명시하도록 한 내용이다
# (실무가이드 p.24). 나머지는 일반적인 평가 관행 문구로, 기관 기준에 맞게 고쳐 쓴다.
DEFAULT_LIMITATIONS = [
    "본 평가는 의뢰자가 제공한 자료가 사실이고 완전하다는 전제에서 수행하였으며, 공개 자료는 "
    "출처를 밝혀 인용하였다.",
    "평가 이후 경제 환경이나 시장 수요가 급격히 변하여 평가 과정에서 설정한 가정과 달라지면 "
    "평가 결과가 크게 달라질 수 있다.",
    "평가 결과는 평가기준일 현재의 사업화 계획과 시장 상황을 전제로 하며, 기준일 이후에 생긴 "
    "사건은 반영하지 않았다.",
    "본 평가는 대상 기술의 사업화를 전제로 한 가치 평가이며, 권리의 유효성이나 침해 여부에 대한 "
    "법률 의견이 아니다.",
]


def _clean_text(v: str) -> str:
    v = strip_control(v).strip()
    if len(v) > MAX_TEXT:
        raise ValueError(f"{MAX_TEXT}자 이하로 적으세요")
    return v


def _clean_lines(v: list[str]) -> list[str]:
    lines = [strip_control(x).strip() for x in v]
    lines = [x for x in lines if x]
    if len(lines) > MAX_LIMITATIONS:
        raise ValueError(f"제한조건은 {MAX_LIMITATIONS}개 이하로 적으세요")
    if any(len(x) > MAX_TEXT for x in lines):
        raise ValueError(f"제한조건 한 줄은 {MAX_TEXT}자 이하로 적으세요")
    return lines


class EngagementDefaults(BaseModel):
    """기관이 정한 평가 기본사항 기본 문구 (Phase G1). 빈 칸은 내장 기본 문구를 쓴다.

    새 프로젝트를 만들 때 프로젝트에 복사하므로, 나중에 바꿔도 진행 중인 평가는 바뀌지 않는다.
    """

    value_basis: str = Field(default="", description="가치 기준")
    standards: str = Field(default="", description="적용 법규·기준 (일반)")
    standards_in_kind: str = Field(default="", description="적용 법규·기준 (현물출자)")
    limitations: list[str] = Field(default_factory=list, description="제반 가정 및 제한조건")

    _text = field_validator("value_basis", "standards", "standards_in_kind")(_clean_text)
    _lines = field_validator("limitations")(_clean_lines)

    def changed_fields(self, other: EngagementDefaults) -> list[str]:
        return [k for k in type(self).model_fields if getattr(self, k) != getattr(other, k)]


class Engagement(BaseModel):
    client: str = Field(default="", description="의뢰자")
    client_request: str = Field(default="", description="의뢰자의 기술평가 요구사항")
    scope: str = Field(
        default="", description="평가대상과 평가범위 (대상 특허 번호, 기술의 범위, 적용 제품)"
    )
    value_basis: str = Field(default=DEFAULT_VALUE_BASIS, description="가치 기준")
    method_rationale: str = Field(default="", description="평가방법 선택 사유")
    standards: str = Field(default=COMMON_STANDARDS, description="적용 법규·기준")
    limitations: list[str] = Field(
        default_factory=lambda: list(DEFAULT_LIMITATIONS), description="제반 가정 및 제한조건"
    )

    _text = field_validator(
        "client", "client_request", "scope", "value_basis", "method_rationale", "standards"
    )(_clean_text)
    _lines = field_validator("limitations")(_clean_lines)

    @classmethod
    def for_purpose(cls, purpose: str, defaults: EngagementDefaults | None = None) -> Engagement:
        """새 프로젝트의 기본값: 기관 문구가 있으면 그것, 없으면 내장 문구."""
        d = defaults or EngagementDefaults()
        in_kind = purpose == "in_kind_contribution"
        standards = (d.standards_in_kind if in_kind else d.standards) or PURPOSE_STANDARDS.get(
            purpose, COMMON_STANDARDS
        )
        return cls(
            value_basis=d.value_basis or DEFAULT_VALUE_BASIS,
            standards=standards,
            limitations=list(d.limitations) or list(DEFAULT_LIMITATIONS),
        )

    @classmethod
    def load(
        cls,
        data: dict[str, Any] | None,
        purpose: str,
        defaults: EngagementDefaults | None = None,
    ) -> Engagement:
        """저장된 값. 기본사항을 저장한 적 없는 예전 프로젝트(빈 값)는 기본값으로 시작한다."""
        if not data:
            return cls.for_purpose(purpose, defaults)
        return cls.model_validate(data)

    def missing(self) -> list[tuple[str, str, str]]:
        """빠진 필수 기재사항: (QA 코드, 심각도, 설명)."""
        out = []
        if not self.client:
            out.append(("REQ_CLIENT", "error", "의뢰자"))
        if not self.scope:
            out.append(("REQ_SCOPE", "error", "평가대상과 평가범위"))
        if not self.value_basis:
            out.append(("REQ_VALUE_BASIS", "error", "가치 기준"))
        if not self.method_rationale:
            out.append(("REQ_METHOD_RATIONALE", "error", "평가방법 선택 사유"))
        if not self.limitations:
            out.append(("REQ_LIMITATIONS", "error", "제반 가정 및 제한조건"))
        if not self.standards:
            out.append(("REQ_STANDARDS", "warning", "적용 법규·기준"))
        if not self.client_request:
            out.append(("REQ_CLIENT_REQUEST", "warning", "의뢰자의 요구사항"))
        return out


class Assessor(BaseModel):
    """보고서 '평가자의 적격성'의 한 줄."""

    role: str
    name: str
    qualification: str = ""
