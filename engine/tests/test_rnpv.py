"""rNPV: 신약 승인확률 일정, 입력 검증, 존속기간 연장 상한 (2021 실무가이드 Ⅴ장)."""

from __future__ import annotations

import math

import pytest
from pydantic import ValidationError

from tve_engine import evaluate
from tve_engine.models import DevelopmentStage
from tve_engine.rnpv import approval_schedule

from .conftest import make_input

STAGES_1 = [
    DevelopmentStage(name="전임상", years=1, success_rate=1.0),
    DevelopmentStage(name="임상1상", years=1, success_rate=0.701),
    DevelopmentStage(name="임상2상", years=1, success_rate=0.483),
    DevelopmentStage(name="임상3상", years=1, success_rate=0.739),
    DevelopmentStage(name="NDA", years=1, success_rate=0.904),
]


def test_schedule_matches_guide_example_1() -> None:
    """예시 ①(pp.176~185): 승인확률 100, 100, 70.1, 33.9, 25.0, 이후 22.6%."""
    schedule = approval_schedule(STAGES_1, 13)
    assert [name for name, _ in schedule[:6]] == [
        "전임상",
        "임상1상",
        "임상2상",
        "임상3상",
        "NDA",
        "출시",
    ]
    shown = [round(p * 100, 1) for _, p in schedule]
    assert shown[:6] == [100.0, 100.0, 70.1, 33.9, 25.0, 22.6]
    assert all(p == schedule[5][1] for _, p in schedule[5:])

    # 가이드 연도별 현재가치에 승인확률을 곱하면 위험조정 합계 3,194, 기여도 41.79% → 1,335
    pvs = [-2324, -1547, -1622, -3404, -1934, -362, 2257, 5371, 6212, 8202, 7432, 6236, 8149]
    total = sum(pv * p for pv, (_, p) in zip(pvs, schedule, strict=True))
    assert abs(total - 3194) < 1
    assert abs(total * 0.4179 - 1335) < 1


def test_schedule_without_launch_and_truncation() -> None:
    schedule = approval_schedule(STAGES_1[:2], 1)
    assert schedule == [("전임상", 1.0)]


def _rnpv(**rnpv: object) -> dict[str, object]:
    base: dict[str, object] = {
        "variant": "general",
        "stages": [
            {"name": "임상2상", "years": 1, "success_rate": 0.3},
            {"name": "임상3상", "years": 1, "success_rate": 0.6},
        ],
    }
    base.update(rnpv)
    return {
        "economic_life": {"years": 3, "commercialization_lead_years": 2},
        "revenue": {"values": [0, 50, 100, 120, 130]},
        "rnpv": base,
    }


def test_general_rnpv_multiplies_tech_pv() -> None:
    result = evaluate(make_input(_rnpv()))
    assert result.rnpv is not None
    probs = [r.approval_probability for r in result.rnpv.table]
    assert probs == pytest.approx([1.0, 0.3, 0.18, 0.18, 0.18])
    expected = sum(r.tech_pv * p for r, p in zip(result.table, probs, strict=True))
    assert math.isclose(result.rnpv.value, expected)
    assert math.isclose(result.rnpv.unadjusted_value, result.tech_value)
    assert any("결론 방식" in w for w in result.warnings)


def test_general_rejects_royalty_items_and_royalty_needs_rate() -> None:
    with pytest.raises(ValidationError, match="로열티 기반 rNPV"):
        make_input(_rnpv(front_payments=[{"period": 1, "amount": 10}]))
    with pytest.raises(ValidationError, match="로열티"):
        make_input(_rnpv(variant="royalty"))


def test_warnings_for_lead_mismatch_and_risk_premium() -> None:
    data = _rnpv()
    data["economic_life"] = {"years": 3, "commercialization_lead_years": 1}
    data["revenue"] = {"values": [0, 100, 120, 130]}
    result = evaluate(make_input(data))
    assert any("사업화 준비기간(1년)이 다릅니다" in w for w in result.warnings)

    from .test_components import BUILDUP

    data = _rnpv()
    data["discount_rate"] = BUILDUP
    result = evaluate(make_input(data))
    assert any("위험 이중 반영" in w for w in result.warnings)


def test_term_extension_caps_horizon() -> None:
    data = _rnpv()
    data["economic_life"] = {
        "years": 3,
        "commercialization_lead_years": 2,
        "legal_remaining_years": 3,
        "term_extension_years": 1,
    }
    result = evaluate(make_input(data))
    assert result.economic_life.years == 2  # 3 + 1 − 준비기간 2
    assert len(result.table) == 4
    assert any("유효 존속기간" in w for w in result.warnings)
    with pytest.raises(ValidationError):
        make_input({"economic_life": {"years": 3, "term_extension_years": 6}})
