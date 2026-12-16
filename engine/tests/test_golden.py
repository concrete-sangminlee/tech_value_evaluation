"""골든 케이스: 엔진과 독립적으로 구한 기대값과 비교한다 (tests/golden/README.md)."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest
import yaml

from tve_engine import ValuationInput, evaluate

from .conftest import GOLDEN_DIR

CASES = sorted(GOLDEN_DIR.glob("*.yaml"))


def _load(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _close(actual: float, expected: float, tol: float) -> bool:
    return math.isclose(actual, expected, rel_tol=tol, abs_tol=tol)


def test_golden_cases_exist() -> None:
    assert CASES, "골든 케이스가 없습니다"


@pytest.mark.parametrize("path", CASES, ids=lambda p: p.stem)
def test_golden_case(path: Path) -> None:
    case = _load(path)
    assert case["origin"] in {"hand", "guide-example", "report"}
    tol = float(case.get("tolerance", 1e-9))
    result = evaluate(ValuationInput.model_validate(case["input"]))
    expected = case["expected"]

    if "royalty" in expected:
        _check_royalty(result, expected["royalty"], tol)
    if "rnpv" in expected:
        _check_rnpv(result, expected["rnpv"], tol)
    if "cost" in expected:
        assert result.cost is not None
        for key, value in expected["cost"].items():
            assert _close(getattr(result.cost, key), float(value), tol), key
    if "market" in expected:
        assert result.market is not None
        for key, value in expected["market"].items():
            assert _close(getattr(result.market, key), float(value), tol), key
    if "tech_value" not in expected:
        return
    assert _close(result.tech_value, expected["tech_value"], tol)
    scalar_checks = {
        "business_value": result.business_value,
        "contribution": result.contribution.value,
        "discount_rate": result.discount_rate.rate,
        "economic_life": result.economic_life.years,
    }
    for key, actual in scalar_checks.items():
        if key in expected:
            assert _close(actual, float(expected[key]), tol), f"{key}: {actual} != {expected[key]}"

    by_year = {row.period.year: row for row in result.table}
    for row_expected in expected.get("rows", []):
        row = by_year[row_expected["year"]]
        for field, value in row_expected.items():
            if field == "year":
                continue
            actual = getattr(row, field)
            assert _close(actual, float(value), tol), (
                f"{row_expected['year']} {field}: {actual} != {value}"
            )


def _check_royalty(result: Any, expected: dict[str, Any], tol: float) -> None:
    royalty = result.royalty
    assert royalty is not None
    assert _close(royalty.final_rate, expected["final_rate"], tol)
    assert _close(royalty.value, expected["value"], tol)
    for key in ("pv_total", "ip_validity"):
        if key in expected:
            assert _close(getattr(royalty, key), expected[key], tol), key
    if "guide_value" in expected:  # 가이드 표의 반올림 결과와는 반올림 단위 안에서 일치
        assert abs(royalty.value - expected["guide_value"]) < 0.5
    by_year = {row.period.year: row for row in royalty.table}
    for row in expected.get("rows", []):
        # 가이드 현가계수는 소수 넷째 자리 반올림
        assert abs(by_year[row["year"]].discount_factor - row["discount_factor"]) < 5e-5


def _check_rnpv(result: Any, expected: dict[str, Any], tol: float) -> None:
    rnpv = result.rnpv
    assert rnpv is not None
    for key in ("value", "unadjusted_value", "cumulative_probability"):
        if key in expected:
            actual = getattr(rnpv, key)
            assert _close(actual, expected[key], tol), f"{key}: {actual} != {expected[key]}"
    if "guide_value" in expected:
        assert abs(rnpv.value - expected["guide_value"]) < 0.5
