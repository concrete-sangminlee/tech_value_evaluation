"""시장접근법: 거래사례비교법 (2021 실무가이드 pp.26~27, 「기술평가기준 운영지침」 제37조).

    사례별 조정가액 = 거래금액 × 시점수정 배수 × 조정 배수
    조정 배수 = Π 비교 요소별 조정 비율 (곱) 또는 1 + Σ(조정 비율 − 1) (합)
    시장접근법 가치 = 채택 사례 조정가액의 중앙값 (또는 평균)

가이드는 "사례기술과 대상기술의 차이를 조정하여 적정가치를 산출하고 차이에 대한 분석근거를
제시해야 한다"고만 적고 조정 산식은 정하지 않는다. 곱·합 조정과 중앙값 집계는 엔진이 정한 방식이다.
"""

from __future__ import annotations

import math
import statistics

from .models import (
    CurrencyUnit,
    MarketComparable,
    MarketComparableResult,
    MarketInput,
    MarketResult,
)
from .money import format_money
from .trace import Recorder

LIMITATION = (
    "기술거래와 거래조건은 공개되지 않는 것이 일반적이어서 시장접근법에는 비교 가능성의 문제가 "
    "상존한다 (2021 실무가이드 p.27)."
)
MIN_CASES = 3  # 가이드는 '거래사례가 매우 적은 경우 적용이 제한적'이라고만 적는다
ADJUSTMENT_RANGE = (0.5, 2.0)  # 조정 폭이 이 범위를 벗어나면 다른 방법을 검토하라고 경고
SPREAD_WARNING = 2.0  # 채택 사례 조정가액 최대 ÷ 최소


def evaluate_market(
    inp: MarketInput,
    rec: Recorder,
    *,
    valuation_year: int,
    unit: CurrencyUnit = CurrencyUnit.MILLION_WON,
) -> MarketResult:
    rec.assume("market.formula" if inp.adjustment == "multiply" else "market.additive")
    rec.assume(f"market.{inp.aggregation}")
    if not (inp.rationale or "").strip():
        rec.warn("시장접근법을 쓰는 이유와 거래사례 선정 기준을 적으세요")
    cases: list[MarketComparableResult] = []
    for i, c in enumerate(inp.comparables):
        factor = adjustment_factor(c, inp.adjustment)
        adjusted = c.price * c.time_factor * factor
        cases.append(
            MarketComparableResult(
                name=c.name,
                year=c.year,
                price=c.price,
                time_factor=c.time_factor,
                adjustment=factor,
                adjusted=adjusted,
                adopted=c.adopted,
                source=c.source,
            )
        )
        if inp.adjustment == "multiply":
            detail = " × ".join(f"{a.factor} {a.ratio:g}" for a in c.adjustments) or "조정 없음"
        else:
            terms = " + ".join(f"{a.factor} {a.ratio - 1:+g}" for a in c.adjustments)
            detail = f"1 + {terms}" if terms else "조정 없음"
        rec.step(
            f"market.case[{i}]",
            f"거래사례: {c.name}" + ("" if c.adopted else " (불채택)"),
            adjusted,
            "금액",
            formula=f"거래금액 {format_money(c.price, unit)} × 시점수정 {c.time_factor:g} × "
            f"({detail})",
            source=c.source,
            note=c.note,
        )
        _case_warnings(c, factor, valuation_year, rec)

    adopted = [c.adjusted for c in cases if c.adopted]
    if len(adopted) < MIN_CASES:
        rec.warn(
            f"채택한 거래사례가 {len(adopted)}건입니다. 사례가 매우 적으면 시장접근법은 적용이 "
            "제한적이고 객관성을 확보하기 어렵습니다 (2021 실무가이드 p.26)"
        )
    low, high = min(adopted), max(adopted)
    if low > 0 and high / low > SPREAD_WARNING:
        rec.warn(
            f"채택 사례의 조정가액 차이가 큽니다 (최소 {format_money(low, unit)}, "
            f"최대 {format_money(high, unit)}). "
            "사례 선정과 조정 근거를 다시 확인하세요"
        )
    if inp.aggregation == "median":
        value = statistics.median(adopted)
        formula = "채택 사례 조정가액의 중앙값"
    else:
        value = statistics.fmean(adopted)
        formula = "채택 사례 조정가액의 산술평균"
    value = rec.step(
        "value.market",
        "기술가치 (시장접근법, 거래사례비교법)",
        value,
        "금액",
        formula=formula,
        inputs=tuple(f"market.case[{i}]" for i, c in enumerate(cases) if c.adopted),
        note=inp.rationale,
    )
    rec.warn(LIMITATION)
    return MarketResult(
        aggregation=inp.aggregation,
        adjustment=inp.adjustment,
        comparables=cases,
        adopted_count=len(adopted),
        low=low,
        high=high,
        value=value,
        limitation=LIMITATION,
    )


def adjustment_factor(c: MarketComparable, mode: str) -> float:
    if mode == "multiply":
        return math.prod(a.ratio for a in c.adjustments)
    return 1 + sum(a.ratio - 1 for a in c.adjustments)


def _case_warnings(c: MarketComparable, factor: float, valuation_year: int, rec: Recorder) -> None:
    if not c.adopted:
        if not (c.note or "").strip():
            rec.warn(f"거래사례 '{c.name}'을 채택하지 않은 사유를 적으세요")
        return
    if not (c.source or "").strip():
        rec.warn(f"거래사례 '{c.name}'의 거래정보 출처를 적으세요")
    if not c.adjustments:
        rec.warn(
            f"거래사례 '{c.name}'을 조정 없이 썼습니다. 대상기술과 차이가 없다는 분석 근거를 "
            "적으세요 (2021 실무가이드 p.26)"
        )
    missing = [a.factor for a in c.adjustments if not (a.rationale or "").strip()]
    if missing:
        rec.warn(f"거래사례 '{c.name}'의 조정 근거가 없습니다: {', '.join(missing)}")
    lo, hi = ADJUSTMENT_RANGE
    if not lo <= factor <= hi:
        rec.warn(
            f"거래사례 '{c.name}'의 조정 배수가 {factor:.2f}배입니다. 대상기술의 차별화된 "
            "특성을 조정하기 어렵다면 다른 평가방법이 적절합니다 (2021 실무가이드 p.26)"
        )
    if c.time_factor != 1 and not (c.time_basis or "").strip():
        rec.warn(f"거래사례 '{c.name}'의 시점수정 근거를 적으세요")
    if c.year is not None and c.time_factor == 1 and valuation_year - c.year >= 2:
        rec.warn(f"거래사례 '{c.name}'은 {c.year}년 거래인데 시점수정을 하지 않았습니다 (배수 1)")
