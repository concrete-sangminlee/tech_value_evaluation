"""에이전트 산출물: 파라미터 제안(Proposal)과 정성 분석 결과(Finding).

에이전트는 확정값을 바꾸지 못한다. 근거가 검증된 제안만 남기고, 평가자가 수용·거절한다.
수용된 제안은 ``apply_proposals``로 엔진 입력(ValuationInput) 초안에 반영된다.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from ..evidence.models import Evidence

ValueKind = Literal["number", "number_list", "int_list", "text"]

# 에이전트가 제안할 수 있는 엔진 입력 경로 (ValuationInput 기준)
PARAMETERS: dict[str, tuple[ValueKind, str]] = {
    "revenue.base_year_revenue": ("number", "직전 연도 실적 매출"),
    "revenue.values": ("number_list", "연도별 추정 매출"),
    "revenue.growth_rates": ("number_list", "연도별 매출 성장률"),
    "revenue.market_size": ("number_list", "연도별 시장 규모"),
    "revenue.market_share": ("number_list", "연도별 점유율"),
    "operating.cogs_ratio": ("number", "매출원가율"),
    "operating.sga_ratio": ("number", "판관비율"),
    "operating.depreciation_ratio": ("number", "감가상각비율"),
    "operating.capex_ratio": ("number", "자본적지출 비율"),
    "operating.nwc_ratio": ("number", "순운전자본 비율"),
    "economic_life.tct.q1": ("number", "TCT 1사분위"),
    "economic_life.tct.median": ("number", "TCT 중앙값"),
    "economic_life.tct.q3": ("number", "TCT 3사분위"),
    "economic_life.tct.ipc": ("text", "대표 IPC"),
    "economic_life.factor_scores": ("int_list", "기술수명 영향요인 점수"),
    "economic_life.legal_remaining_years": ("number", "권리 법적 잔존기간(년)"),
    "economic_life.elapsed_since_registration": ("number", "특허 등록 후 경과연수"),
    "contribution.industry_factor.value": ("number", "산업기술요소"),
    "contribution.tech_share": ("number", "기술의 비중"),
    "contribution.tech_strength.technical_scores": ("int_list", "기술성 평가 점수 10개"),
    "contribution.tech_strength.business_scores": ("int_list", "사업성 평가 점수 10개"),
    "discount_rate.buildup.risk_free_rate": ("number", "무위험이자율"),
    "discount_rate.buildup.beta": ("number", "베타"),
    "discount_rate.buildup.market_risk_premium": ("number", "시장위험프리미엄"),
    "discount_rate.buildup.size_premium": ("number", "규모 프리미엄"),
    "discount_rate.buildup.tech_risk_premium": ("number", "기술사업화 위험프리미엄"),
    "discount_rate.buildup.tech_risk_scores": ("int_list", "기술사업화 위험 평가 점수"),
    "discount_rate.buildup.base_cost_of_debt": ("number", "기준 차입금리"),
    "discount_rate.buildup.debt_ratio": ("number", "타인자본 비중"),
    "discount_rate.buildup.marginal_tax_rate": ("number", "한계세율"),
    # 로열티공제법 (기술이전, IP 담보 모델 Ⅱ)
    "royalty.base_rate.operating_margin": ("number", "영업이익률 (상관행법)"),
    "royalty.base_rate.industry.industry_code": ("text", "로열티율 통계 업종 코드"),
    "royalty.base_rate.industry.q1": ("number", "업종 로열티율 Q1"),
    "royalty.base_rate.industry.median": ("number", "업종 로열티율 중앙값"),
    "royalty.base_rate.industry.q3": ("number", "업종 로열티율 Q3"),
    "royalty.adjustment.scores": ("int_list", "조정계수1 평가 점수 15개 (−2~+2)"),
    "royalty.pioneering_rate": ("number", "개척률"),
    "royalty.adjustment2.scores": ("int_list", "조정계수2 평가 점수 10개 (1~5, 모델 Ⅱ)"),
    "royalty.ip_validity.scores": ("number_list", "지식재산 유효성 점수 8개 (5점 척도, 모델 Ⅱ)"),
}

Confidence = Literal["low", "medium", "high"]
Status = Literal["proposed", "accepted", "rejected", "superseded"]


class Proposal(BaseModel):
    id: str
    key: str
    value: float | list[float] | list[int] | str
    unit: str | None = None
    rationale: str
    evidence: list[Evidence]
    agent: str
    confidence: Confidence = "medium"
    status: Status = "proposed"
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @property
    def label(self) -> str:
        return PARAMETERS.get(self.key, ("text", self.key))[1]


class Finding(BaseModel):
    """보고서 서술에 쓰일 정성 분석 (예: 권리성, 기술 차별성, 경쟁 구도)."""

    id: str
    topic: str
    text: str
    evidence: list[Evidence]
    agent: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


FINDING_TOPICS = {
    "tech.overview": "기술 개요",
    "tech.differentiation": "기술 차별성·수준",
    "patent.rights": "권리성 (청구항·권리범위·법적 상태)",
    "patent.collateral": "담보 처분 가능성",
    "market.overview": "시장 현황·전망",
    "market.competition": "경쟁 구도",
    "business.plan": "사업화 계획·실적",
    "business.risks": "사업화 위험",
}


def coerce_value(key: str, value: Any) -> float | list[float] | list[int] | str:
    """제안 값을 경로의 형식에 맞게 검증·변환한다. 맞지 않으면 ValueError."""
    if key not in PARAMETERS:
        raise ValueError(f"제안할 수 없는 파라미터입니다: {key}")
    kind = PARAMETERS[key][0]
    if kind == "number":
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValueError(f"{key}: 숫자여야 합니다")
        return float(value)
    if kind == "text":
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key}: 문자열이어야 합니다")
        return value.strip()
    if not isinstance(value, list) or not value:
        raise ValueError(f"{key}: 값 목록이어야 합니다")
    if kind == "int_list":
        if not all(isinstance(v, int) and not isinstance(v, bool) for v in value):
            raise ValueError(f"{key}: 정수 목록이어야 합니다")
        return [int(v) for v in value]
    if not all(isinstance(v, int | float) and not isinstance(v, bool) for v in value):
        raise ValueError(f"{key}: 숫자 목록이어야 합니다")
    return [float(v) for v in value]


def apply_proposals(base: dict[str, Any], proposals: list[Proposal]) -> dict[str, Any]:
    """수용된 제안을 엔진 입력 딕셔너리에 반영한 새 딕셔너리를 돌려준다."""
    import copy

    out = copy.deepcopy(base)
    for p in proposals:
        if p.status != "accepted":
            continue
        node = out
        *parents, leaf = p.key.split(".")
        for part in parents:
            node = node.setdefault(part, {})
        node[leaf] = p.value
    return out
