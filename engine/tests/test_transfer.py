from __future__ import annotations

import math

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tve_engine.transfer import (
    LicenseFeeInput,
    MethodValue,
    ReconciliationInput,
    RightsScenario,
    compare_rights,
    license_fee_structure,
    reconcile,
)


def test_reconcile_weighted_average_and_range() -> None:
    r = reconcile(
        ReconciliationInput(
            methods=[
                MethodValue(method="로열티공제법", value=100, weight=3, rationale="거래 관행"),
                MethodValue(method="기술요소법", value=80, weight=2, rationale="재무 자료 충분"),
            ]
        )
    )
    assert math.isclose(r.value, 92.0)
    assert (r.low, r.high) == (80, 100)
    assert math.isclose(r.weights["로열티공제법"], 0.6)
    assert r.warnings == []


def test_reconcile_warnings() -> None:
    r = reconcile(
        ReconciliationInput(
            methods=[
                MethodValue(method="로열티공제법", value=100, weight=1),
                MethodValue(method="원가법", value=30, weight=0),
            ]
        )
    )
    assert r.value == 100
    joined = " ".join(r.warnings)
    assert "1개" in joined and "차이가 큽니다" in joined and "근거가 없습니다" in joined
    with pytest.raises(ValueError, match="가중치 합"):
        ReconciliationInput(methods=[MethodValue(method="a", value=1, weight=0)])
    with pytest.raises(ValueError, match="중복"):
        ReconciliationInput(
            methods=[
                MethodValue(method="a", value=1, weight=1),
                MethodValue(method="a", value=2, weight=1),
            ]
        )


def test_license_fee_hand_calculation() -> None:
    # 손계산: 정액 30, 매출 PV = 1000/1.1 + 2000/1.1² = 2561.98347…, 경상률 = 70 / 2561.98347…
    r = license_fee_structure(
        LicenseFeeInput(tech_value=100, upfront_share=0.3, revenues=[1000, 2000], discount_rate=0.1)
    )
    assert math.isclose(r.upfront, 30)
    assert math.isclose(r.revenue_pv, 1000 / 1.1 + 2000 / 1.21)
    assert math.isclose(r.running_rate, 70 / (1000 / 1.1 + 2000 / 1.21))
    assert math.isclose(r.running_rate, 0.027322580645161, rel_tol=1e-12)
    assert r.warnings == []


def test_license_fee_minimum_upfront_and_high_rate() -> None:
    r = license_fee_structure(
        LicenseFeeInput(
            tech_value=100,
            upfront_share=0.1,
            revenues=[100, 100],
            discount_rate=0.1,
            minimum_upfront=20,
        )
    )
    assert r.upfront == 20
    assert any("최소 기준" in w for w in r.warnings) and any("높습니다" in w for w in r.warnings)
    with pytest.raises(ValueError, match="현재가치가 0"):
        license_fee_structure(
            LicenseFeeInput(tech_value=100, upfront_share=0.5, revenues=[0, 0], discount_rate=0.1)
        )


@given(
    value=st.floats(1, 1e6),
    share=st.floats(0, 1),
    revenues=st.lists(st.floats(1, 1e7), min_size=1, max_size=10),
    rate=st.floats(0.01, 0.5),
    mid=st.booleans(),
)
def test_license_fee_recovers_tech_value(
    value: float, share: float, revenues: list[float], rate: float, mid: bool
) -> None:
    """정액기술료 + 경상기술료 현재가치 = 기술가치."""
    timing = "mid_year" if mid else "end_of_year"
    r = license_fee_structure(
        LicenseFeeInput(
            tech_value=value,
            upfront_share=share,
            revenues=revenues,
            discount_rate=rate,
            timing=timing,
        )
    )
    shift = 0.5 if mid else 1.0
    pv = sum(y / (1 + rate) ** (i + shift) for i, y in enumerate(r.yearly_running))
    assert math.isclose(r.upfront + pv, value, rel_tol=1e-9)


def test_compare_rights() -> None:
    rows = compare_rights(
        200,
        [
            RightsScenario(name="양도", multiplier=1.0),
            RightsScenario(name="전용실시권", multiplier=0.8, rationale="독점 실시"),
            RightsScenario(name="통상실시권", multiplier=0.4),
        ],
    )
    assert [r.value for r in rows] == [200, 160, 80]
    with pytest.raises(ValueError, match="통상실시권"):
        compare_rights(
            1,
            [
                RightsScenario(name="전용실시권", multiplier=0.3),
                RightsScenario(name="통상실시권", multiplier=0.5),
            ],
        )
