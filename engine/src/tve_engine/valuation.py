"""기술요소법(소득접근법) 가치 산정.

흐름: 입력 검증 → 파라미터 확정(resolve) → 연도별 현금흐름 계산(compute) → 민감도·시나리오.
확정 단계는 계산 추적을 남기고, 계산 단계는 확정된 파라미터만으로 동작하는 순수 계산이다.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any

from . import __version__
from .cashflow import (
    OperatingRatios,
    TaxSchedule,
    compute_rows,
    expand_series,
    resolve_revenue,
    resolve_tax,
)
from .contribution import resolve_contribution
from .cost import evaluate_cost
from .discount import resolve_discount_rate
from .in_kind import check_in_kind
from .life import resolve_life
from .models import (
    ContributionResult,
    DiscountRateResult,
    LifeResult,
    OneWayPoint,
    OneWaySensitivity,
    Period,
    ScenarioResult,
    SensitivityInput,
    SensitivityResult,
    TwoWaySensitivity,
    ValuationInput,
    ValuationResult,
    YearRow,
)
from .reference import ReferenceStore
from .rnpv import evaluate_rnpv
from .royalty import evaluate_royalty
from .trace import NullRecorder, Recorder
from .transfer import conclude, conclusion_warnings


@dataclass(frozen=True)
class Resolved:
    """계산에 들어가는 확정 파라미터."""

    periods: tuple[Period, ...]
    revenue: tuple[float, ...]
    base_year_revenue: float
    ratios: OperatingRatios
    tax: TaxSchedule
    contribution: float
    discount_rate: float
    life_years: float

    def compute(self) -> list[YearRow]:
        return compute_rows(
            self.periods,
            self.revenue,
            self.base_year_revenue,
            self.ratios,
            self.tax,
            self.contribution,
            self.discount_rate,
        )


@dataclass(frozen=True)
class Evaluation:
    """평가 1건의 전체 산출물. 엑셀 내보내기처럼 확정 파라미터가 필요한 곳에서 쓴다."""

    input: ValuationInput
    resolved: Resolved
    result: ValuationResult


def evaluate(inp: ValuationInput, store: ReferenceStore | None = None) -> ValuationResult:
    return evaluate_full(inp, store).result


def evaluate_full(inp: ValuationInput, store: ReferenceStore | None = None) -> Evaluation:
    store = store or ReferenceStore.builtin()
    rec = Recorder()
    life, contribution, discount, resolved = _resolve(inp, store, rec)

    rec.assume("method.tech_factor")
    rec.assume("fcf.definition")
    if inp.operating.investment_recovery:
        rec.assume("fcf.investment_recovery")
    rec.assume("nwc.base_year")
    rec.assume(
        "discount.mid_year" if inp.discounting.convention == "mid_year" else "discount.end_of_year"
    )

    rows = resolved.compute()
    _trace_rows(rows, rec)
    tech_value = rec.step(
        "value.tech",
        "기술가치",
        sum(row.tech_pv for row in rows),
        "금액",
        formula="Σ 기술 현금흐름 × 할인계수",
        inputs=[f"tech_pv[{row.period.year}]" for row in rows],
    )
    business_value = rec.step(
        "value.business",
        "사업가치 (참고: 기술기여도 적용 전)",
        sum(row.business_pv for row in rows),
        "금액",
        formula="Σ 기간 FCF × 할인계수",
    )
    if tech_value < 0:
        rec.warn("기술가치가 음수입니다. 현금흐름 가정을 확인하세요")

    sensitivity = _sensitivity(inp, store, resolved, inp.sensitivity) if inp.sensitivity else None
    scenarios = [_scenario(inp, store, s.name, s.description, s.overrides) for s in inp.scenarios]

    royalty = None
    if inp.royalty is not None:
        deltas = (inp.sensitivity or SensitivityInput()).discount_rate_deltas
        royalty = evaluate_royalty(
            inp.royalty,
            periods=resolved.periods,
            revenue=resolved.revenue,
            tax=resolved.tax,
            discount_rate=resolved.discount_rate,
            discount_rate_deltas=deltas,
            contribution_tech_share=contribution.tech_share,
            rec=rec,
            purpose=inp.meta.purpose.value,
        )
    rnpv = None
    if inp.rnpv is not None:
        b = inp.discount_rate.buildup
        rnpv = evaluate_rnpv(
            inp.rnpv,
            periods=resolved.periods,
            revenue=resolved.revenue,
            tax=resolved.tax,
            discount_rate=resolved.discount_rate,
            income_rows=rows,
            royalty_rate=royalty.final_rate if royalty is not None else None,
            lead_years=life.lead_years,
            tech_risk_in_discount=inp.discount_rate.method == "wacc_buildup"
            and b is not None
            and (bool(b.tech_risk_scores) or bool(b.tech_risk_premium)),
            rec=rec,
        )
    cost = evaluate_cost(inp.cost, rec) if inp.cost is not None else None
    conclusion = None
    if inp.conclusion is not None:
        engine_values = {"기술요소법": tech_value}
        if royalty is not None:
            engine_values["로열티공제법"] = royalty.value
        if rnpv is not None:
            engine_values["rNPV"] = rnpv.value
        if cost is not None:
            engine_values["원가접근법"] = cost.value
        conclusion = conclude(inp.conclusion, engine_values)
        rec.step(
            "value.concluded",
            "최종 평가액 (복수 방법 결론)",
            conclusion.value,
            "금액",
            formula={
                "weighted": "방법별 결과의 가중평균",
                "selected": "채택 방법의 결과",
                "manual": "평가자 결정",
            }[conclusion.method],
            note=conclusion.rationale,
        )
        for w in conclusion_warnings(conclusion):
            rec.warn(w)
    elif royalty is not None or rnpv is not None or cost is not None:
        rec.warn("복수 평가방법을 썼다면 결론 방식(conclusion)을 정하세요")

    result = ValuationResult(
        engine_version=__version__,
        meta=inp.meta,
        tech_value=tech_value,
        business_value=business_value,
        economic_life=life,
        discount_rate=discount,
        contribution=contribution,
        tax_method=inp.tax.method,
        table=rows,
        trace=rec.steps,
        assumptions=rec.assumptions,
        references=rec.references,
        warnings=rec.warnings,
        sensitivity=sensitivity,
        scenarios=scenarios,
        royalty=royalty,
        conclusion=conclusion,
        rnpv=rnpv,
        cost=cost,
    )
    if inp.in_kind is not None:
        in_kind = check_in_kind(inp, result)
        for c in in_kind.checks:
            if c.severity != "info":
                rec.warn(f"[현물출자] {c.message}")
        result = result.model_copy(update={"in_kind": in_kind, "warnings": rec.warnings})
    return Evaluation(input=inp, resolved=resolved, result=result)


# ---------------------------------------------------------------------------
# 확정
# ---------------------------------------------------------------------------


def _resolve(
    inp: ValuationInput,
    store: ReferenceStore,
    rec: Recorder,
    *,
    life_override: float | None = None,
) -> tuple[LifeResult, ContributionResult, DiscountRateResult, Resolved]:
    life = resolve_life(
        inp.economic_life,
        inp.meta.start_year,
        inp.discounting.convention,
        rec,
        override_years=life_override,
    )
    periods = life.periods
    n = len(periods)
    revenue = resolve_revenue(inp.revenue, periods, rec)
    op = inp.operating
    ratios = OperatingRatios(
        cogs=tuple(expand_series("operating.cogs_ratio", op.cogs_ratio, n)),
        sga=tuple(expand_series("operating.sga_ratio", op.sga_ratio, n)),
        depreciation=tuple(expand_series("operating.depreciation_ratio", op.depreciation_ratio, n)),
        capex=tuple(expand_series("operating.capex_ratio", op.capex_ratio, n)),
        nwc=tuple(expand_series("operating.nwc_ratio", op.nwc_ratio, n)),
        investment_recovery=op.investment_recovery,
    )
    tax = resolve_tax(inp.tax, inp.meta.currency_unit, store, rec, [p.year for p in periods])
    contribution = resolve_contribution(inp.contribution, inp.meta.methodology, rec)
    discount = resolve_discount_rate(inp.discount_rate, store, rec)
    resolved = Resolved(
        periods=tuple(periods),
        revenue=tuple(revenue),
        base_year_revenue=inp.revenue.base_year_revenue,
        ratios=ratios,
        tax=tax,
        contribution=contribution.value,
        discount_rate=discount.rate,
        life_years=life.years,
    )
    return life, contribution, discount, resolved


def _trace_rows(rows: Sequence[YearRow], rec: Recorder) -> None:
    for row in rows:
        y = row.period.year
        rec.step(
            f"ebit[{y}]", f"{y}년 영업이익", row.ebit, "금액", formula="매출 − 매출원가 − 판관비"
        )
        rec.step(f"tax[{y}]", f"{y}년 법인세", row.tax, "금액")
        rec.step(
            f"fcf[{y}]",
            f"{y}년 기간 FCF",
            row.fcf_period,
            "금액",
            formula="(영업이익 − 법인세 + 감가상각비 − 자본적지출 − 운전자본 증가) × 기간 길이"
            + (" + 투자액 회수" if row.investment_recovery else ""),
            note=f"기간 길이 {row.period.length:g}년" if row.period.length != 1 else None,
        )
        if row.investment_recovery:
            rec.step(
                f"recovery[{y}]",
                f"{y}년 투자액 회수",
                row.investment_recovery,
                "금액",
                formula="(자본적지출 누계 − 감가상각비 누계) + 순운전자본 증가 누계",
            )
        rec.step(
            f"tech_fcf[{y}]",
            f"{y}년 기술 현금흐름",
            row.tech_fcf,
            "금액",
            formula="기간 FCF × 기술기여도",
        )
        rec.step(
            f"discount_factor[{y}]",
            f"{y}년 할인계수",
            row.discount_factor,
            "배",
            formula=f"1 ÷ (1 + 할인율)^{row.period.timing:g}",
        )
        rec.step(
            f"tech_pv[{y}]",
            f"{y}년 기술 현금흐름 현재가치",
            row.tech_pv,
            "금액",
            formula="기술 현금흐름 × 할인계수",
        )


# ---------------------------------------------------------------------------
# 민감도
# ---------------------------------------------------------------------------


def _value(resolved: Resolved) -> float:
    return sum(row.tech_pv for row in resolved.compute())


def _safe(fn: Callable[[], float]) -> float | None:
    try:
        return fn()
    except ValueError:
        return None


def _sensitivity(
    inp: ValuationInput, store: ReferenceStore, base: Resolved, config: SensitivityInput
) -> SensitivityResult:
    def at_rate(delta: float) -> float | None:
        rate = base.discount_rate + delta
        return _value(replace(base, discount_rate=rate)) if 0 < rate < 1 else None

    def at_contribution(multiplier: float) -> float | None:
        value = base.contribution * multiplier
        return _value(replace(base, contribution=value)) if 0 <= value <= 1 else None

    def at_life(delta: float) -> float | None:
        years = base.life_years + delta
        if years <= 0:
            return None
        return _safe(lambda: _value(_resolve(inp, store, NullRecorder(), life_override=years)[3]))

    def at_revenue(multiplier: float) -> float | None:
        if multiplier < 0:
            return None
        scaled = tuple(v * multiplier for v in base.revenue)
        return _value(replace(base, revenue=scaled))

    one_way = [
        OneWaySensitivity(
            parameter="discount_rate",
            label="할인율",
            shift_kind="delta",
            points=[
                OneWayPoint(shift=d, parameter_value=base.discount_rate + d, tech_value=at_rate(d))
                for d in config.discount_rate_deltas
            ],
        ),
        OneWaySensitivity(
            parameter="contribution",
            label="기술기여도",
            shift_kind="multiplier",
            points=[
                OneWayPoint(
                    shift=m, parameter_value=base.contribution * m, tech_value=at_contribution(m)
                )
                for m in config.contribution_multipliers
            ],
        ),
        OneWaySensitivity(
            parameter="economic_life",
            label="경제적 수명",
            shift_kind="delta",
            points=[
                OneWayPoint(shift=d, parameter_value=base.life_years + d, tech_value=at_life(d))
                for d in config.life_deltas
            ],
        ),
        OneWaySensitivity(
            parameter="revenue",
            label="추정 매출 (직전 연도 실적은 고정)",
            shift_kind="multiplier",
            points=[
                OneWayPoint(shift=m, parameter_value=None, tech_value=at_revenue(m))
                for m in config.revenue_multipliers
            ],
        ),
    ]

    two_way = None
    if config.two_way:
        values: list[list[float | None]] = []
        for d in config.discount_rate_deltas:
            rate = base.discount_rate + d
            row: list[float | None] = []
            for m in config.contribution_multipliers:
                contribution = base.contribution * m
                ok = 0 < rate < 1 and 0 <= contribution <= 1
                row.append(
                    _value(replace(base, discount_rate=rate, contribution=contribution))
                    if ok
                    else None
                )
            values.append(row)
        two_way = TwoWaySensitivity(
            row_parameter="discount_rate",
            column_parameter="contribution",
            row_shifts=list(config.discount_rate_deltas),
            column_shifts=list(config.contribution_multipliers),
            values=values,
        )
    return SensitivityResult(one_way=one_way, two_way=two_way)


# ---------------------------------------------------------------------------
# 시나리오
# ---------------------------------------------------------------------------


def deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in patch.items():
        current = merged.get(key)
        if isinstance(value, dict) and isinstance(current, dict):
            merged[key] = deep_merge(current, value)
        else:
            merged[key] = value
    return merged


def _scenario(
    inp: ValuationInput,
    store: ReferenceStore,
    name: str,
    description: str | None,
    overrides: dict[str, Any],
) -> ScenarioResult:
    base = inp.model_dump(mode="json", exclude={"sensitivity", "scenarios"})
    try:
        variant = ValuationInput.model_validate(deep_merge(base, overrides))
        life, contribution, discount, resolved = _resolve(variant, store, NullRecorder())
    except ValueError as exc:
        raise ValueError(f"시나리오 '{name}' 계산 실패: {exc}") from exc
    return ScenarioResult(
        name=name,
        description=description,
        tech_value=_value(resolved),
        economic_life=life.years,
        discount_rate=discount.rate,
        contribution=contribution.value,
    )
