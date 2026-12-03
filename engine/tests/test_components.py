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
    ("scores", "expected_life", "expected_pct"),
    [
        # 가이드 p.72: 획득값 = 합 ÷ (5 × 항목수) × 100, 기준 60%, 최소 20%, 최대 100%
        ([4, 4, 5, 3], 8.5, 80.0),  # 16/20 → 80% → 7 + 3 × (80 − 60)/40
        ([2, 2, 2, 2], 6.0, 40.0),  # 40% → 5 + 2 × (40 − 20)/40
        ([3, 3, 3, 3], 7.0, 60.0),  # 기준값 → 중앙값
        ([5, 5, 5, 5], 10.0, 100.0),  # 최대 → Q3
        ([1, 1, 1, 1], 5.0, 20.0),  # 최소 → Q1
    ],
)
def test_tct_adjusted_life(scores: list[int], expected_life: float, expected_pct: float) -> None:
    life, pct = tct_adjusted_life(TCT, scores, 1, 5)
    assert math.isclose(life, expected_life)
    assert math.isclose(pct, expected_pct)


def test_tct_guide_examples() -> None:
    """가이드 pp.71~76 예시."""
    from tve_engine.models import TctBasis

    # 표 17 가중치, 획득값 64 = 132/205 × 100 (p.71)
    weights = [7, 4, 5, 3, 3, 4, 4, 4, 3, 4]
    assert sum(weights) * 5 == 205
    # 모델 Ⅱ 예시 (p.76): TCT 4.5/8/14.5, 획득값 62.4% → 8 + 6.5 × 2.4/40 = 8.39
    tct = TctBasis(q1=4.5, median=8, q3=14.5)
    scores_624 = [3] * 22 + [4] * 3  # 78 ÷ (5 × 25) = 62.4%
    life, pct = tct_adjusted_life(tct, scores_624, 1, 5)
    assert math.isclose(pct, 62.4)
    assert round(life, 2) == 8.39 and round(life) == 8  # 반올림 → 8년
    scores = [3, 4, 4, 3, 3, 3, 3, 3, 3, 3]  # Σw·s = 123 + 4 + 5 = 132 (가중치 표 17)
    assert sum(w * s for w, s in zip(weights, scores, strict=True)) == 132
    life, pct = tct_adjusted_life(TCT, scores, 1, 5, [float(w) for w in weights])
    assert math.isclose(pct, 132 / 205 * 100)
    assert math.isclose(life, 7 + 3 * (pct - 60) / 40)
    # 기준값 변경
    life, _ = tct_adjusted_life(TCT, [3, 3, 3, 3], 1, 5, None, 50.0)
    assert math.isclose(life, 7 + 3 * (60 - 50) / 50)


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


def test_legal_remaining_life_caps_economic_life() -> None:
    from tve_engine import evaluate

    from .conftest import make_input

    r = evaluate(make_input({"economic_life": {"years": 3, "legal_remaining_years": 2}}))
    assert r.economic_life.years == 2 and len(r.table) == 2
    assert any("법적 잔존기간" in w for w in r.warnings)
    r = evaluate(make_input({"economic_life": {"years": 3, "legal_remaining_years": 10}}))
    assert r.economic_life.years == 3 and not any("법적 잔존기간" in w for w in r.warnings)


def test_investment_recovery_toggle() -> None:
    from tve_engine import evaluate

    from .conftest import make_input

    on = evaluate(make_input({"operating": {"capex_ratio": 0.1, "depreciation_ratio": 0.02}}))
    off = evaluate(
        make_input(
            {
                "operating": {
                    "capex_ratio": 0.1,
                    "depreciation_ratio": 0.02,
                    "investment_recovery": False,
                }
            }
        )
    )
    last_on, last_off = on.table[-1], off.table[-1]
    assert last_off.investment_recovery == 0 and last_on.investment_recovery > 0
    assert on.tech_value > off.tech_value
    # 자산 부분이 음수(감가상각 > 자본적지출)이면 0
    r = evaluate(
        make_input(
            {"operating": {"capex_ratio": 0.0, "depreciation_ratio": 0.05, "nwc_ratio": 0.0}}
        )
    )
    assert r.table[-1].investment_recovery == 0


def test_life_model1_elapsed_and_lead() -> None:
    from tve_engine import evaluate

    from .conftest import make_input

    base = {
        "method": "tct_model1",
        "years": None,
        "tct": {"q1": 4.5, "median": 8, "q3": 14.5},
        "factor_scores": [1, 1, 0, 0, 0, 0, 0, 0, 0, 0],
        "rounding": "round",
    }
    # 가이드 p.75 예시: 8 × (1 + 2/20) = 8.8 → 반올림 9년
    revenue = {"revenue": {"values": [1000.0] * 9}}
    r = evaluate(make_input({"economic_life": base, **revenue}))
    assert math.isclose(r.economic_life.computed_years, 8.8) and len(r.table) == 9
    # 등록 후 3년 경과 → 5.8 → 6년, 사업화 준비 1년 → 추정기간 7년
    r = evaluate(
        make_input(
            {
                "economic_life": {
                    **base,
                    "elapsed_since_registration": 3,
                    "commercialization_lead_years": 1,
                },
                **revenue,
            }
        )
    )
    assert math.isclose(r.economic_life.years, 5.8) and r.economic_life.lead_years == 1
    assert len(r.table) == 7
    with pytest.raises(ValueError, match="−2~\\+2"):
        make_input({"economic_life": {**base, "factor_scores": [3] * 10}})
