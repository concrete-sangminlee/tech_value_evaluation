"""속성 기반 테스트: 입력을 무작위로 바꿔도 반드시 성립해야 하는 관계."""

from __future__ import annotations

import math

from hypothesis import given, settings
from hypothesis import strategies as st

from tve_engine import evaluate

from .conftest import make_input

rates = st.floats(min_value=0.02, max_value=0.6)
lives = st.floats(min_value=1.0, max_value=12.0)
contributions = st.floats(min_value=0.05, max_value=1.0)
revenues = st.floats(min_value=1.0, max_value=1e6)


def _positive_input(
    rate: float, life: float, revenue: float, strength: float = 0.6
) -> dict[str, object]:
    # 비율이 일정하고 운전자본 비율 0 → 모든 기간 FCF > 0
    n = math.ceil(life) + 2
    return {
        "economic_life": {"method": "direct", "years": life},
        "revenue": {"method": "explicit", "base_year_revenue": revenue, "values": [revenue] * n},
        "operating": {"nwc_ratio": 0.0},
        "contribution": {"tech_strength": {"value": strength}},
        "discount_rate": {"method": "direct", "rate": rate},
    }


@settings(max_examples=60, deadline=None)
@given(rates, rates, lives, revenues)
def test_higher_discount_rate_lowers_value(
    r1: float, r2: float, life: float, revenue: float
) -> None:
    lo, hi = sorted((r1, r2))
    v_lo = evaluate(make_input(_positive_input(lo, life, revenue))).tech_value
    v_hi = evaluate(make_input(_positive_input(hi, life, revenue))).tech_value
    assert v_hi <= v_lo + 1e-9 * max(1.0, abs(v_lo))


@settings(max_examples=60, deadline=None)
@given(rates, lives, lives, revenues)
def test_longer_life_raises_value(rate: float, l1: float, l2: float, revenue: float) -> None:
    short, long = sorted((l1, l2))
    v_short = evaluate(make_input(_positive_input(rate, short, revenue))).tech_value
    v_long = evaluate(make_input(_positive_input(rate, long, revenue))).tech_value
    assert v_long >= v_short - 1e-9 * max(1.0, abs(v_short))


@settings(max_examples=60, deadline=None)
@given(
    rates,
    lives,
    revenues,
    st.floats(min_value=0.2, max_value=1.0),
    st.floats(min_value=0.2, max_value=1.0),
)
def test_value_proportional_to_contribution(
    rate: float, life: float, revenue: float, s1: float, s2: float
) -> None:
    r1 = evaluate(make_input(_positive_input(rate, life, revenue, s1)))
    r2 = evaluate(make_input(_positive_input(rate, life, revenue, s2)))
    assert math.isclose(r1.tech_value * s2, r2.tech_value * s1, rel_tol=1e-9)
    # 기술가치 = 사업가치 × 기술기여도
    assert math.isclose(r1.tech_value, r1.business_value * r1.contribution.value, rel_tol=1e-9)


@settings(max_examples=60, deadline=None)
@given(rates, lives, revenues, st.floats(min_value=0.1, max_value=10.0))
def test_value_scales_with_revenue_when_nwc_flat(
    rate: float, life: float, revenue: float, k: float
) -> None:
    # 모든 항목이 매출 비례이고 운전자본 비율이 0이면 가치는 매출 규모에 정비례
    v1 = evaluate(make_input(_positive_input(rate, life, revenue))).tech_value
    v2 = evaluate(make_input(_positive_input(rate, life, revenue * k))).tech_value
    assert math.isclose(v2, v1 * k, rel_tol=1e-9)


@settings(max_examples=40, deadline=None)
@given(rates, lives, revenues)
def test_mid_year_value_exceeds_end_of_year(rate: float, life: float, revenue: float) -> None:
    base = _positive_input(rate, life, revenue)
    end = evaluate(make_input(base)).tech_value
    mid = evaluate(make_input({**base, "discounting": {"convention": "mid_year"}})).tech_value
    assert mid > end


@settings(max_examples=40, deadline=None)
@given(rates, lives, revenues)
def test_rows_sum_to_value(rate: float, life: float, revenue: float) -> None:
    result = evaluate(make_input(_positive_input(rate, life, revenue)))
    assert math.isclose(sum(r.tech_pv for r in result.table), result.tech_value, rel_tol=1e-12)
    expected_years = (
        result.economic_life.years
        if result.economic_life.rounding == "prorate"
        else math.floor(result.economic_life.years + 0.5)
    )
    assert math.isclose(sum(r.period.length for r in result.table), expected_years, rel_tol=1e-9)
