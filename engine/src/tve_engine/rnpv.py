"""rNPV: 위험조정 순현재가치 (2021 실무가이드 Ⅴ장, pp.149~190).

제약·바이오 기술처럼 임상·허가를 통과해야 사업화되는 기술에 쓴다. 연도별 현재가치에 그 해의
신약 승인확률(누적 성공확률)을 곱한다.

    일반 rNPV        = Σ 현금흐름ₜ × 기술기여도 × 신약 승인확률ₜ ÷ (1+r)ᵗ            (p.154)
    로열티 기반 rNPV = Σ (로열티 수입ₜ − 기술개발비용ₜ − 법인세ₜ) × 신약 승인확률ₜ ÷ (1+r)ᵗ  (p.156)

신약 승인확률은 현재 단계 동안 100%이고, 다음 단계부터 앞 단계 성공확률을 차례로 곱한다.
출시 후에는 모든 단계의 성공확률을 곱한 값이다 (pp.172~173). 사업화 위험은 승인확률에 반영하므로
할인율에 기술사업화 위험프리미엄을 넣지 않는다 (p.168).
"""

from __future__ import annotations

from .cashflow import TaxSchedule
from .models import (
    DevelopmentStage,
    Period,
    RnpvInput,
    RnpvResult,
    RnpvYear,
    YearRow,
)
from .trace import Recorder

LAUNCH = "출시"


def approval_schedule(stages: list[DevelopmentStage], periods: int) -> list[tuple[str, float]]:
    """기간별 (단계 이름, 신약 승인확률). 단계 기간을 다 쓰면 그 뒤는 출시."""
    schedule: list[tuple[str, float]] = []
    probability = 1.0
    for stage in stages:
        schedule += [(stage.name, probability)] * stage.years
        probability *= stage.success_rate
    if len(schedule) < periods:
        schedule += [(LAUNCH, probability)] * (periods - len(schedule))
    return schedule[:periods]


def cumulative_probability(stages: list[DevelopmentStage]) -> float:
    p = 1.0
    for s in stages:
        p *= s.success_rate
    return p


def _by_period(items: list[object], n: int, label: str, rec: Recorder) -> list[float]:
    values = [0.0] * n
    for item in items:
        period, amount = item.period, item.amount  # type: ignore[attr-defined]
        if period > n:
            rec.warn(f"{label}의 {period}번째 기간이 현금흐름 추정기간({n}년) 밖이라 뺍니다")
            continue
        values[period - 1] += amount
    return values


def evaluate_rnpv(
    inp: RnpvInput,
    *,
    periods: tuple[Period, ...],
    revenue: tuple[float, ...],
    tax: TaxSchedule,
    discount_rate: float,
    income_rows: list[YearRow],
    royalty_rate: float | None,
    lead_years: int,
    tech_risk_in_discount: bool,
    rec: Recorder,
) -> RnpvResult:
    rec.assume(f"rnpv.{inp.variant}")
    n = len(periods)
    schedule = approval_schedule(inp.stages, n)
    stage_years = sum(s.years for s in inp.stages)
    for i, s in enumerate(inp.stages):
        rec.step(
            f"rnpv.stage[{i}]",
            f"{s.name} 성공확률 ({s.years}년)",
            s.success_rate,
            "비율",
            source=s.source or inp.probability_source,
        )
    total_p = rec.step(
        "rnpv.cumulative_probability",
        "출시까지 누적 성공확률",
        cumulative_probability(inp.stages),
        "비율",
        formula="Π 단계별 성공확률",
    )
    if stage_years >= n:
        rec.warn(
            f"개발 단계 기간({stage_years}년)이 현금흐름 추정기간({n}년)보다 길어 출시가 없습니다"
        )
    if lead_years and stage_years != lead_years:
        rec.warn(f"개발 단계 기간 합({stage_years}년)과 사업화 준비기간({lead_years}년)이 다릅니다")
    if tech_risk_in_discount:
        rec.warn(
            "rNPV는 사업화 위험을 신약 승인확률로 반영하므로 할인율에 기술사업화 위험프리미엄을 "
            "넣지 않습니다 (p.168, 위험 이중 반영)"
        )

    rows: list[RnpvYear] = []
    rate: float | None = None
    if inp.variant == "general":
        for row, (stage, p) in zip(income_rows, schedule, strict=True):
            rows.append(
                RnpvYear(
                    period=row.period,
                    stage=stage,
                    approval_probability=p,
                    revenue=row.revenue,
                    cash_flow=row.tech_fcf,
                    discount_factor=row.discount_factor,
                    pv=row.tech_pv,
                    risk_adjusted_pv=row.tech_pv * p,
                )
            )
        formula = "Σ 기술 현금흐름 현재가치 × 신약 승인확률"
    else:
        rate = inp.royalty_rate if inp.royalty_rate is not None else royalty_rate
        assert rate is not None
        rate = rec.step("rnpv.royalty_rate", "경상로열티율", rate, "비율")
        fronts = _by_period(list(inp.front_payments), n, "Front 수입", rec)
        costs = _by_period(list(inp.development_costs), n, "기술개발비용", rec)
        for i, (period, rev, (stage, p)) in enumerate(zip(periods, revenue, schedule, strict=True)):
            running = rev * rate * period.length
            pre_tax = running + fronts[i] - costs[i]
            tax_amount = tax.period_tax(pre_tax, period.length)
            cash = pre_tax - tax_amount
            factor = (1 + discount_rate) ** -period.timing
            pv = cash * factor
            rows.append(
                RnpvYear(
                    period=period,
                    stage=stage,
                    approval_probability=p,
                    revenue=rev,
                    running_royalty=running,
                    front=fronts[i],
                    development_cost=costs[i],
                    tax=tax_amount,
                    cash_flow=cash,
                    discount_factor=factor,
                    pv=pv,
                    risk_adjusted_pv=pv * p,
                )
            )
        formula = "Σ (로열티 수입 − 개발비용 − 법인세) × 할인계수 × 신약 승인확률"
    for r in rows:
        y = r.period.year
        rec.step(
            f"rnpv.probability[{y}]",
            f"{y}년 신약 승인확률 ({r.stage})",
            r.approval_probability,
            "비율",
        )
        rec.step(f"rnpv.pv[{y}]", f"{y}년 위험조정 현재가치", r.risk_adjusted_pv, "금액")
    unadjusted = rec.step(
        "rnpv.unadjusted", "승인확률 적용 전 현재가치 합계", sum(r.pv for r in rows), "금액"
    )
    value = rec.step(
        "value.rnpv",
        "기술가치 (rNPV)" if inp.variant == "general" else "기술가치 (로열티 기반 rNPV)",
        sum(r.risk_adjusted_pv for r in rows),
        "금액",
        formula=formula,
    )
    if value < 0:
        rec.warn(
            "rNPV에 의한 기술가치가 음수입니다. 단계별 성공확률과 현금흐름(개발비용 등) 가정을 "
            "확인하세요"
        )
    return RnpvResult(
        variant=inp.variant,
        value=value,
        unadjusted_value=unadjusted,
        cumulative_probability=total_p,
        royalty_rate=rate,
        table=rows,
    )
