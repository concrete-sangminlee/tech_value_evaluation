"""E4: 업종 평균 재무정보로 자본적지출 추정 (2021 실무가이드 pp.94~95)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from tve_engine import evaluate_full

from .conftest import make_input

INDUSTRY = {
    "capex_ratio": 0.0,
    "capex_method": "industry_average",
    "asset_intensity": [0.5, 0.4, 0.3, 0.3, 0.3],
    "capex_rationale": "사업주체가 확정되지 않아 동업종 평균 유·무형자산 비중을 사용",
}


def test_capex_follows_revenue_change_plus_depreciation() -> None:
    inp = make_input({"operating": INDUSTRY})
    ev = evaluate_full(inp)
    rows = ev.result.table
    previous = inp.revenue.base_year_revenue
    intensity = INDUSTRY["asset_intensity"]
    for i, row in enumerate(rows):
        expected = (row.revenue - previous) * intensity[i] + row.depreciation  # type: ignore[index]
        assert row.capex == pytest.approx(expected)
        previous = row.revenue
    assert any("업종 평균" in w for w in ev.result.warnings)
    assert "capex.industry_average" in {a.id for a in ev.result.assumptions}


def test_revenue_decline_gives_asset_decrease() -> None:
    inp = make_input({"operating": INDUSTRY, "revenue": {"values": [100, 80, 80, 80, 80]}})
    rows = evaluate_full(inp).result.table
    assert rows[1].capex == pytest.approx((80 - 100) * 0.4 + rows[1].depreciation)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"capex_rationale": " "}, "사유"),
        ({"asset_intensity": None}, "asset_intensity"),
        ({"capex_ratio": 0.05}, "capex_ratio"),
        ({"asset_intensity": 11}, "asset_intensity"),
    ],
)
def test_industry_average_inputs_are_checked(change: dict[str, object], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        make_input({"operating": {**INDUSTRY, **change}})


def test_asset_intensity_needs_industry_method() -> None:
    with pytest.raises(ValidationError, match="industry_average"):
        make_input({"operating": {"asset_intensity": 0.4}})
