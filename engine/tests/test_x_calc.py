"""Phase X 계산 점검: 법적 상한 반올림, 시나리오 덮어쓰기, 금액 자릿수, 기중 할인 설명."""

from __future__ import annotations

import random
from pathlib import Path
from typing import Any

import pytest
from openpyxl import load_workbook
from pycel import ExcelCompiler

from tve_engine import ValuationResult, evaluate, evaluate_full
from tve_engine.cli import main
from tve_engine.models import ValuationInput
from tve_engine.money import format_money, money_tolerance
from tve_engine.xlsx import SUMMARY, export_xlsx

from .conftest import make_input

LONG = {"values": [1000.0] * 12}


def _life(**life: Any) -> ValuationInput:
    return make_input({"economic_life": life, "revenue": LONG, "sensitivity": {}})


def _lengths(result: ValuationResult) -> list[float]:
    return [row.period.length for row in result.table]


def _life_points(result: ValuationResult) -> dict[float, Any]:
    assert result.sensitivity is not None
    table = next(t for t in result.sensitivity.one_way if t.parameter == "economic_life")
    return {p.shift: p for p in table.points}


# calc-2, 추가 항목 1: 법적 상한과 반올림 -----------------------------------------


@pytest.mark.parametrize(
    "life",
    [
        {"years": 7, "legal_remaining_years": 4.5},
        {"years": 4.5, "legal_remaining_years": 4.5},
        {"years": 4.6, "legal_remaining_years": 4.7},
        {"years": 7, "legal_remaining_years": 2.5, "term_extension_years": 2},
        {"years": 4.6, "legal_remaining_years": 2.7, "term_extension_years": 2},
        {
            "years": 3.6,
            "legal_remaining_years": 2.7,
            "term_extension_years": 2,
            "commercialization_lead_years": 1,
        },
        {"years": 4.6, "legal_remaining_years": 4.7, "commercialization_lead_years": 2},
    ],
)
def test_zero_shift_equals_headline_and_life_stays_within_legal_limit(life: dict[str, Any]) -> None:
    result = evaluate(_life(**life))
    assert _life_points(result)[0.0].tech_value == pytest.approx(result.tech_value, rel=1e-12)
    lead = life.get("commercialization_lead_years", 0)
    limit = life["legal_remaining_years"]
    limit += life.get("term_extension_years", lead)
    assert sum(_lengths(result)) <= limit + 1e-9
    assert result.economic_life.rounding == "prorate"
    assert any("비례 배분" in w for w in result.warnings)


def test_zero_shift_equals_headline_for_many_lives() -> None:
    rng = random.Random(20261223)
    for _ in range(300):
        life: dict[str, Any] = {
            "years": round(rng.uniform(1, 9), 1),
            "legal_remaining_years": round(rng.uniform(1, 9), 1),
        }
        if rng.random() < 0.5:
            life["term_extension_years"] = round(rng.uniform(0, 1.5), 1)
        result = evaluate(_life(**life))
        assert _life_points(result)[0.0].tech_value == pytest.approx(result.tech_value), life
        limit = life["legal_remaining_years"] + life.get("term_extension_years", 0)
        assert sum(_lengths(result)) <= limit + 1e-9, life


def test_rounding_within_the_legal_limit_is_unchanged() -> None:
    # 반올림해도 상한 안이면 가이드대로 반올림하고, 수명이 상한과 같다는 경고는 내지 않는다
    for years, legal, n in ((4.6, 5.0, 5), (4.4, 4.5, 4), (6.0, 6.0, 6)):
        result = evaluate(_life(years=years, legal_remaining_years=legal))
        assert _lengths(result) == [1.0] * n
        assert result.economic_life.rounding == "round"
        assert not [w for w in result.warnings if "법적" in w]
    # 가이드 5단계: 준비기간 + 수명은 잔존기간을 넘어도 경고만 한다
    lead = evaluate(_life(years=4.6, legal_remaining_years=5.0, commercialization_lead_years=2))
    assert _lengths(lead) == [1.0] * 7


# calc-8 --------------------------------------------------------------------------


def test_life_sensitivity_reports_the_applied_life() -> None:
    result = evaluate(_life(years=9, legal_remaining_years=6))
    points = _life_points(result)
    assert points[1.0].parameter_value == 6.0
    assert points[1.0].tech_value == pytest.approx(result.tech_value)
    assert points[-1.0].parameter_value == 5.0
    # 상한이 없으면 전과 같다. 추정값이 모자라 계산할 수 없는 행은 늘린 수명을 그대로 적는다
    free = evaluate(make_input({"sensitivity": {}}))
    assert _life_points(free)[1.0].parameter_value == 4.0
    assert _life_points(free)[1.0].tech_value is None


# calc-3, 추가 항목 2 -------------------------------------------------------------

PARTS = {"value": None, "max_intangible_ratio": 0.8, "avg_tech_asset_ratio": 0.5}
SCORES = {"value": None, "technical_scores": [3] * 10, "business_scores": [3] * 10}


@pytest.mark.parametrize(
    ("base", "patch", "expected"),
    [
        ({"industry_factor": PARTS}, {"industry_factor": {"value": 0.35}}, 0.35 * 0.8 * 0.6),
        (
            {"industry_factor": PARTS},
            {
                "industry_factor": {
                    "value": 0.35,
                    "max_intangible_ratio": None,
                    "avg_tech_asset_ratio": None,
                }
            },
            0.35 * 0.8 * 0.6,
        ),
        (
            {},
            {"industry_factor": {"max_intangible_ratio": 0.8, "avg_tech_asset_ratio": 0.5}},
            0.4 * 0.8 * 0.6,
        ),
        ({"industry_factor": PARTS}, {"industry_factor": {"avg_tech_asset_ratio": 0.0}}, 0.0),
        ({"tech_strength": SCORES}, {"tech_strength": {"value": 0.5}}, 0.5 * 0.8 * 0.5),
        (
            {},
            {"tech_strength": {"technical_scores": [4] * 10, "business_scores": [4] * 10}},
            0.5 * 0.8 * 0.8,
        ),
    ],
)
def test_scenario_may_use_the_other_way_of_input(
    base: dict[str, Any], patch: dict[str, Any], expected: float
) -> None:
    inp = make_input(
        {
            "contribution": base,
            "scenarios": [{"name": "보수", "overrides": {"contribution": patch}}],
        }
    )
    result = evaluate(inp)
    assert result.scenarios[0].contribution == pytest.approx(expected)


def test_scenario_with_both_ways_is_still_refused() -> None:
    both = {"value": 0.3, "max_intangible_ratio": 0.8, "avg_tech_asset_ratio": 0.5}
    inp = make_input(
        {"scenarios": [{"name": "둘 다", "overrides": {"contribution": {"industry_factor": both}}}]}
    )
    with pytest.raises(ValueError, match="한 가지 방식만"):
        evaluate(inp)


# calc-4 --------------------------------------------------------------------------

LEAD = {
    "economic_life": {"years": 3, "commercialization_lead_years": 2},
    "revenue": {"values": [0, 0, 1000, 1000, 1000]},
}


def test_xlsx_summary_life_leaves_out_lead_years(tmp_path: Path) -> None:
    path = export_xlsx(evaluate_full(make_input(LEAD)), tmp_path / "lead.xlsx")
    ws = load_workbook(path)[SUMMARY]
    row = next(r for r in range(1, 40) if ws.cell(r, 1).value == "경제적 수명")
    assert ExcelCompiler(filename=str(path)).evaluate(f"'{SUMMARY}'!B{row}") == pytest.approx(3)


def test_cli_summary_life_leaves_out_lead_years(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "lead.json"
    path.write_text(make_input(LEAD).model_dump_json(), encoding="utf-8")
    assert main(["run", str(path)]) == 0
    line = next(x for x in capsys.readouterr().out.splitlines() if "경제적 수명" in x)
    assert "3.00년" in line and "적용" not in line and "사업화 준비기간 2년 별도" in line


# calc-6 --------------------------------------------------------------------------


def test_money_format_follows_the_unit() -> None:
    assert format_money(4.917337958, "억원") == "4.917"
    assert [format_money(1234.56, u) for u in ("원", "천원", "백만원")] == ["1,234.6"] * 3
    assert money_tolerance("억원") == pytest.approx(0.0005)
    assert money_tolerance("백만원") == pytest.approx(0.05)


def _eok(**extra: Any) -> ValuationInput:
    return make_input(
        {
            "meta": {"currency_unit": "억원", "purpose": "in_kind_contribution"},
            "revenue": {"base_year_revenue": 10, "values": [10, 10, 10]},
            **extra,
        }
    )


def test_engine_messages_show_the_difference_in_eok() -> None:
    value = evaluate(_eok()).tech_value
    result = evaluate(
        _eok(
            in_kind={"route": "new_shares", "contribution_amount": value + 0.02},
            conclusion={
                "method": "selected",
                "selected": "기술요소법",
                "rationale": "가상",
                "external": [{"method": "외부 감정", "value": value * 3, "rationale": "가상"}],
            },
            market={
                "rationale": "가상",
                "comparables": [
                    {"name": "가", "price": 1.2345, "source": "가상"},
                    {"name": "나", "price": 9.8765, "source": "가상"},
                ],
            },
        )
    )
    assert result.in_kind is not None
    over = next(c.message for c in result.in_kind.checks if c.code == "IK_OVER_VALUE")
    assert f"{value + 0.02:.3f}억원" in over and f"{value:.3f}억원" in over
    text = "\n".join(result.warnings)
    assert "(최소 1.234, 최대 9.877)" in text or "(최소 1.235, 최대 9.877)" in text
    assert f"(최소 {value:.3f}, " in text
    assert any("거래금액 1.234" in (s.formula or "") for s in result.trace)


@pytest.mark.parametrize(("unit", "fmt"), [("억원", "#,##0.000"), ("백만원", "#,##0.00")])
def test_xlsx_money_format_follows_the_unit(unit: str, fmt: str, tmp_path: Path) -> None:
    inp = make_input({"meta": {"currency_unit": unit}, "sensitivity": {}})
    wb = load_workbook(export_xlsx(evaluate_full(inp), tmp_path / "unit.xlsx"))
    formats = {c.number_format for ws in wb for row in ws.iter_rows() for c in row}
    assert {f for f in formats if f.startswith("#,##0.")} == {fmt}


# calc-9 --------------------------------------------------------------------------


def test_trace_explains_year_end_recovery_under_mid_year_discounting() -> None:
    result = evaluate(
        make_input({"discounting": {"convention": "mid_year"}, "operating": {"capex_ratio": 0.1}})
    )
    last = result.table[-1]
    pv = {s.key: s for s in result.trace}
    formula = pv[f"tech_pv[{last.period.year}]"].formula or ""
    assert "투자액 회수" in formula and "^3" in formula
    k, r = result.contribution.value, result.discount_rate.rate
    recovery = last.investment_recovery * k
    assert (last.tech_fcf - recovery) * last.discount_factor + recovery / (1 + r) ** 3 == (
        pytest.approx(last.tech_pv)
    )
    first = pv[f"tech_pv[{result.table[0].period.year}]"]
    assert first.formula == "기술 현금흐름 × 할인계수"
    assert "투자액 회수" in (pv["value.tech"].formula or "")
    note = next(a for a in result.assumptions if a.id == "discount.mid_year")
    assert "투자액 회수" in note.description
    # 기말 할인은 시점이 같으므로 전과 같다
    plain = evaluate(make_input({"operating": {"capex_ratio": 0.1}}))
    assert all("투자액 회수 ×" not in (s.formula or "") for s in plain.trace)
