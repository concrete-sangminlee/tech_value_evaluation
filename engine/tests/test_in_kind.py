from __future__ import annotations

import copy
from typing import Any

from tve_engine import ValuationInput, evaluate

from .conftest import make_input


def _with(in_kind: dict[str, Any], **extra: Any) -> Any:
    data = make_input().model_dump(mode="json")
    data["meta"]["purpose"] = "in_kind_contribution"
    data["sensitivity"] = {}
    data["scenarios"] = [
        {"name": "보수", "overrides": {"discount_rate": {"rate": 0.25}}},
    ]
    data["in_kind"] = in_kind
    data.update(copy.deepcopy(extra))
    return evaluate(ValuationInput.model_validate(data))


def test_amount_below_conservative_bound_passes() -> None:
    base = _with({"contribution_amount": 1}).in_kind
    assert base is not None
    low = base.conservative_value
    r = _with({"contribution_amount": low * 0.5}).in_kind
    assert r is not None and not r.errors
    assert {c.code for c in r.checks} <= {"IK_NON_GUIDE"}
    assert r.conservative_value <= r.concluded_value
    assert r.coverage == r.concluded_value / (low * 0.5)


def test_over_value_and_over_conservative() -> None:
    probe = _with({"contribution_amount": 1}).in_kind
    assert probe is not None
    over = _with({"contribution_amount": probe.concluded_value * 1.01})
    assert over.in_kind is not None
    assert [c.code for c in over.in_kind.errors] == ["IK_OVER_VALUE"]
    assert any("[현물출자]" in w for w in over.warnings)

    between = (probe.conservative_value + probe.concluded_value) / 2
    mid = _with({"contribution_amount": between}).in_kind
    assert mid is not None
    assert "IK_OVER_CONSERVATIVE" in {c.code for c in mid.checks} and not mid.errors
    # 보수적 하한은 시나리오·민감도 결과 중 최솟값
    assert "시나리오" in probe.conservative_basis or "민감도" in probe.conservative_basis

    thin = _with({"contribution_amount": probe.conservative_value * 0.95}).in_kind
    assert thin is not None and "IK_THIN_MARGIN" in {c.code for c in thin.checks}


def test_requires_sensitivity_and_scenarios() -> None:
    data = make_input().model_dump(mode="json")
    data["in_kind"] = {"contribution_amount": 1, "holding_company": True, "shares": 1000}
    r = evaluate(ValuationInput.model_validate(data)).in_kind
    assert r is not None
    codes = {c.code for c in r.checks}
    assert {"IK_NO_SENSITIVITY", "IK_NO_SCENARIO", "IK_HOLDING_COMPANY"} <= codes
    assert [c.code for c in r.errors] == ["IK_NO_SENSITIVITY"]
    assert r.price_per_share == 1 / 1000
