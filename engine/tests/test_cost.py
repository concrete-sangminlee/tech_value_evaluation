"""원가접근법: 원가 + 기회비용 − 기능적·경제적 진부화 (2021 실무가이드 pp.33~35, 표 5)."""

from __future__ import annotations

import math
from typing import Any

import pytest
from pydantic import ValidationError

from tve_engine import evaluate

from .conftest import make_input


def _cost(**cost: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "method": "replacement",
        "items": [{"name": "대체기술 개발비", "amount": 400}],
    }
    base.update(cost)
    return {"cost": base}


def test_rates_and_straight_line() -> None:
    r = evaluate(
        make_input(
            _cost(
                opportunity_cost={"rate": 0.1, "years": 2},
                functional_obsolescence={"rate": 0.05},
                economic_obsolescence={"elapsed_years": 3, "useful_life_years": 12},
            )
        )
    )
    assert r.cost is not None
    assert math.isclose(r.cost.opportunity_cost, 400 * 0.21)
    assert math.isclose(r.cost.functional_obsolescence, 20)
    assert math.isclose(r.cost.economic_obsolescence, 100)
    assert math.isclose(r.cost.value, 400 + 84 - 20 - 100)
    keys = {a.id for a in r.assumptions}
    assert {"cost.formula", "cost.opportunity_compound", "cost.economic_straight_line"} <= keys
    assert any("미래수익의 창출 가능성을 반영하지" in w for w in r.warnings)


def test_floor_at_zero_and_conclusion() -> None:
    data = _cost(functional_obsolescence={"amount": 500})
    data["conclusion"] = {
        "method": "selected",
        "selected": "원가접근법",
        "rationale": "미성숙 기술, 사업화 시장 없음",
    }
    r = evaluate(make_input(data))
    assert r.cost is not None and r.cost.value == 0
    assert any("0으로 둡니다" in w for w in r.warnings)
    assert r.conclusion is not None and r.conclusion.value == 0


def test_validation() -> None:
    with pytest.raises(ValidationError, match="하나만"):
        make_input(_cost(opportunity_cost={"amount": 1, "rate": 0.1}))
    with pytest.raises(ValidationError, match="함께"):
        make_input(_cost(economic_obsolescence={"elapsed_years": 2}))
    with pytest.raises(ValidationError, match="경제적 진부화에만"):
        make_input(_cost(functional_obsolescence={"elapsed_years": 1, "useful_life_years": 5}))
    with pytest.raises(ValidationError, match="기회비용에만"):
        make_input(_cost(economic_obsolescence={"rate": 0.1, "years": 2}))
    with pytest.raises(ValidationError):
        make_input(_cost(items=[]))


def test_historical_without_restatement_warns() -> None:
    r = evaluate(
        make_input(
            _cost(method="historical", items=[{"name": "인건비", "amount": 100, "year": 2019}])
        )
    )
    assert any("환산하지 않았습니다" in w for w in r.warnings)


def test_sequential_obsolescence() -> None:
    def run(order: str) -> Any:
        return evaluate(
            make_input(
                _cost(
                    functional_obsolescence={"rate": 0.25},
                    economic_obsolescence={"elapsed_years": 3, "useful_life_years": 12},
                    obsolescence_order=order,
                )
            )
        ).cost

    parallel, sequential = run("parallel"), run("sequential")
    assert math.isclose(parallel.economic_obsolescence, 400 * 0.25)
    # 순차: 경제적 진부화는 기능적 진부화(100)를 뺀 300에 적용한다
    assert math.isclose(sequential.economic_obsolescence, 300 * 0.25)
    assert math.isclose(sequential.value, 400 - 100 - 75)
    r = evaluate(
        make_input(_cost(economic_obsolescence={"amount": 30}, obsolescence_order="sequential"))
    )
    assert r.cost is not None and math.isclose(r.cost.value, 370)  # 금액 입력은 순서와 무관
    assert "cost.sequential_obsolescence" in {a.id for a in r.assumptions}
