"""Phase E2 계산 정확성: 점검에서 확인된 V1~V13을 재현하고 고쳐졌는지 확인한다."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from tve_engine import ValuationInput, evaluate, evaluate_full, load_input
from tve_engine.cashflow import TaxSchedule
from tve_engine.xlsx import CALC, FIRST_PERIOD_COL, export_xlsx

from .conftest import ENGINE_DIR, make_input


def _rates(result: Any) -> list[float]:
    return [row.discount_factor for row in result.table]


# V1 -------------------------------------------------------------------------


def test_v1_round_never_exceeds_legal_term() -> None:
    inp = make_input(
        {
            "economic_life": {"years": 5, "legal_remaining_years": 3.5, "rounding": "round"},
            "revenue": {"values": [1000] * 5},
        }
    )
    result = evaluate(inp)
    lengths = [row.period.length for row in result.table]
    assert math.isclose(sum(lengths), 3.5)
    assert lengths[-1] == pytest.approx(0.5)
    assert any("비례 배분" in w for w in result.warnings)


def test_v1_uncapped_round_is_unchanged() -> None:
    result = evaluate(make_input({"economic_life": {"years": 2.6, "rounding": "round"}}))
    assert [row.period.length for row in result.table] == [1.0, 1.0, 1.0]


# V2 -------------------------------------------------------------------------


def test_v2_lead_plus_life_over_legal_term_warns_but_keeps_horizon() -> None:
    inp = make_input(
        {
            "economic_life": {
                "years": 3,
                "legal_remaining_years": 3,
                "commercialization_lead_years": 1,
            },
            "revenue": {"values": [0, 1000, 1000, 1000]},
        }
    )
    result = evaluate(inp)
    assert len(result.table) == 4
    assert any("법적 잔존기간" in w and "준비기간" in w for w in result.warnings)


# V3 -------------------------------------------------------------------------


def test_v3_mid_year_valuation_date_delays_discounting() -> None:
    year_end = evaluate(make_input())
    mid = evaluate(make_input({"meta": {"valuation_date": "2027-06-30"}}))
    # 2027-06-30 기준이면 첫 추정연도는 2028년, 그 1월 1일까지 0.5년을 더 할인한다
    assert mid.table[0].period.year == 2028
    assert mid.table[0].period.offset == pytest.approx(184 / 365)
    for a, b in zip(_rates(year_end), _rates(mid), strict=True):
        assert b == pytest.approx(a * 1.2 ** -(184 / 365))
    assert mid.tech_value < year_end.tech_value


def test_v3_projection_before_valuation_date_is_rejected() -> None:
    with pytest.raises(ValidationError, match="평가기준일"):
        make_input({"meta": {"valuation_date": "2026-12-31", "first_projection_year": 2026}})
    with pytest.raises(ValidationError):
        make_input({"meta": {"valuation_date": "1890-12-31"}})


# V4·V5 ----------------------------------------------------------------------


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
def test_v4_non_finite_inputs_are_rejected(bad: float) -> None:
    with pytest.raises(ValidationError):
        make_input({"revenue": {"values": [1000, bad, 1000]}})


def test_v4_overflow_result_is_an_error() -> None:
    growth = {"method": "growth", "values": [], "growth_rates": [1e200, 1e200, 1e200]}
    inp = make_input({"revenue": growth})
    with pytest.raises(ValueError, match="유한"):
        evaluate(inp)


def test_v5_conservative_bound_includes_all_methods() -> None:
    data = make_input().model_dump(mode="json")
    data["meta"]["purpose"] = "in_kind_contribution"
    data["cost"] = {"method": "reproduction", "items": [{"name": "인건비", "amount": 1}]}
    data["in_kind"] = {"contribution_amount": 1}
    result = evaluate(ValuationInput.model_validate(data))
    assert result.in_kind is not None and result.cost is not None
    assert result.in_kind.conservative_value <= result.cost.value


# V6 -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rounding", "expected"), [("round", 1.0), ("floor", 1.0), ("prorate", 1.4)]
)
def test_v6_life_cell_drives_horizon_for_every_rounding(
    rounding: str, expected: float, tmp_path: Path
) -> None:
    from openpyxl import load_workbook
    from pycel import ExcelCompiler

    inp = make_input(
        {"economic_life": {"years": 2.6, "rounding": rounding}, "revenue": {"values": [1000] * 4}}
    )
    path = export_xlsx(evaluate_full(inp), tmp_path / "v6.xlsx")
    wb = load_workbook(path)
    ws = wb["입력"]
    life_row = next(
        r
        for r in range(1, ws.max_row + 1)
        if str(ws.cell(r, 1).value or "").startswith("경제적 수명")
        and ws.cell(r, 2).value is not None
    )
    ws.cell(life_row, 2, 1.4)
    edited = tmp_path / "edited.xlsx"
    wb.save(edited)
    xl = ExcelCompiler(filename=str(edited))
    calc = load_workbook(edited)[CALC]
    length_row = next(
        r for r in range(1, calc.max_row + 1) if str(calc.cell(r, 1).value).startswith("기간 길이")
    )
    cells = [f"{CALC}!{_addr(FIRST_PERIOD_COL + i, length_row)}" for i in range(3)]
    total = sum(float(xl.evaluate(c) or 0) for c in cells)
    assert total == pytest.approx(expected)


def _addr(col: int, row: int) -> str:
    from openpyxl.utils import get_column_letter

    return f"{get_column_letter(col)}{row}"


# V7 -------------------------------------------------------------------------

EXAMPLE = ENGINE_DIR / "examples" / "ip_collateral_example.yaml"


def test_v7_scores_ignored_in_direct_premium_warns() -> None:
    inp = load_input(EXAMPLE)
    assert not any("쓰지 않습니다" in w for w in evaluate(inp).warnings)
    data = inp.model_dump(mode="json")
    data["discount_rate"]["buildup"]["tech_risk_scores"] = [3] * 10
    result = evaluate(ValuationInput.model_validate(data))
    assert any("평가 점수" in w and "쓰지 않습니다" in w for w in result.warnings)


# V8 -------------------------------------------------------------------------


def test_v8_scenario_changing_scores_recomputes() -> None:
    data = load_input(EXAMPLE).model_dump(mode="json")
    buildup = data["discount_rate"]["buildup"]
    buildup.update(
        {"tech_risk_method": "scores", "tech_risk_scores": [3] * 10, "tech_risk_premium": None}
    )
    data["scenarios"] = [
        {
            "name": "위험 상향",
            "overrides": {"discount_rate": {"buildup": {"tech_risk_scores": [1] * 10}}},
        }
    ]
    result = evaluate(ValuationInput.model_validate(data))
    scenario = result.scenarios[0]
    assert scenario.tech_value != pytest.approx(result.tech_value)


# V9 -------------------------------------------------------------------------


def _transfer(conclusion: dict[str, Any]) -> dict[str, Any]:
    inp = load_input(ENGINE_DIR / "examples" / "tech_transfer_example.yaml")
    data = inp.model_dump(mode="json")
    data["conclusion"] = conclusion
    return data


def test_v9_negative_weights_rejected() -> None:
    data = _transfer(
        {"method": "weighted", "weights": {"기술요소법": -1, "로열티공제법": 2}, "rationale": "x"}
    )
    with pytest.raises(ValidationError, match="0 이상"):
        ValuationInput.model_validate(data)


def test_v9_external_weight_is_used() -> None:
    plain = evaluate(
        ValuationInput.model_validate(
            _transfer(
                {
                    "method": "weighted",
                    "weights": {"기술요소법": 1, "로열티공제법": 1},
                    "rationale": "x",
                }
            )
        )
    )
    assert plain.conclusion is not None
    data = _transfer(
        {
            "method": "weighted",
            "weights": {"기술요소법": 1, "로열티공제법": 1},
            "external": [{"method": "거래사례비교법", "value": 0.0, "weight": 2}],
            "rationale": "x",
        }
    )
    result = evaluate(ValuationInput.model_validate(data))
    assert result.conclusion is not None
    assert result.conclusion.value == pytest.approx(plain.conclusion.value / 2)


# V10 ------------------------------------------------------------------------


def test_v10_computed_life_is_capped() -> None:
    inp = make_input(
        {
            "economic_life": {
                "method": "tct_model1",
                "years": None,
                "tct": {"q1": 30, "median": 40, "q3": 45},
                "factor_scores": [2] * 10,
            }
        }
    )
    with pytest.raises(ValueError, match="50"):
        evaluate(inp)


# V11 ------------------------------------------------------------------------


def test_v11_partial_period_tax_uses_annual_brackets() -> None:
    tax = TaxSchedule("progressive", None, ((0.0, 200.0, 0.1), (200.0, None, 0.2)), 1.1)
    # 연 300 → 세금 (20 + 20) × 1.1 = 44, 반년이면 22. 반년치 150에 바로 매기면 16.5로 낮아진다
    assert tax.period_tax(150, 0.5) == pytest.approx(22.0)
    assert tax.tax(150) == pytest.approx(16.5)
    assert tax.period_tax(300, 1.0) == pytest.approx(tax.tax(300))
    assert tax.period_tax(100, 0) == 0.0


# V12 ------------------------------------------------------------------------


def test_v12_recovery_discounted_at_period_end_under_mid_year() -> None:
    inp = make_input({"discounting": {"convention": "mid_year"}, "operating": {"capex_ratio": 0.1}})
    result = evaluate(inp)
    last = result.table[-1]
    recovery = last.investment_recovery
    assert recovery > 0
    expected = (last.fcf_period - recovery) * last.discount_factor + recovery * 1.2**-3
    assert last.business_pv == pytest.approx(expected)


# V13 ------------------------------------------------------------------------


def test_v13_implausible_inputs_warn_or_fail() -> None:
    growth = evaluate(
        make_input({"revenue": {"method": "growth", "values": [], "growth_rates": [50, 0.1, 0.1]}})
    )
    assert any("100%" in w for w in growth.warnings)
    loss = evaluate(make_input({"operating": {"cogs_ratio": 1.2, "sga_ratio": 0.3}}))
    assert any("영업손실" in w for w in loss.warnings)
    with pytest.raises(ValidationError, match="배수"):
        make_input({"sensitivity": {"revenue_multipliers": [-1, 1]}})
    far = evaluate(make_input({"meta": {"first_projection_year": 2040}}))
    assert any("년 뒤" in w for w in far.warnings)
