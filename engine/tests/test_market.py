"""시장접근법(거래사례비교법)과 유사기업 재무정보."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from tve_engine import ValuationInput, evaluate, evaluate_full

G10 = Path(__file__).parent / "golden" / "g10_market_hand.yaml"


def _base() -> dict[str, Any]:
    case = yaml.safe_load(G10.read_text(encoding="utf-8"))
    return copy.deepcopy(case["input"])


def test_market_value_and_conclusion() -> None:
    data = _base()
    data["conclusion"] = {
        "method": "weighted",
        "weights": {"기술요소법": 1, "시장접근법": 1},
        "rationale": "두 방법을 같은 비중으로",
    }
    result = evaluate(ValuationInput.model_validate(data))
    assert result.market is not None
    assert result.market.value == pytest.approx(415.8)
    names = {o.method for o in result.conclusion.outcomes}  # type: ignore[union-attr]
    assert "시장접근법" in names
    expected = (result.tech_value + 415.8) / 2
    assert result.concluded_value == pytest.approx(expected)
    ids = {a.id for a in result.assumptions}
    assert {"market.formula", "market.median"} <= ids
    assert any("비교 가능성" in w for w in result.warnings)
    # 근거가 다 있는 사례는 사례별 경고가 없다
    assert not any("거래사례 'A'" in w for w in result.warnings)


def test_market_mean_and_warnings() -> None:
    data = _base()
    data["market"]["aggregation"] = "mean"
    data["market"]["rationale"] = None
    cases = data["market"]["comparables"]
    cases[0]["adjustments"][0]["rationale"] = None
    cases[1]["year"] = 2020  # 시점수정 없음
    cases[2]["time_basis"] = None
    cases[2]["adjustments"].append({"factor": "시장성", "ratio": 2.0, "rationale": "큼"})
    cases[3]["note"] = None
    result = evaluate(ValuationInput.model_validate(data))
    assert result.market is not None
    assert result.market.value == pytest.approx((415.8 + 400 + 990) / 3)
    joined = "\n".join(result.warnings)
    assert "거래사례 선정 기준을 적으세요" in joined
    assert "거래사례 'A'의 조정 근거가 없습니다: 기술성" in joined
    assert "거래사례 'B'은 2020년 거래인데 시점수정을 하지 않았습니다" in joined
    assert "거래사례 'C'의 시점수정 근거" in joined
    assert "거래사례 'C'의 조정 배수가 3.00배" in joined
    assert "거래사례 'D'을 채택하지 않은 사유" in joined
    assert "조정가액 차이가 큽니다" in joined


def test_market_few_cases_and_validation() -> None:
    data = _base()
    data["market"]["comparables"] = data["market"]["comparables"][:1]
    result = evaluate(ValuationInput.model_validate(data))
    assert any("채택한 거래사례가 1건" in w for w in result.warnings)
    data["market"]["comparables"][0]["adopted"] = False
    with pytest.raises(ValidationError, match="1건 이상"):
        ValuationInput.model_validate(data)
    data = _base()
    data["market"]["comparables"][1]["name"] = "A"
    with pytest.raises(ValidationError, match="중복"):
        ValuationInput.model_validate(data)


def _peers(apply: list[str]) -> dict[str, Any]:
    return {
        "rationale": "동일 제품군 상장사",
        "apply": apply,
        "companies": [
            {
                "name": "갑",
                "source": "DART",
                "years": [
                    {"year": 2022, "cogs_ratio": 0.60, "sga_ratio": 0.20},
                    {"year": 2023, "cogs_ratio": 0.62, "sga_ratio": 0.21},
                    {"year": 2024, "cogs_ratio": 0.64, "sga_ratio": 0.22},
                ],
            },
            {
                "name": "을",
                "source": "DART",
                "years": [
                    {"year": 2022, "cogs_ratio": 0.50},
                    {"year": 2023, "cogs_ratio": 0.52},
                    {"year": 2024, "cogs_ratio": 0.54, "sga_ratio": 0.18},
                ],
            },
            {
                "name": "병",
                "source": "DART",
                "years": [{"year": 2024, "cogs_ratio": 0.56, "sga_ratio": 0.20}],
            },
        ],
    }


def test_peers_recent_weighted_average_applied() -> None:
    data = _base()
    del data["market"]
    data["operating"] = {"sga_ratio": 0.2, "peers": _peers(["cogs_ratio"])}
    ev = evaluate_full(ValuationInput.model_validate(data))
    peers = ev.result.peers
    assert peers is not None
    cogs = next(a for a in peers.averages if a.key == "cogs_ratio")
    # 2022 평균 0.55, 2023 0.57, 2024 (0.64+0.54+0.56)/3 = 0.58 → (0.55 + 0.57×2 + 0.58×3)/6
    expected = (0.55 + 0.57 * 2 + 0.58 * 3) / 6
    assert cogs.value == pytest.approx(expected)
    assert cogs.applied and cogs.companies == 3
    sga = next(a for a in peers.averages if a.key == "sga_ratio")
    assert not sga.applied
    assert ev.input.operating.cogs_ratio == pytest.approx(expected)
    # 직접 넣은 비율로 같은 값을 넣은 평가와 기술가치가 같다
    plain = _base()
    del plain["market"]
    plain["operating"] = {"cogs_ratio": expected, "sga_ratio": 0.2}
    assert evaluate(ValuationInput.model_validate(plain)).tech_value == pytest.approx(
        ev.result.tech_value
    )
    assert "peers.recent" in {a.id for a in ev.result.assumptions}


def test_peers_scenario_and_validation() -> None:
    data = _base()
    del data["market"]
    data["operating"] = {"sga_ratio": 0.2, "peers": _peers(["cogs_ratio"])}
    data["scenarios"] = [{"name": "비관", "overrides": {"discount_rate": {"rate": 0.12}}}]
    result = evaluate(ValuationInput.model_validate(data))
    assert result.scenarios[0].tech_value < result.tech_value

    data["operating"]["cogs_ratio"] = 0.6
    with pytest.raises(ValidationError, match="직접 넣지 않습니다"):
        ValuationInput.model_validate(data)
    data["operating"] = {"sga_ratio": 0.2}
    with pytest.raises(ValidationError, match="cogs_ratio"):
        ValuationInput.model_validate(data)
    few = _peers([])
    few["companies"] = few["companies"][:2]
    few["companies"][0]["source"] = None
    data["operating"] = {"cogs_ratio": 0.6, "sga_ratio": 0.2, "peers": few}
    result = evaluate(ValuationInput.model_validate(data))
    joined = "\n".join(result.warnings)
    assert "유사기업이 2개사" in joined and "출처가 없습니다: 갑" in joined
    assert result.peers is not None and not any(a.applied for a in result.peers.averages)


def test_market_additive_adjustment() -> None:
    data = _base()
    data["market"]["adjustment"] = "add"
    case = data["market"]["comparables"][0]
    case["adjustments"] = [
        {"factor": "기술성", "ratio": 1.2, "rationale": "a"},
        {"factor": "시장성", "ratio": 0.9, "rationale": "b"},
    ]
    result = evaluate(ValuationInput.model_validate(data))
    assert result.market is not None
    first = result.market.comparables[0]
    assert first.adjustment == pytest.approx(1.1)  # 1 + 0.2 − 0.1 (곱이면 1.08)
    assert first.adjusted == pytest.approx(case["price"] * case["time_factor"] * 1.1)
    ids = {a.id for a in result.assumptions}
    assert "market.additive" in ids and "market.formula" not in ids
