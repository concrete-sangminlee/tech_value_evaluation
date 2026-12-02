"""경제적 수명과 추정 기간."""

from __future__ import annotations

import math
from typing import Literal

from .models import EconomicLifeInput, LifeResult, Period, TctBasis
from .trace import Recorder

EPS = 1e-9

Convention = Literal["end_of_year", "mid_year"]
Rounding = Literal["prorate", "floor", "round"]


def tct_adjusted_life(
    tct: TctBasis, scores: list[int], score_min: int, score_max: int
) -> tuple[float, float]:
    """영향요인 점수로 TCT 중앙값을 조정한다.

    점수 합을 −1(전부 최저점)~+1(전부 최고점)로 정규화한 지수 s를 구하고,
    s ≥ 0이면 중앙값에서 Q3 쪽으로, s < 0이면 Q1 쪽으로 |s|만큼 선형 이동한다.
    가이드 원문의 조정 방식을 확인하기 전까지의 가정이다 (``life.tct_linear``).

    Returns: (수명, 정규화 지수 s)
    """
    n = len(scores)
    midpoint = (score_min + score_max) / 2 * n
    half_range = (score_max - score_min) / 2 * n
    index = (sum(scores) - midpoint) / half_range
    if index >= 0:
        life = tct.median + index * (tct.q3 - tct.median)
    else:
        life = tct.median + index * (tct.median - tct.q1)
    return life, index


def build_periods(
    life_years: float, rounding: Rounding, start_year: int, convention: Convention
) -> list[Period]:
    if rounding == "floor":
        lengths = [1.0] * math.floor(life_years + EPS)
    elif rounding == "round":
        lengths = [1.0] * math.floor(life_years + 0.5)
    else:
        full = math.floor(life_years + EPS)
        fraction = life_years - full
        lengths = [1.0] * full + ([fraction] if fraction > EPS else [])
    if not lengths:
        raise ValueError(f"경제적 수명 {life_years:g}년으로는 추정 기간이 생기지 않습니다")

    periods: list[Period] = []
    start = 0.0
    for index, length in enumerate(lengths):
        timing = start + (length / 2 if convention == "mid_year" else length)
        periods.append(
            Period(index=index, year=start_year + index, start=start, length=length, timing=timing)
        )
        start += length
    return periods


def computed_life(inp: EconomicLifeInput, rec: Recorder) -> float:
    if inp.method == "direct":
        assert inp.years is not None
        return rec.step(
            "life.direct", "경제적 수명 (직접 입력)", inp.years, "년", source=inp.source
        )

    assert inp.tct is not None
    tct = inp.tct
    rec.step("life.tct.q1", "TCT 1사분위", tct.q1, "년", source=tct.source)
    rec.step("life.tct.median", "TCT 중앙값", tct.median, "년", source=tct.source)
    rec.step("life.tct.q3", "TCT 3사분위", tct.q3, "년", source=tct.source)
    life, index = tct_adjusted_life(
        tct, inp.factor_scores, inp.factor_scale.min, inp.factor_scale.max
    )
    rec.step(
        "life.factor_index",
        "영향요인 정규화 지수",
        index,
        "지수(−1~+1)",
        formula="(Σ점수 − 중간점×항목수) ÷ (반폭×항목수)",
        inputs=[f"factor[{i}]={s}" for i, s in enumerate(inp.factor_scores)],
    )
    rec.assume("life.tct_linear")
    return rec.step(
        "life.computed",
        "경제적 수명 (TCT 조정)",
        life,
        "년",
        formula="s ≥ 0: 중앙값 + s × (Q3 − 중앙값), s < 0: 중앙값 + s × (중앙값 − Q1)",
        inputs=("life.tct.median", "life.factor_index"),
    )


def resolve_life(
    inp: EconomicLifeInput,
    start_year: int,
    convention: Convention,
    rec: Recorder,
    *,
    override_years: float | None = None,
) -> LifeResult:
    computed = computed_life(inp, rec)
    if override_years is not None:
        final, evaluator_override = override_years, False
    elif inp.final_years is not None:
        final, evaluator_override = inp.final_years, True
    else:
        final, evaluator_override = computed, False

    rec.step(
        "life.final",
        "경제적 수명 (확정)",
        final,
        "년",
        note="평가자 합의값" if evaluator_override else None,
    )
    if inp.rounding == "prorate" and abs(final - round(final)) > EPS:
        rec.assume("life.prorate")

    periods = build_periods(final, inp.rounding, start_year, convention)
    return LifeResult(
        years=final,
        computed_years=computed,
        evaluator_override=evaluator_override,
        method=inp.method,
        rounding=inp.rounding,
        periods=periods,
    )
