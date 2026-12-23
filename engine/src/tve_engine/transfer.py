"""기술이전 평가 보조 계산: 복수 방법 조정, 기술료 구조, 권리 유형 비교.

근거와 요구사항은 docs/domain/purposes.md §2.

- 복수 방법 조정(R-TT-2): 「기술평가기준 운영지침」은 복수 평가방법 병행을 권고한다. 방법별 결과를
  가중평균하고 범위(최소~최대)를 함께 제시한다. 가중치는 평가자가 정하며 근거를 남긴다.
- 기술료 구조(R-TT-3): 기술가치(현재가치)를 정액기술료와 경상기술료로 나눈다. 정액 비중은 협상
  변수이고, 경상기술료율은 남은 가치가 예상 매출의 현재가치에서 회수되도록 역산한다.
- 권리 유형 비교(R-TT-4): 양도·전용실시권·통상실시권별 배수는 평가자 입력이다 (공식 기준 없음).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal

from pydantic import Field, model_validator

from .models import (
    ConclusionInput,
    ConclusionResult,
    CurrencyUnit,
    MethodOutcome,
    Ratio,
    StrictModel,
)
from .money import format_money

# ---------------------------------------------------------------------------
# 복수 방법 조정
# ---------------------------------------------------------------------------


class MethodValue(StrictModel):
    method: str = Field(description="예: 로열티공제법, 기술요소법, 거래사례비교법, 원가법")
    value: float
    weight: float = Field(ge=0, description="가중치 (합이 1이 아니어도 정규화한다)")
    rationale: str | None = Field(default=None, description="가중치·채택 근거")


class ReconciliationInput(StrictModel):
    methods: list[MethodValue] = Field(min_length=1)
    spread_warning: float = Field(
        default=0.5, gt=0, description="최대/최소 차이가 가중평균의 이 비율을 넘으면 경고"
    )

    @model_validator(mode="after")
    def _check(self) -> ReconciliationInput:
        if sum(m.weight for m in self.methods) <= 0:
            raise ValueError("가중치 합이 0입니다. 채택할 방법에 양의 가중치를 주세요")
        names = [m.method for m in self.methods]
        if len(names) != len(set(names)):
            raise ValueError("방법 이름이 중복됩니다")
        return self


class ReconciliationResult(StrictModel):
    value: float = Field(description="가중평균 기술가치")
    low: float
    high: float
    weights: dict[str, float] = Field(description="정규화한 가중치")
    warnings: list[str]


def reconcile(
    inp: ReconciliationInput, unit: CurrencyUnit = CurrencyUnit.MILLION_WON
) -> ReconciliationResult:
    total = sum(m.weight for m in inp.methods)
    weights = {m.method: m.weight / total for m in inp.methods}
    value = sum(m.value * weights[m.method] for m in inp.methods)
    adopted = [m for m in inp.methods if m.weight > 0]
    low = min(m.value for m in inp.methods)
    high = max(m.value for m in inp.methods)
    warnings: list[str] = []
    if len(adopted) < 2:
        warnings.append("채택한 방법이 1개입니다. 복수 평가방법 병행 권고를 확인하세요")
    if value > 0 and (high - low) / value > inp.spread_warning:
        warnings.append(
            f"방법 간 차이가 큽니다 (최소 {format_money(low, unit)}, "
            f"최대 {format_money(high, unit)}). "
            "차이 원인을 보고서에 설명하세요"
        )
    for m in inp.methods:
        if m.weight > 0 and not m.rationale:
            warnings.append(f"'{m.method}' 가중치 근거가 없습니다")
    if any(m.value < 0 for m in adopted):
        warnings.append("음수 결과를 가진 방법이 채택되었습니다")
    return ReconciliationResult(value=value, low=low, high=high, weights=weights, warnings=warnings)


def conclude(inp: ConclusionInput, engine_values: dict[str, float]) -> ConclusionResult:
    """엔진이 계산한 방법(기술요소법·로열티공제법)과 외부 방법 결과로 최종 평가액을 정한다.

    가중평균은 한 가지 방식일 뿐이다. 기계적인 평균·가중은 권하지 않으므로(평가 기준) 사유를
    필수로 받고, 채택 방식과 범위를 결과에 함께 남긴다.
    """
    values = dict(engine_values)
    for ext in inp.external:
        if ext.method in values:
            raise ValueError(f"외부 방법 이름이 엔진 방법과 겹칩니다: {ext.method}")
        values[ext.method] = ext.value
    unknown = set(inp.weights) - set(values)
    if unknown:
        raise ValueError(f"결과가 없는 방법에 가중치를 주었습니다: {sorted(unknown)}")
    low, high = min(values.values()), max(values.values())
    if inp.method == "weighted":
        raw = dict(inp.weights)
        for ext in inp.external:
            if ext.weight > 0:
                raw[ext.method] = ext.weight  # 외부 방법은 자기 항목의 weight로도 줄 수 있다
        total = sum(raw.values())
        weights = {k: raw.get(k, 0.0) / total for k in values}
        value = sum(values[k] * w for k, w in weights.items())
    elif inp.method == "selected":
        if inp.selected not in values:
            raise ValueError(f"채택한 방법의 결과가 없습니다: {inp.selected}")
        weights = {k: 1.0 if k == inp.selected else 0.0 for k in values}
        value = values[inp.selected]
    else:
        assert inp.value is not None
        weights = {}
        value = inp.value
    outcomes = [
        MethodOutcome(method=k, value=v, weight=weights.get(k) if weights else None)
        for k, v in values.items()
    ]
    return ConclusionResult(
        method=inp.method,
        value=value,
        low=low,
        high=high,
        outcomes=outcomes,
        rationale=inp.rationale,
    )


def conclusion_warnings(
    result: ConclusionResult,
    unit: CurrencyUnit = CurrencyUnit.MILLION_WON,
    spread_warning: float = 0.5,
) -> list[str]:
    warnings = []
    if len(result.outcomes) < 2:
        warnings.append("평가방법이 1개입니다. 복수 평가방법 권고(운영지침 제48조)를 확인하세요")
    if result.value < 0:
        warnings.append("최종 평가액이 음수입니다. 채택한 방법과 가정을 확인하세요")
    if result.high - result.low > spread_warning * max(result.value, 0):
        warnings.append(
            f"방법 간 차이가 큽니다 (최소 {format_money(result.low, unit)}, "
            f"최대 {format_money(result.high, unit)}). "
            "차이 원인을 보고서에 설명하세요"
        )
    if not result.low <= result.value <= result.high:
        warnings.append("최종 평가액이 방법별 결과 범위 밖에 있습니다")
    return warnings


# ---------------------------------------------------------------------------
# 기술료 구조
# ---------------------------------------------------------------------------


class LicenseFeeInput(StrictModel):
    tech_value: float = Field(gt=0, description="기술가치 (현재가치)")
    upfront_share: Ratio = Field(description="정액기술료 비중 (기술가치 대비)")
    revenues: list[float] = Field(min_length=1, description="실시 기간 연도별 예상 매출")
    discount_rate: float = Field(gt=0, lt=1)
    timing: Literal["end_of_year", "mid_year"] = "end_of_year"
    minimum_upfront: float = Field(
        default=0.0, ge=0, description="최소 정액기술료 (출원·등록·유지 비용 등)"
    )


class LicenseFeeResult(StrictModel):
    upfront: float
    running_rate: float = Field(description="경상기술료율 (매출 대비)")
    running_pv: float
    revenue_pv: float
    yearly_running: list[float]
    warnings: list[str]


def license_fee_structure(
    inp: LicenseFeeInput, unit: CurrencyUnit = CurrencyUnit.MILLION_WON
) -> LicenseFeeResult:
    """정액기술료 = 기술가치 × 정액 비중, 경상기술료율 = 남은 가치 ÷ 매출 현재가치."""
    warnings: list[str] = []
    upfront = inp.tech_value * inp.upfront_share
    if upfront < inp.minimum_upfront:
        warnings.append(
            f"정액기술료 {format_money(upfront, unit)}가 최소 기준 "
            f"{format_money(inp.minimum_upfront, unit)}보다 작아 "
            "최소 기준으로 올립니다"
        )
        upfront = min(inp.minimum_upfront, inp.tech_value)
    shift = 0.5 if inp.timing == "mid_year" else 1.0
    factors = [1 / (1 + inp.discount_rate) ** (i + shift) for i in range(len(inp.revenues))]
    revenue_pv = sum(r * f for r, f in zip(inp.revenues, factors, strict=True))
    remaining = inp.tech_value - upfront
    if revenue_pv <= 0:
        if remaining > 0:
            raise ValueError("예상 매출의 현재가치가 0이라 경상기술료율을 계산할 수 없습니다")
        rate = 0.0
    else:
        rate = remaining / revenue_pv
    if rate > 0.1:
        warnings.append(f"경상기술료율 {rate:.2%}가 높습니다. 업종 로열티율 통계와 비교하세요")
    yearly = [r * rate for r in inp.revenues]
    return LicenseFeeResult(
        upfront=upfront,
        running_rate=rate,
        running_pv=remaining,
        revenue_pv=revenue_pv,
        yearly_running=yearly,
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# 권리 유형 비교
# ---------------------------------------------------------------------------


class RightsScenario(StrictModel):
    name: Literal["양도", "전용실시권", "통상실시권"]
    multiplier: float = Field(gt=0, le=1, description="양도 대비 가치 배수 (평가자 입력)")
    rationale: str | None = None


class RightsComparison(StrictModel):
    name: str
    value: float
    multiplier: float
    rationale: str | None


def compare_rights(
    tech_value: float, scenarios: Sequence[RightsScenario]
) -> list[RightsComparison]:
    """권리 유형별 가치. 배수는 공식 기준이 없어 평가자가 근거와 함께 정한다.

    전용실시권 ≥ 통상실시권 순서가 지켜지지 않으면 오류로 본다.
    """
    by_name = {s.name: s for s in scenarios}
    if (
        "전용실시권" in by_name
        and "통상실시권" in by_name
        and by_name["통상실시권"].multiplier > by_name["전용실시권"].multiplier
    ):
        raise ValueError("통상실시권 배수가 전용실시권보다 큽니다")
    return [
        RightsComparison(
            name=s.name,
            value=tech_value * s.multiplier,
            multiplier=s.multiplier,
            rationale=s.rationale,
        )
        for s in scenarios
    ]
