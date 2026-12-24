"""기술요소법(소득접근법) 가치 산정.

흐름: 입력 검증 → 파라미터 확정(resolve) → 연도별 현금흐름 계산(compute) → 민감도·시나리오.
확정 단계는 계산 추적을 남기고, 계산 단계는 확정된 파라미터만으로 동작하는 순수 계산이다.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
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
from .market import evaluate_market
from .models import (
    ContributionResult,
    DiscountRateResult,
    LifeResult,
    OneWayPoint,
    OneWaySensitivity,
    Period,
    RatioSeries,
    ScenarioResult,
    SensitivityInput,
    SensitivityResult,
    TwoWaySensitivity,
    ValuationInput,
    ValuationResult,
    YearRow,
)
from .peers import apply_peers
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
    inp, peers = apply_peers(inp, rec)
    life, contribution, discount, resolved = _resolve(inp, store, rec)

    rec.assume("method.tech_factor")
    rec.assume("fcf.definition")
    if inp.operating.investment_recovery:
        rec.assume("fcf.investment_recovery")
    rec.assume("nwc.base_year")
    if inp.operating.capex_method == "industry_average":
        rec.assume("capex.industry_average")
    rec.assume(
        "discount.mid_year" if inp.discounting.convention == "mid_year" else "discount.end_of_year"
    )

    rows = resolved.compute()
    _trace_rows(rows, resolved.contribution, rec)
    recovery_note = (
        " (마지막 해 투자액 회수는 기간 말 시점으로 할인)"
        if any(_late_recovery(row) for row in rows)
        else ""
    )
    tech_value = rec.step(
        "value.tech",
        "기술가치",
        sum(row.tech_pv for row in rows),
        "금액",
        formula="Σ 기술 현금흐름 × 할인계수" + recovery_note,
        inputs=[f"tech_pv[{row.period.year}]" for row in rows],
    )
    business_value = rec.step(
        "value.business",
        "사업가치 (참고: 기술기여도 적용 전)",
        sum(row.business_pv for row in rows),
        "금액",
        formula="Σ 기간 FCF × 할인계수" + recovery_note,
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
    market = (
        evaluate_market(
            inp.market,
            rec,
            valuation_year=inp.meta.valuation_date.year,
            unit=inp.meta.currency_unit,
        )
        if inp.market is not None
        else None
    )
    conclusion = None
    if inp.conclusion is not None:
        engine_values = {"기술요소법": tech_value}
        if royalty is not None:
            engine_values["로열티공제법"] = royalty.value
        if rnpv is not None:
            engine_values["rNPV"] = rnpv.value
        if cost is not None:
            engine_values["원가접근법"] = cost.value
        if market is not None:
            engine_values["시장접근법"] = market.value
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
        for w in conclusion_warnings(conclusion, inp.meta.currency_unit):
            rec.warn(w)
        for ext in inp.conclusion.external:
            if not (ext.rationale or "").strip():
                rec.warn(f"외부 방법 '{ext.method}'의 산정 근거를 적으세요")
    elif any(m is not None for m in (royalty, rnpv, cost, market)):
        rec.warn("복수 평가방법을 썼다면 결론 방식을 정하세요")

    _require_finite(
        {
            "기술요소법": tech_value,
            "사업가치": business_value,
            "로열티공제법": royalty.value if royalty is not None else 0.0,
            "rNPV": rnpv.value if rnpv is not None else 0.0,
            "원가접근법": cost.value if cost is not None else 0.0,
            "시장접근법": market.value if market is not None else 0.0,
            "최종 평가액": conclusion.value if conclusion is not None else 0.0,
        }
    )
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
        market=market,
        peers=peers,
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
    offset = inp.meta.discount_offset
    if offset > 0:
        rec.step(
            "discount.offset",
            "평가기준일 → 첫 추정연도 시작",
            offset,
            "년",
            formula="(첫 추정연도 1월 1일 − 평가기준일 − 1일) ÷ 365",
            note="할인 시점에 더한다 (연중 평가기준일)",
        )
        if offset >= 1:
            rec.warn(
                f"첫 추정연도가 평가기준일보다 {offset:.1f}년 뒤에 시작합니다. 그 사이 "
                "현금흐름이 없는지 확인하세요"
            )
    life = resolve_life(
        inp.economic_life,
        inp.meta.start_year,
        inp.discounting.convention,
        rec,
        override_years=life_override,
        offset=offset,
    )
    periods = life.periods
    n = len(periods)
    revenue = resolve_revenue(inp.revenue, periods, rec)
    op = inp.operating
    ratios = OperatingRatios(
        cogs=tuple(expand_series("operating.cogs_ratio", _required(op.cogs_ratio), n)),
        sga=tuple(expand_series("operating.sga_ratio", _required(op.sga_ratio), n)),
        depreciation=tuple(expand_series("operating.depreciation_ratio", op.depreciation_ratio, n)),
        capex=tuple(expand_series("operating.capex_ratio", op.capex_ratio, n)),
        nwc=tuple(expand_series("operating.nwc_ratio", op.nwc_ratio, n)),
        investment_recovery=op.investment_recovery,
        nwc_hold=op.nwc_idle == "hold",
        asset_intensity=tuple(expand_series("operating.asset_intensity", op.asset_intensity, n))
        if op.capex_method == "industry_average" and op.asset_intensity is not None
        else None,
    )
    _sanity(inp, ratios, rec)
    if any(r == 0 for r in revenue) and any(x > 0 for x in ratios.nwc):
        rec.assume("nwc.idle_hold" if ratios.nwc_hold else "nwc.idle_release")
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


GROWTH_WARN = 1.0  # 연 성장률 100% 초과
START_GAP_WARN = 5  # 첫 추정연도가 평가기준일보다 5년 넘게 뒤


def _sanity(inp: ValuationInput, ratios: OperatingRatios, rec: Recorder) -> None:
    """값은 바꾸지 않고, 오타일 가능성이 큰 입력을 평가자에게 알린다."""
    high = [g for g in inp.revenue.growth_rates if g > GROWTH_WARN]
    if inp.revenue.method == "growth" and high:
        rec.warn(
            f"연 성장률이 100%를 넘는 해가 있습니다 (최대 {max(high):.0%}). "
            "비율(0.1 = 10%)로 넣었는지 확인하세요"
        )
    losses = [
        i
        for i, (cogs, sga) in enumerate(zip(ratios.cogs, ratios.sga, strict=True))
        if cogs + sga > 1
    ]
    if losses:
        rec.warn(
            f"매출원가율 + 판관비율이 100%를 넘는 해가 {len(losses)}개 있습니다 "
            "(영업손실). 비용 가정을 확인하세요"
        )
    if ratios.asset_intensity is not None:
        rec.warn(
            "자본적지출을 업종 평균 재무정보로 추정했습니다. 가이드는 직접 추정을 원칙으로 하므로 "
            f"사유를 보고서에 적으세요: {inp.operating.capex_rationale}"
        )
    gap = inp.meta.start_year - inp.meta.valuation_date.year
    if gap > START_GAP_WARN:
        rec.warn(f"첫 추정연도가 평가기준일보다 {gap}년 뒤입니다. 입력을 확인하세요")


def _late_recovery(row: YearRow) -> bool:
    """투자액 회수의 할인 시점(기간 말)이 그 해 할인계수의 시점과 다른가 (기중 할인)."""
    return bool(row.investment_recovery) and row.period.end_timing != row.period.timing


def _trace_rows(rows: Sequence[YearRow], contribution: float, rec: Recorder) -> None:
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
            formula="(기술 현금흐름 − 투자액 회수 × 기술기여도) × 할인계수 + 투자액 회수 × "
            f"기술기여도 ÷ (1 + 할인율)^{row.period.end_timing:g}"
            if _late_recovery(row)
            else "기술 현금흐름 × 할인계수",
            note=f"투자액 회수 × 기술기여도 = {row.investment_recovery * contribution:g} "
            "(기간 말 시점으로 할인)"
            if _late_recovery(row)
            else None,
        )


# ---------------------------------------------------------------------------
# 민감도
# ---------------------------------------------------------------------------


def _require_finite(values: dict[str, float]) -> None:
    """계산 결과가 유한한 수인지 확인한다 (큰 입력의 넘침 등). 조용히 inf·NaN을 내지 않는다."""
    bad = [name for name, v in values.items() if not math.isfinite(v)]
    if bad:
        raise ValueError(
            f"계산 결과가 유한한 수가 아닙니다 ({', '.join(bad)}). "
            "매출·성장률 등 입력값의 크기를 확인하세요"
        )


def _value(resolved: Resolved) -> float:
    return sum(row.tech_pv for row in resolved.compute())


def _sensitivity(
    inp: ValuationInput, store: ReferenceStore, base: Resolved, config: SensitivityInput
) -> SensitivityResult:
    def at_rate(delta: float) -> float | None:
        rate = base.discount_rate + delta
        return _value(replace(base, discount_rate=rate)) if 0 < rate < 1 else None

    def at_contribution(multiplier: float) -> float | None:
        value = base.contribution * multiplier
        return _value(replace(base, contribution=value)) if 0 <= value <= 1 else None

    def at_life(delta: float) -> OneWayPoint:
        """늘린 수명이 법적 상한에 걸리면 parameter_value는 실제로 적용한 수명이다."""
        years = base.life_years + delta
        value: float | None = None
        if years > 0:
            try:
                shifted = _resolve(inp, store, NullRecorder(), life_override=years)[3]
                value, years = _value(shifted), shifted.life_years
            except ValueError:
                pass  # 계산 불가 (늘어난 연도의 추정값이 없는 경우 등)
        return OneWayPoint(shift=delta, parameter_value=years, tech_value=value)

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
            points=[at_life(d) for d in config.life_deltas],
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


def _drop_derived(data: Any) -> Any:
    """입력 검증이 계산해 채운 값(기술구성표 → 기술의 비중, 평가 점수 → 위험프리미엄)을 뺀다.

    시나리오가 표·점수를 바꾸면 기준 평가에서 계산된 값과 달라져 검증에 실패하므로,
    파생값은 바뀐 표·점수로 다시 계산하게 한다.
    """
    if isinstance(data, list):
        return [_drop_derived(v) for v in data]
    if not isinstance(data, dict):
        return data
    out = {k: _drop_derived(v) for k, v in data.items()}
    if out.get("tech_share_table"):
        out.pop("tech_share", None)
    if out.get("tech_risk_method") == "scores":
        out.pop("tech_risk_premium", None)
    return out


def deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in patch.items():
        current = merged.get(key)
        if isinstance(value, dict) and isinstance(current, dict):
            merged[key] = deep_merge(current, value)
        else:
            merged[key] = value
    return merged


# 둘 중 한 가지 방식으로만 넣는 기술기여도 항목: (항목, 확정값 칸, 구성요소·점수 칸)
_ONE_WAY_INPUTS = (
    ("industry_factor", "value", ("max_intangible_ratio", "avg_tech_asset_ratio")),
    ("tech_strength", "value", ("technical_scores", "business_scores")),
)


def _apply_overrides(base: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    """시나리오 값을 기준 입력에 덮어쓴다.

    시나리오가 산업기술요소·개별기술강도를 기준과 다른 방식으로 넣으면(기준은 구성요소, 시나리오는
    확정값 등) 기준에 있던 반대쪽 값을 지운다. 시나리오가 두 방식을 함께 넣으면 입력 검증이
    거부한다.
    """
    merged = deep_merge(base, overrides)
    patch = overrides.get("contribution")
    if not isinstance(patch, dict):
        return merged
    for item, value_key, part_keys in _ONE_WAY_INPUTS:
        given = patch.get(item)
        if not isinstance(given, dict):
            continue
        has_value = given.get(value_key) is not None
        has_parts = any(given.get(k) not in (None, []) for k in part_keys)
        if has_value and not has_parts:
            for key in part_keys:
                merged["contribution"][item].pop(key, None)
        elif has_parts and not has_value:
            merged["contribution"][item].pop(value_key, None)
    return merged


def _required(series: RatioSeries | None) -> RatioSeries:
    # 유사기업 평균 적용은 evaluate_full 첫 단계(apply_peers)에서 채운다
    if series is None:
        raise ValueError("매출원가율·판관비율이 비어 있습니다 (유사기업 평균 적용 전 입력)")
    return series


def _scenario(
    inp: ValuationInput,
    store: ReferenceStore,
    name: str,
    description: str | None,
    overrides: dict[str, Any],
) -> ScenarioResult:
    base = inp.model_dump(mode="json", exclude={"sensitivity", "scenarios"})
    try:
        variant = ValuationInput.model_validate(_apply_overrides(_drop_derived(base), overrides))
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
