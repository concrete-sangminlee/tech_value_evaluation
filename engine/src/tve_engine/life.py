"""경제적 수명과 추정 기간."""

from __future__ import annotations

import math
from typing import Literal

from .models import EconomicLifeInput, LifeResult, Period, TctBasis
from .trace import Recorder

EPS = 1e-9
MAX_LIFE_YEARS = 50

Convention = Literal["end_of_year", "mid_year"]
Rounding = Literal["prorate", "floor", "round"]


def tct_adjusted_life(
    tct: TctBasis,
    scores: list[int],
    score_min: int,
    score_max: int,
    weights: list[float] | None = None,
    base_pct: float = 60.0,
) -> tuple[float, float]:
    """영향요인 평가로 TCT 사분위수 사이를 보간한다 (2021 실무가이드 p.72, 모델 Ⅱ).

    획득값(%) = Σ(가중치 × 점수) ÷ (최고점 × Σ가중치) × 100, 최소값 = 최저점/최고점 × 100
    획득값 ≥ 기준값: Q2 + (Q3 − Q2) × (획득값 − 기준값) ÷ (100 − 기준값)
    획득값 < 기준값: Q1 + (Q2 − Q1) × (획득값 − 최소값) ÷ (기준값 − 최소값)

    Returns: (수명, 획득값 %)
    """
    w = weights or [1.0] * len(scores)
    obtained = sum(wi * si for wi, si in zip(w, scores, strict=True)) / (score_max * sum(w)) * 100
    min_pct = score_min / score_max * 100
    if not min_pct < base_pct < 100:
        raise ValueError(f"기준값 {base_pct:g}%는 최소값 {min_pct:g}%와 100% 사이여야 합니다")
    if obtained >= base_pct:
        life = tct.median + (tct.q3 - tct.median) * (obtained - base_pct) / (100 - base_pct)
    else:
        life = tct.q1 + (tct.median - tct.q1) * (obtained - min_pct) / (base_pct - min_pct)
    return life, obtained


def build_periods(
    life_years: float,
    rounding: Rounding,
    start_year: int,
    convention: Convention,
    offset: float = 0.0,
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
        timing = offset + start + (length / 2 if convention == "mid_year" else length)
        periods.append(
            Period(
                index=index,
                year=start_year + index,
                start=start,
                length=length,
                timing=timing,
                offset=offset,
            )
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
    if inp.method == "tct_model1":
        rec.step("life.tct.median", "TCT 중앙값", tct.median, "년", source=tct.source)
        total = rec.step(
            "life.factor_total",
            "영향요인 평점 합계",
            sum(inp.factor_scores),
            "점",
            inputs=[f"factor[{i}]={s}" for i, s in enumerate(inp.factor_scores)],
        )
        rec.assume("life.tct_model1")
        return rec.step(
            "life.computed",
            "경제적 수명 (TCT 모델 Ⅰ)",
            tct.median * (1 + total / 20),
            "년",
            formula="TCT 중앙값 × (1 + 평점 합계 ÷ 20)",
            inputs=("life.tct.median", "life.factor_total"),
        )
    rec.step("life.tct.q1", "TCT 1사분위", tct.q1, "년", source=tct.source)
    rec.step("life.tct.median", "TCT 중앙값", tct.median, "년", source=tct.source)
    rec.step("life.tct.q3", "TCT 3사분위", tct.q3, "년", source=tct.source)
    life, obtained = tct_adjusted_life(
        tct,
        inp.factor_scores,
        inp.factor_scale.min,
        inp.factor_scale.max,
        inp.factor_weights or None,
        inp.base_pct,
    )
    rec.step(
        "life.obtained_pct",
        "영향요인 획득값",
        obtained,
        "%",
        formula="Σ(가중치 × 점수) ÷ (최고점 × Σ가중치) × 100",
        inputs=[f"factor[{i}]={s}" for i, s in enumerate(inp.factor_scores)],
    )
    rec.step("life.base_pct", "기준값", inp.base_pct, "%")
    rec.assume("life.tct_linear")
    return rec.step(
        "life.computed",
        "경제적 수명 (TCT 조정)",
        life,
        "년",
        formula="획득값 ≥ 기준값: Q2 + (Q3 − Q2)(획득값 − 기준값)/(100 − 기준값), "
        "아니면 Q1 + (Q2 − Q1)(획득값 − 최소값)/(기준값 − 최소값)",
        inputs=("life.tct.median", "life.obtained_pct", "life.base_pct"),
    )


def resolve_life(
    inp: EconomicLifeInput,
    start_year: int,
    convention: Convention,
    rec: Recorder,
    *,
    override_years: float | None = None,
    offset: float = 0.0,
) -> LifeResult:
    computed = computed_life(inp, rec)
    if not 0 < computed <= MAX_LIFE_YEARS:
        raise ValueError(
            f"계산된 경제적 수명 {computed:.2f}년이 허용 범위(0~{MAX_LIFE_YEARS}년)를 벗어납니다. "
            "TCT·영향요인 입력을 확인하세요"
        )
    if override_years is not None:
        final, evaluator_override = override_years, False
    elif inp.final_years is not None:
        final, evaluator_override = inp.final_years, True
    else:
        final, evaluator_override = computed, False
        elapsed = inp.elapsed_since_registration
        if elapsed and inp.method != "direct":
            rec.step("life.elapsed", "특허 등록 후 경과연수", elapsed, "년")
            final = rec.step(
                "life.applied",
                "경제적 수명 적용기간",
                max(computed - elapsed, 0.0),
                "년",
                formula="경제적 수명 − 등록 후 경과연수",
                inputs=("life.computed", "life.elapsed"),
            )
            if final <= 0:
                raise ValueError("등록 후 경과연수가 경제적 수명보다 깁니다")

    legal = inp.legal_remaining_years
    lead = inp.commercialization_lead_years
    limit: float | None = None  # 현금흐름 추정기간(준비기간 + 수명)의 법적 상한
    if legal is not None and inp.term_extension_years is not None:
        # 의약품: (준비기간 + 수명)을 (법적 잔존기간 + 존속기간 연장)으로 제한 (pp.160~161)
        rec.step("life.legal_remaining", "법적 잔존기간", legal, "년")
        rec.step("life.term_extension", "존속기간 연장", inp.term_extension_years, "년")
        cap = rec.step(
            "life.horizon_cap",
            "유효 존속기간",
            legal + inp.term_extension_years,
            "년",
            formula="법적 잔존기간 + 존속기간 연장(최대 5년)",
            inputs=("life.legal_remaining", "life.term_extension"),
        )
        limit = cap
        if final + lead > cap + EPS:
            rec.warn(
                f"사업화 준비기간 {lead}년 + 경제적 수명 {final:.2f}년이 유효 존속기간 "
                f"{cap:.2f}년을 넘어 현금흐름 추정기간을 {cap:.2f}년으로 줄입니다"
            )
            final = cap - lead
            if final <= 0:
                raise ValueError("사업화 준비기간이 유효 존속기간보다 깁니다")
    elif legal is not None:
        rec.step("life.legal_remaining", "법적 잔존기간", legal, "년")
        limit = legal + lead  # 상한은 수명에만 걸고, 준비기간은 그 뒤에 더한다 (5단계)
        if final > legal + EPS:
            rec.warn(
                f"경제적 수명 {final:.2f}년이 법적 잔존기간 {legal:.2f}년을 넘어 "
                "잔존기간을 적용합니다"
            )
            final = legal
        if lead and final + lead > legal + EPS:
            # 가이드 5단계(p.70): 준비기간은 법적 상한을 적용한 수명 뒤에 더한다. 값은 그대로 둔다
            rec.warn(
                f"사업화 준비기간 {lead:g}년 + 경제적 수명 {final:.2f}년이 법적 잔존기간 "
                f"{legal:.2f}년을 넘습니다 (가이드 5단계 방식). 특허 만료 뒤 현금흐름이 "
                "포함되는지 확인하세요"
            )
    rec.step(
        "life.final",
        "경제적 수명 (확정)",
        final,
        "년",
        note="평가자 합의값" if evaluator_override else None,
    )
    if abs(final - round(final)) > EPS:
        rec.assume("life.prorate" if inp.rounding == "prorate" else f"life.{inp.rounding}")

    if lead:
        rec.step(
            "life.lead",
            "사업화 준비기간",
            lead,
            "년",
            note="현금흐름 추정기간 = 사업화 준비기간 + 경제적 수명 "
            "(준비기간 매출은 입력값 그대로)",
        )
    rounding: Rounding = inp.rounding
    horizon = final + lead
    if limit is not None and rounding == "round" and math.floor(horizon + 0.5) > limit + EPS:
        # 반올림하면 법적 상한을 넘는다 (예: 잔존 3.5년 → 4년치, 수명 4.6년·잔존 4.7년 → 5년치).
        # 수명이 상한에 걸렸는지와 관계없이 수명만큼만 비례 반영한다
        rec.warn(
            f"경제적 수명 {final:.2f}년을 반올림하면 법적 상한을 넘어, 마지막 해를 "
            f"{horizon - math.floor(horizon):.2f}년만 반영합니다 (비례 배분)"
        )
        rounding = "prorate"
        rec.assume("life.prorate")
    periods = build_periods(horizon, rounding, start_year, convention, offset)
    return LifeResult(
        years=final,
        lead_years=lead,
        computed_years=computed,
        evaluator_override=evaluator_override,
        method=inp.method,
        rounding=rounding,
        periods=periods,
    )
