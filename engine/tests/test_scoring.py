from __future__ import annotations

import math

import pytest

from tve_engine import evaluate
from tve_engine.scoring import (
    IP_VALIDITY_ITEMS,
    LIFE_FACTORS,
    ROYALTY_ADJUSTMENT2_ITEMS,
    ROYALTY_ADJUSTMENT_ITEMS,
    TECH_RISK_ITEMS,
    TECH_STRENGTH_BUSINESS,
    TECH_STRENGTH_TECHNICAL,
    composition_share,
    tech_risk_premium,
)

from .conftest import make_input


def test_item_catalogs_match_guide_tables() -> None:
    assert len(LIFE_FACTORS) == 10 and sum(i.weight for i in LIFE_FACTORS) * 5 == 205  # 표 17
    assert len(TECH_STRENGTH_TECHNICAL) == len(TECH_STRENGTH_BUSINESS) == 10  # 표 29
    assert len(TECH_RISK_ITEMS) == 10  # 표 24
    assert len(ROYALTY_ADJUSTMENT_ITEMS) == 15  # 표 31
    assert len(ROYALTY_ADJUSTMENT2_ITEMS) == 10  # 표 35 (권리성 제외)
    assert {i.group for i in ROYALTY_ADJUSTMENT2_ITEMS} == {"기술성", "시장성·사업성"}
    assert len(IP_VALIDITY_ITEMS) == 8  # 표 39
    groups = [i.group for i in ROYALTY_ADJUSTMENT_ITEMS]
    assert (groups.count("기술성"), groups.count("권리성"), groups.count("시장성/사업성")) == (
        6,
        3,
        6,
    )


@pytest.mark.parametrize(
    ("total", "expected"),
    # 표 25 (반올림 0.01%p)
    [
        (50, 0.0018),
        (45, 0.0113),
        (41, 0.0199),
        (40, 0.0222),
        (31, 0.0475),
        (30, 0.0510),
        (20, 0.1001),
    ],
)
def test_tech_risk_premium_table25(total: int, expected: float) -> None:
    # 본문 함수식의 계수가 반올림되어 표 25와 최대 0.013%p 차이가 난다
    assert abs(tech_risk_premium(total) - expected) < 0.00015


def test_tech_risk_premium_bounds() -> None:
    assert tech_risk_premium(12) == tech_risk_premium(20)  # 20점 미만은 최대값
    with pytest.raises(ValueError):
        tech_risk_premium(51)


def test_composition_table28_example() -> None:
    # 표 28: 구성기술1 60% (1-1 30% ○, 1-i 20% ○), 구성기술2 30% (2-1 30% ○, 2-j 20% ○),
    # 구성기술3 10% → 45%
    share = composition_share(
        [
            (0.6, [(0.3, True), (0.2, True), (0.5, False)]),
            (0.3, [(0.3, True), (0.2, True), (0.5, False)]),
            (0.1, [(1.0, False)]),
        ]
    )
    assert math.isclose(share, 0.45)
    with pytest.raises(ValueError, match="구성기술 비중"):
        composition_share([(0.5, [(1.0, True)])])
    with pytest.raises(ValueError, match="요소기술 비중"):
        composition_share([(1.0, [(0.5, True)])])


def test_engine_uses_composition_and_risk_scores() -> None:
    table = [
        {
            "name": "소재",
            "weight": 0.6,
            "elements": [
                {"name": "합성", "weight": 0.5, "target": True},
                {"name": "정제", "weight": 0.5},
            ],
        },
        {"name": "공정", "weight": 0.4, "elements": [{"name": "열처리", "weight": 1.0}]},
    ]
    r = evaluate(make_input({"contribution": {"tech_share": None, "tech_share_table": table}}))
    assert math.isclose(r.contribution.tech_share or 0, 0.3)
    assert any(s.key == "contribution.composition[0]" for s in r.trace)
    with pytest.raises(ValueError, match="기술구성표"):
        make_input({"contribution": {"tech_share": 0.5, "tech_share_table": table}})

    data = {
        "discount_rate": {
            "method": "wacc_buildup",
            "rate": None,
            "buildup": {
                "risk_free_rate": 0.03,
                "beta": 1.0,
                "market_risk_premium": 0.06,
                "base_cost_of_debt": 0.05,
                "debt_spread": 0.02,
                "debt_ratio": 0.3,
                "marginal_tax_rate": 0.2,
                "tech_risk_method": "scores",
                "tech_risk_scores": [3] * 10,
            },
        }
    }
    r = evaluate(make_input(data))
    step = next(s for s in r.trace if s.key == "discount.tech_risk_premium")
    assert math.isclose(step.value, tech_risk_premium(30))
    assert any(a.id == "discount.tech_risk_scores" for a in r.assumptions)
