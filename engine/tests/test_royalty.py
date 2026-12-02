from __future__ import annotations

import copy
import math
from typing import Any

import pytest

from tve_engine import ValuationInput, evaluate

BASE: dict[str, Any] = {
    "meta": {"name": "R", "valuation_date": "2026-12-31", "purpose": "tech_transfer"},
    "economic_life": {"method": "direct", "years": 3},
    "revenue": {"method": "explicit", "base_year_revenue": 1000, "values": [1000, 1000, 1000]},
    "operating": {"cogs_ratio": 0.5, "sga_ratio": 0.2},
    "tax": {"method": "flat", "rate": 0.2},
    "contribution": {
        "industry_factor": {"value": 0.5},
        "tech_share": 0.8,
        "tech_strength": {"value": 0.6},
    },
    "discount_rate": {"method": "direct", "rate": 0.2},
    "royalty": {
        "base_rate": {
            "method": "industry_stats",
            "industry": {"industry_code": "C27", "q1": 0.02, "median": 0.0413, "q3": 0.06},
            "skipped_steps_reason": "거래사례 없음",
        },
        "tech_share": 0.45,
        "adjustment": {"value": 1.44},
    },
}


def _run(patch: dict[str, Any] | None = None) -> Any:
    data = copy.deepcopy(BASE)
    for path, value in (patch or {}).items():
        node = data
        keys = path.split(".")
        for k in keys[:-1]:
            node = node[k]
        node[keys[-1]] = value
    return evaluate(ValuationInput.model_validate(data))


def test_guide_p130_final_rate_example() -> None:
    # 가이드 p.130: 4.13% × 45% × 144% × 100% = 2.68%
    r = _run().royalty
    assert math.isclose(r.final_rate, 0.0413 * 0.45 * 1.44)
    assert round(r.final_rate * 100, 2) == 2.68
    # 손계산: 연 로열티 1000 × 2.676% = 26.76, 세후 21.41, PV = 21.41 × (1/1.2 + 1/1.44 + 1/1.728)
    after_tax = 1000 * r.final_rate * 0.8
    assert math.isclose(r.value, after_tax * (1 / 1.2 + 1 / 1.44 + 1 / 1.728))


def test_adjustment_scores_guide_table31() -> None:
    # 표 31: 총점 14 → 1 + 14/30 = 1.4667 (15개 항목)
    scores = [2, 2, 2, 2, 2, 2, 1, 1, 0, 0, 0, 0, 0, 0, 0]
    assert sum(scores) == 14
    r = _run({"royalty.adjustment": {"scores": scores}}).royalty
    assert math.isclose(r.adjustment_factor, 1 + 14 / 30)
    with pytest.raises(ValueError, match="15개"):
        _run({"royalty.adjustment": {"scores": [1, 1]}})
    with pytest.raises(ValueError, match="−2~\\+2"):
        _run({"royalty.adjustment": {"scores": [3] + [0] * 14}})
    # 기관 자체 산정표: 20개 항목, 제수 40
    r = _run(
        {"royalty.adjustment": {"scores": [1] * 16 + [0] * 4, "divisor": 40, "expected_items": 20}}
    ).royalty
    assert math.isclose(r.adjustment_factor, 1.4)


def test_base_rate_methods() -> None:
    r = _run(
        {
            "royalty.base_rate": {
                "method": "comparable",
                "comparables": [
                    {"name": "A", "rate": 0.03},
                    {"name": "B", "rate": 0.05},
                    {"name": "C", "rate": 0.04},
                    {"name": "D", "rate": 0.9, "adopted": False},
                ],
            }
        }
    )
    assert math.isclose(r.royalty.base_rate, 0.04) and r.royalty.base_method == "comparable"
    assert not any("skipped_steps_reason" in w for w in r.warnings)

    r = _run({"royalty.base_rate": {"method": "rule_of_thumb", "operating_margin": 0.12}})
    assert math.isclose(r.royalty.base_rate, 0.03)
    assert any("skipped_steps_reason" in w for w in r.warnings)
    assert any(a.id == "royalty.rule_of_thumb" for a in r.assumptions)

    r = _run({"royalty.base_rate.point": "q3"})
    assert math.isclose(r.royalty.base_rate, 0.06)
    assert any("Q1·Q3" in w for w in r.warnings)
    with pytest.raises(ValueError, match="Q1 ≤ 중앙값"):
        _run({"royalty.base_rate.industry.q1": 0.05})


def test_tech_share_and_pioneering() -> None:
    r = _run({"royalty.tech_share": None})
    assert r.royalty.tech_share == 0.8  # 기술요소법의 기술의 비중을 함께 쓴다
    assert not any("기술의 비중이 다릅니다" in w for w in r.warnings)
    assert any("기술의 비중이 다릅니다" in w for w in _run().warnings)

    r = _run({"royalty.pioneering_rate": 0.4})
    assert any("사유" in w for w in r.warnings) and any("50~100%" in w for w in r.warnings)
    base = _run().royalty.value
    assert math.isclose(
        _run({"royalty.pioneering_rate": 0.5, "royalty.pioneering_reason": "임상"}).royalty.value,
        base / 2,
    )


def test_royalty_sensitivity_consistent() -> None:
    r = _run().royalty
    by_param = {s.parameter: s for s in r.sensitivity}
    centre = next(p for p in by_param["royalty_rate"].points if p.shift == 1.0)
    assert math.isclose(centre.tech_value or 0, r.value)
    doubled = _run({"royalty.adjustment": {"value": 1.44 * 1.2}}).royalty.value
    up = next(p for p in by_param["royalty_rate"].points if p.shift == 1.2)
    assert math.isclose(up.tech_value or 0, doubled)
    zero = next(p for p in by_param["discount_rate"].points if p.shift == 0.0)
    assert math.isclose(zero.tech_value or 0, r.value)


def test_conclusion_modes() -> None:
    r = _run()
    assert r.conclusion is None and r.concluded_value == r.tech_value
    assert any("결론 방식" in w for w in r.warnings)
    income, royalty = r.tech_value, r.royalty.value

    w = _run(
        {
            "conclusion": {
                "method": "weighted",
                "weights": {"기술요소법": 1, "로열티공제법": 3},
                "rationale": "거래 관행",
            }
        }
    )
    assert math.isclose(w.concluded_value, 0.25 * income + 0.75 * royalty)
    assert w.conclusion.low == min(income, royalty)

    s = _run(
        {"conclusion": {"method": "selected", "selected": "로열티공제법", "rationale": "이전 목적"}}
    )
    assert s.concluded_value == royalty

    ext = _run(
        {
            "conclusion": {
                "method": "manual",
                "value": 10_000,
                "external": [{"method": "거래사례비교법", "value": 50}],
                "rationale": "협상 범위",
            }
        }
    )
    assert ext.concluded_value == 10_000
    assert any("범위 밖" in w for w in ext.warnings)
    assert len(ext.conclusion.outcomes) == 3

    with pytest.raises(ValueError, match="결과가 없는 방법"):
        _run({"conclusion": {"method": "weighted", "weights": {"원가법": 1}, "rationale": "x"}})
    with pytest.raises(ValueError, match="rationale"):
        _run({"conclusion": {"method": "selected", "selected": "기술요소법", "rationale": ""}})


def test_ip_collateral_unchanged_without_royalty() -> None:
    data = copy.deepcopy(BASE)
    del data["royalty"]
    data["meta"]["purpose"] = "ip_collateral"
    r = evaluate(ValuationInput.model_validate(data))
    assert r.royalty is None and r.conclusion is None and r.concluded_value == r.tech_value
