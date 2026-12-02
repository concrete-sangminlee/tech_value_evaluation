"""구성요소별 단위 테스트: 경제적 수명, 기술기여도, 할인율, 매출, 법인세."""

from __future__ import annotations

import math

import pytest
from pydantic import ValidationError

from tve_engine import evaluate
from tve_engine.cashflow import TaxSchedule, resolve_tax
from tve_engine.life import build_periods, tct_adjusted_life
from tve_engine.models import CurrencyUnit, TaxInput, TctBasis, VerificationStatus
from tve_engine.reference import ReferenceStore
from tve_engine.trace import Recorder

from .conftest import make_input

TCT = TctBasis(q1=5.0, median=7.0, q3=10.0)


# --- 경제적 수명 -------------------------------------------------------------


@pytest.mark.parametrize(
    ("scores", "expected_life", "expected_index"),
    [
        ([4, 4, 5, 3], 8.5, 0.5),  # 합 16, 중간 12, 반폭 8 → +0.5 → 7 + 0.5 × 3
        ([2, 2, 2, 2], 6.0, -0.5),  # −0.5 → 7 − 0.5 × 2
        ([3, 3, 3, 3], 7.0, 0.0),  # 중립 → 중앙값
        ([5, 5, 5, 5], 10.0, 1.0),  # 최고점 → Q3
        ([1, 1, 1, 1], 5.0, -1.0),  # 최저점 → Q1
    ],
)
def test_tct_adjusted_life(scores: list[int], expected_life: float, expected_index: float) -> None:
    life, index = tct_adjusted_life(TCT, scores, 1, 5)
    assert math.isclose(life, expected_life)
    assert math.isclose(index, expected_index)


def test_periods_prorate_end_and_mid() -> None:
    end = build_periods(2.5, "prorate", 2027, "end_of_year")
    assert [(p.year, p.length, p.timing) for p in end] == [
        (2027, 1, 1),
        (2028, 1, 2),
        (2029, 0.5, 2.5),
    ]
    mid = build_periods(2.5, "prorate", 2027, "mid_year")
    assert [p.timing for p in mid] == [0.5, 1.5, 2.25]


def test_periods_floor_and_round() -> None:
    assert len(build_periods(2.6, "floor", 2027, "end_of_year")) == 2
    assert len(build_periods(2.6, "round", 2027, "end_of_year")) == 3
    assert len(build_periods(2.4, "round", 2027, "end_of_year")) == 2
    with pytest.raises(ValueError, match="추정 기간"):
        build_periods(0.4, "floor", 2027, "end_of_year")


def test_evaluator_override_wins() -> None:
    inp = make_input(
        {
            "economic_life": {
                "method": "tct_adjusted",
                "tct": {"q1": 5, "median": 7, "q3": 10},
                "factor_scores": [4, 4, 5, 3],
                "final_years": 3,
            }
        }
    )
    result = evaluate(inp)
    assert result.economic_life.computed_years == pytest.approx(8.5)
    assert result.economic_life.years == 3
    assert result.economic_life.evaluator_override is True
    assert "life.tct_linear" in {a.id for a in result.assumptions}


def test_first_projection_year() -> None:
    result = evaluate(make_input({"meta": {"first_projection_year": 2030}}))
    assert [row.period.year for row in result.table] == [2030, 2031, 2032]


# --- 기술기여도 ----------------------------------------------------------------


def test_contribution_2021_from_components_and_scores() -> None:
    inp = make_input(
        {
            "contribution": {
                "industry_factor": {
                    "value": None,
                    "max_intangible_ratio": 0.6,
                    "avg_tech_asset_ratio": 0.5,
                },
                "tech_share": 0.9,
                "tech_strength": {
                    "value": None,
                    "technical_scores": [5] * 10,
                    "business_scores": [4] * 10,
                },
            }
        }
    )
    c = evaluate(inp).contribution
    assert c.industry_factor == pytest.approx(0.3)
    assert c.tech_strength == pytest.approx(0.9)  # (50 + 40) ÷ 100
    assert c.value == pytest.approx(0.3 * 0.9 * 0.9)


def test_contribution_2014_has_no_share() -> None:
    inp = make_input(
        {"meta": {"methodology": "kr-guide-2014"}, "contribution": {"tech_share": None}}
    )
    c = evaluate(inp).contribution
    assert c.tech_share is None
    assert c.value == pytest.approx(0.5 * 0.6)


def test_2014_rejects_tech_share() -> None:
    with pytest.raises(ValidationError, match="2014판"):
        make_input({"meta": {"methodology": "kr-guide-2014"}})


def test_2021_requires_tech_share() -> None:
    with pytest.raises(ValidationError, match="기술의 비중"):
        make_input({"contribution": {"tech_share": None}})


@pytest.mark.parametrize(
    "strength",
    [
        {"value": None, "technical_scores": [3] * 9, "business_scores": [3] * 10},
        {"value": None, "technical_scores": [3] * 10, "business_scores": [6] + [3] * 9},
        {"value": 0.5, "technical_scores": [3] * 10, "business_scores": [3] * 10},
        {"value": 0.1},
    ],
)
def test_invalid_tech_strength(strength: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        make_input({"contribution": {"tech_strength": strength}})


# --- 할인율 ------------------------------------------------------------------

BUILDUP = {
    "method": "wacc_buildup",
    "rate": None,
    "buildup": {
        "risk_free_rate": 0.03,
        "beta": 1.2,
        "market_risk_premium": 0.06,
        "size_premium": 0.02,
        "tech_risk_premium": 0.03,
        "base_cost_of_debt": 0.04,
        "company_size": "small",
        "debt_ratio": 0.3,
        "marginal_tax_rate": 0.2,
    },
}


def test_wacc_buildup_with_spread_table() -> None:
    result = evaluate(make_input({"discount_rate": BUILDUP}))
    d = result.discount_rate
    assert d.debt_spread == pytest.approx(0.03234)
    assert d.cost_of_equity == pytest.approx(0.152)
    assert d.rate == pytest.approx(0.1237616)
    assert [r.id for r in result.references] == ["kr-debt-spread-2021"]
    assert result.references[0].status == VerificationStatus.SECONDARY
    assert any("kr-debt-spread-2021" in w for w in result.warnings)


def test_tech_premium_on_wacc() -> None:
    overrides = {
        "discount_rate": {
            **BUILDUP,
            "buildup": {**BUILDUP["buildup"], "tech_risk_premium_target": "wacc"},
        }
    }  # type: ignore[dict-item]
    d = evaluate(make_input(overrides)).discount_rate
    ke = 0.03 + 1.2 * 0.06 + 0.02
    wacc = 0.7 * ke + 0.3 * (0.04 + 0.03234) * 0.8
    assert d.cost_of_equity == pytest.approx(ke)
    assert d.rate == pytest.approx(wacc + 0.03)


def test_explicit_spread_skips_table() -> None:
    overrides = {
        "discount_rate": {**BUILDUP, "buildup": {**BUILDUP["buildup"], "debt_spread": 0.01}}
    }  # type: ignore[dict-item]
    result = evaluate(make_input(overrides))
    assert result.discount_rate.debt_spread == 0.01
    assert result.references == []


def test_buildup_requires_spread_or_size() -> None:
    buildup = {**BUILDUP["buildup"], "company_size": None}  # type: ignore[dict-item]
    with pytest.raises(ValidationError, match="debt_spread"):
        make_input({"discount_rate": {**BUILDUP, "buildup": buildup}})


# --- 매출 --------------------------------------------------------------------


def test_revenue_market_share() -> None:
    inp = make_input(
        {
            "revenue": {
                "method": "market_share",
                "values": [],
                "market_size": [100, 200, 300],
                "market_share": [0.5, 0.5, 0.5],
            }
        }
    )
    assert [row.revenue for row in evaluate(inp).table] == [50, 100, 150]


def test_revenue_too_short_raises() -> None:
    with pytest.raises(ValueError, match="추정 기간"):
        evaluate(make_input({"revenue": {"values": [1000, 1000]}}))


def test_revenue_longer_than_life_warns() -> None:
    result = evaluate(make_input({"revenue": {"values": [1000] * 5}}))
    assert any("2개는 계산에 쓰지 않습니다" in w for w in result.warnings)


def test_series_ratio_per_year() -> None:
    result = evaluate(make_input({"operating": {"cogs_ratio": [0.5, 0.6, 0.7]}}))
    assert [round(row.cogs, 9) for row in result.table] == [500, 600, 700]


# --- 법인세 ------------------------------------------------------------------


def test_progressive_tax_brackets_in_million_won() -> None:
    schedule = resolve_tax(
        TaxInput(method="progressive", table="kr-corporate-tax-2023"),
        CurrencyUnit.MILLION_WON,
        ReferenceStore.builtin(),
        Recorder(),
    )
    # 300억 원 = 30,000백만원: 9%×200 + 19%×19,800 + 21%×10,000 = 18 + 3,762 + 2,100
    assert schedule.tax(30_000) == pytest.approx((18 + 3_762 + 2_100) * 1.1)
    assert schedule.tax(-5) == 0.0
    assert schedule.tax(100) == pytest.approx(9 * 1.1)


def test_flat_tax_floor() -> None:
    schedule = TaxSchedule("flat", 0.2, (), 1.0)
    assert schedule.tax(-100) == 0.0
    assert schedule.tax(100) == pytest.approx(20)


@pytest.mark.parametrize(
    "brackets",
    [
        [{"lower_won": 100, "upper_won": None, "rate": 0.1}],
        [
            {"lower_won": 0, "upper_won": 100, "rate": 0.1},
            {"lower_won": 200, "upper_won": None, "rate": 0.2},
        ],
        [{"lower_won": 0, "upper_won": 100, "rate": 0.1}],
    ],
)
def test_invalid_brackets(brackets: list[dict[str, object]]) -> None:
    inp = make_input({"tax": {"method": "progressive", "rate": None, "brackets": brackets}})
    with pytest.raises(ValueError, match="법인세 구간"):
        evaluate(inp)


def test_unverified_tax_table_warns() -> None:
    result = evaluate(
        make_input(
            {"tax": {"method": "progressive", "rate": None, "table": "kr-corporate-tax-2023"}}
        )
    )
    assert any("kr-corporate-tax-2023" in w and "확인" in w for w in result.warnings)
