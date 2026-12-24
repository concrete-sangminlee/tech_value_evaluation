"""현물출자 과대평가 방지 점검 (docs/domain/purposes.md §3, R-IK-3).

현물출자 평가는 법원 보고(검사인 조사 갈음)에 쓰이므로 출자 가액이 기술가치를 넘으면 안 된다.
결론 금액뿐 아니라 방법별 결과·민감도·시나리오 중 가장 낮은 값(보수적 하한)과도 비교한다.
판정 기준은 엔진의 점검 규칙이며 법령 기준이 아니다. 기관 기준에 맞춰 조정한다.
"""

from __future__ import annotations

import math
from typing import Literal

from .models import (
    InKindCheck,
    InKindInput,
    InKindResult,
    OneWaySensitivity,
    ValuationInput,
    ValuationResult,
    VerificationStatus,
)
from .money import format_money


def _sensitivity_candidates(s: OneWaySensitivity, prefix: str) -> list[tuple[float, str]]:
    return [
        (
            p.tech_value,
            f"{prefix} {s.label} "
            + (f"×{p.shift:g}" if s.shift_kind == "multiplier" else f"{p.shift:+g}"),
        )
        for p in s.points
        if p.tech_value is not None
    ]


def _conservative(result: ValuationResult) -> tuple[float, str]:
    candidates: list[tuple[float, str]] = [(result.concluded_value, "최종 평가액")]
    candidates.append((result.tech_value, "기술요소법"))
    if result.royalty is not None:
        candidates.append((result.royalty.value, "로열티공제법"))
    if result.rnpv is not None:
        candidates.append((result.rnpv.value, "rNPV"))
    if result.cost is not None:
        candidates.append((result.cost.value, "원가접근법"))
    if result.market is not None:
        candidates.append((result.market.value, "시장접근법"))
    if result.conclusion is not None:
        candidates += [(o.value, o.method) for o in result.conclusion.outcomes]
    if result.sensitivity is not None:
        for s in result.sensitivity.one_way:
            candidates += _sensitivity_candidates(s, "민감도")
    if result.royalty is not None:
        for s in result.royalty.sensitivity:
            candidates += _sensitivity_candidates(s, "민감도 로열티공제법")
    candidates += [(sc.tech_value, f"시나리오 '{sc.name}'") for sc in result.scenarios]
    value, basis = min(candidates, key=lambda c: c[0])
    return value, basis


def check_in_kind(inp: ValuationInput, result: ValuationResult) -> InKindResult:
    ik: InKindInput | None = inp.in_kind
    assert ik is not None
    checks: list[InKindCheck] = []

    def add(code: str, severity: Literal["error", "warning", "info"], message: str) -> None:
        checks.append(InKindCheck(code=code, severity=severity, message=message))

    amount = ik.contribution_amount
    value = result.concluded_value
    conservative, basis = _conservative(result)
    unit = inp.meta.currency_unit.value

    if not (math.isfinite(value) and math.isfinite(conservative)):
        add("IK_NOT_FINITE", "error", "평가액이 숫자가 아닙니다 (입력값을 확인하세요)")
    elif amount > value:
        add(
            "IK_OVER_VALUE",
            "error",
            f"출자 가액 {format_money(amount, unit)}{unit}이 평가액 "
            f"{format_money(value, unit)}{unit}을 넘습니다",
        )
    elif amount > conservative:
        add(
            "IK_OVER_CONSERVATIVE",
            "warning",
            f"출자 가액이 보수적 하한({basis}) {format_money(conservative, unit)}{unit}을 "
            "넘습니다. 하한을 넘는 근거를 보고서에 설명하세요",
        )
    elif conservative > 0 and amount > conservative * ik.margin_warning:
        add(
            "IK_THIN_MARGIN",
            "warning",
            f"출자 가액이 보수적 하한의 {amount / conservative:.0%}입니다 "
            f"(경고 기준 {ik.margin_warning:.0%})",
        )

    if inp.sensitivity is None:
        add("IK_NO_SENSITIVITY", "error", "현물출자 평가에는 민감도 분석이 필요합니다")
    if not inp.scenarios:
        add("IK_NO_SCENARIO", "warning", "보수적 시나리오를 1개 이상 넣으세요")
    if result.conclusion is not None and result.conclusion.value > result.conclusion.high:
        add("IK_ABOVE_METHODS", "error", "최종 평가액이 방법별 결과의 최댓값보다 큽니다")
    non_guide = [
        a.description for a in result.assumptions if a.status != VerificationStatus.VERIFIED
    ]
    if non_guide:
        add(
            "IK_NON_GUIDE",
            "warning",
            "원문 확인 전이거나 가이드 외 방식이 쓰였습니다: " + "; ".join(non_guide),
        )
    if any(r.status == VerificationStatus.EXAMPLE for r in result.references):
        add("IK_EXAMPLE_REFERENCE", "error", "예시 기준표로는 현물출자 평가를 할 수 없습니다")
    if ik.holding_company:
        add(
            "IK_HOLDING_COMPANY",
            "info",
            "기술지주회사 출자: 기술이전법 제21조의3⑥·제21조의4③에 따라 "
            "제23조①(감정 간주)을 준용합니다",
        )

    return InKindResult(
        contribution_amount=amount,
        concluded_value=value,
        conservative_value=conservative,
        conservative_basis=basis,
        coverage=value / amount,
        conservative_coverage=conservative / amount,
        price_per_share=amount / ik.shares if ik.shares else None,
        checks=checks,
    )
