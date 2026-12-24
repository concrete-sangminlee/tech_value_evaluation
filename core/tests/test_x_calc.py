"""Phase X 계산 점검: 수명 가중치, 보고서 수명 문장, 금액 자릿수, 표 설명, 보수성 경고."""

from __future__ import annotations

import copy
import re
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tve_engine import ValuationInput, ValuationResult, evaluate
from tve_engine.io import read_document

from tve_core.benchmark import Benchmark, compare
from tve_core.reports import tables
from tve_core.reports.builder import build_report
from tve_core.reports.placeholders import Resolver
from tve_core.reports.qa import check_report
from tve_core.reports.spec import ReportSpec
from tve_core.service import ProjectService
from tve_core.web import forms
from tve_core.web.form_spec import LIFE_SHEET

from .html_util import visible
from .test_inputs import _new_project, client  # noqa: F401
from .test_v_input_safety import _form_body
from .test_workbench import service  # noqa: F401

EXAMPLES = Path(__file__).parents[2] / "engine" / "examples"
TABLE_17 = [float(i.weight) for i in LIFE_SHEET.items]
SCORES = [5, 2, 4, 3, 3, 5, 4, 2, 3, 5]


def _merge(d: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    for k, v in patch.items():
        d[k] = _merge(d[k], v) if isinstance(v, dict) and isinstance(d.get(k), dict) else v
    return d


def _run(
    patch: dict[str, Any] | None = None, purpose: str = "ip_collateral"
) -> tuple[ValuationInput, ValuationResult]:
    d = _merge(copy.deepcopy(read_document(EXAMPLES / f"{purpose}_example.yaml")), patch or {})
    inp = ValuationInput.model_validate(d)
    return inp, evaluate(inp)


def _direct(years: float, n: int = 12, **life: Any) -> dict[str, Any]:
    return {
        "economic_life": {"method": "direct", "years": years, "final_years": None, **life},
        "revenue": {
            "method": "explicit",
            "values": [100.0] * n,
            "growth_rates": [],
            "market_size": [],
            "market_share": [],
        },
        "operating": {
            "cogs_ratio": 0.5,
            "sga_ratio": 0.2,
            "depreciation_ratio": 0.05,
            "capex_ratio": 0.08,
            "nwc_ratio": 0.1,
        },
        "sensitivity": {},
        "scenarios": [],
    }


# calc-1: 표 17 가중치 -------------------------------------------------------------


def _scored_project(
    client: TestClient,  # noqa: F811
    service: ProjectService,  # noqa: F811
    weights: list[float],
) -> tuple[Any, str]:
    kim = service.get_user("kim")
    pid = _new_project(client, "ip_collateral")
    d = copy.deepcopy(read_document(EXAMPLES / "ip_collateral_example.yaml"))
    d["economic_life"] = {
        "method": "tct_adjusted",
        "tct": {"q1": 3, "median": 6, "q3": 12},
        "factor_scores": SCORES,
        "factor_weights": weights,
    }
    service.set_input(kim, pid, d)
    return kim, pid


def _save_life(
    client: TestClient,  # noqa: F811
    pid: str,
    changes: dict[str, list[str]] | None = None,
) -> None:
    body = {**_form_body(client, pid, "life"), **(changes or {})}
    assert client.post(f"/projects/{pid}/inputs/life", data=body).status_code == 303


def _life(service: ProjectService, kim: Any, pid: str) -> dict[str, Any]:  # noqa: F811
    life: dict[str, Any] = service.input_draft(kim, pid)[0]["economic_life"]
    return life


def test_table_17_weights_survive_an_unchanged_save(
    client: TestClient,  # noqa: F811
    service: ProjectService,  # noqa: F811
) -> None:
    kim, pid = _scored_project(client, service, TABLE_17)
    assert "모든 항목을 같은 비중" not in visible(client.get(f"/projects/{pid}/inputs").text)
    _save_life(client, pid)
    assert _life(service, kim, pid)["factor_weights"] == TABLE_17


def test_new_scores_store_the_weights_on_the_screen(
    client: TestClient,  # noqa: F811
    service: ProjectService,  # noqa: F811
) -> None:
    kim = service.get_user("kim")
    pid = _new_project(client, "ip_collateral")
    _save_life(client, pid)  # 점수가 없으면 가중치도 저장하지 않는다
    assert not _life(service, kim, pid).get("factor_weights")
    scores = {f"sheet.life.{i}": [str(s)] for i, s in enumerate(SCORES)}
    body = _form_body(client, pid, "life")
    shown = [float(body[f"weight.life.{i}"][0]) for i in range(10)]
    assert shown == TABLE_17
    _save_life(client, pid, scores)
    assert _life(service, kim, pid)["factor_weights"] == shown


def test_stored_empty_weights_show_the_equal_weights_in_use(
    client: TestClient,  # noqa: F811
    service: ProjectService,  # noqa: F811
) -> None:
    kim, pid = _scored_project(client, service, [])
    before = _life(service, kim, pid)
    page = client.get(f"/projects/{pid}/inputs").text
    body = _form_body(client, pid, "life")
    assert [body[f"weight.life.{i}"] for i in range(10)] == [["1"]] * 10
    assert "모든 항목을 같은 비중으로 계산합니다" in visible(page)
    assert ", ".join(f"{w:g}" for w in TABLE_17) in visible(page)
    # 그대로 저장하면 입력도 결과도 바뀌지 않는다
    _save_life(client, pid)
    assert _life(service, kim, pid)["factor_weights"] == before["factor_weights"] == []
    # 평가자가 표 17의 값으로 바꾸면 그대로 저장하고 안내를 거둔다
    _save_life(client, pid, {f"weight.life.{i}": [f"{w:g}"] for i, w in enumerate(TABLE_17)})
    assert _life(service, kim, pid)["factor_weights"] == TABLE_17
    assert "모든 항목을 같은 비중" not in visible(client.get(f"/projects/{pid}/inputs").text)


def test_weights_view_without_scores() -> None:
    assert forms.sheet_weights(LIFE_SHEET, {"economic_life": {"factor_weights": []}}) == TABLE_17
    assert forms.equal_weights_note(LIFE_SHEET, {}) is None


# calc-3: 화면의 시나리오 산업기술요소 ---------------------------------------------


def test_scenario_industry_column_works_with_component_ratios(
    client: TestClient,  # noqa: F811
    service: ProjectService,  # noqa: F811
) -> None:
    kim = service.get_user("kim")
    pid = _new_project(client, "ip_collateral")
    doc = copy.deepcopy(read_document(EXAMPLES / "ip_collateral_example.yaml"))
    assert doc["contribution"]["industry_factor"].get("max_intangible_ratio") is not None
    doc["scenarios"] = []
    service.set_input(kim, pid, doc)
    body = _form_body(client, pid, "analysis")
    body |= {"sc.0.name": ["보수"], "sc.0.industry": ["35"]}
    assert client.post(f"/projects/{pid}/inputs/analysis", data=body).status_code == 303
    draft, errors = service.input_draft(kim, pid)
    assert errors == []
    result = evaluate(ValuationInput.model_validate(draft))
    c = result.contribution
    assert result.scenarios[0].contribution == pytest.approx(
        c.value / c.industry_factor * 0.35, rel=1e-9
    )


# calc-4: 사업화 준비기간 ----------------------------------------------------------


@pytest.mark.parametrize(
    ("life", "text"),
    [
        ({"years": 7, "commercialization_lead_years": 2}, "7년(사업화 준비기간 2년 별도)"),
        (
            {"years": 6.8, "commercialization_lead_years": 2},
            "7년(산정 6.80년, 사업화 준비기간 2년 별도)",
        ),
        (
            {"years": 6.5, "commercialization_lead_years": 2, "rounding": "prorate"},
            "6.50년(사업화 준비기간 2년 별도)",
        ),
        ({"years": 6.8}, "7년(산정 6.80년)"),
        ({"years": 7}, "7년"),
    ],
)
def test_life_text_leaves_out_lead_years(life: dict[str, Any], text: str) -> None:
    inp, result = _run(_direct(**life))
    assert Resolver(inp, result).resolve("{{v:economic_life}}") == text


def test_royalty_text_names_lead_years_apart() -> None:
    patch = _direct(5, commercialization_lead_years=2)
    inp, result = _run(patch, "tech_transfer")
    text = Resolver(inp, result).resolve("{{v:royalty_value_text}}")
    assert "경제적 수명 5년(사업화 준비기간 2년 별도) 동안" in text


# calc-5: 이름에 연도가 든 거래사례 -------------------------------------------------


def test_royalty_table_keeps_deals_named_with_a_year() -> None:
    names = ["2023년 A대→B사 실시권", "C연→D사 실시권", "2021년 E→F"]
    base = {
        "method": "comparable",
        "comparables": [{"name": n, "rate": 0.03 + i / 100} for i, n in enumerate(names)],
        "industry": None,
    }
    inp, result = _run({"royalty": {"base_rate": base}}, "tech_transfer")
    labels = [r[0] for r in tables.royalty_rate_table(inp, result).rows]
    assert [x for x in labels if x.startswith("거래사례: ")] == [f"거래사례: {n}" for n in names]
    assert not [x for x in labels if re.match(r"\d{4}년 ", x)]  # 연도별 행은 현금흐름 표에 있다


# calc-6: 억원 자릿수 --------------------------------------------------------------


def _eok() -> tuple[ValuationInput, ValuationResult]:
    patch = _direct(5)
    patch["meta"] = {"currency_unit": "억원"}
    patch["revenue"]["base_year_revenue"] = 100.0
    return _run(patch)


def test_eok_report_shows_three_decimals_and_qa_follows() -> None:
    inp, result = _eok()
    value = f"{result.tech_value:,.3f}"
    assert Resolver(inp, result).resolve("{{v:tech_value}}") == f"{value}억원"
    spec = ReportSpec.builtin("ip_collateral")
    draft = build_report(spec, inp, result)
    cash = next(t for s in draft.sections for t in s.tables if t.id == "cashflow")
    assert cash.rows[-1][-1] == value
    assert "TABLE_MISMATCH" not in check_report(draft, spec, inp, result).codes()
    # 표시 자릿수보다 큰 차이는 잡는다 (0.01억원 = 100만원. 전에는 500만원까지 넘어갔다)
    good = cash.rows[-1][-1]
    cash.rows[-1][-1] = f"{result.tech_value + 0.01:,.3f}"
    assert "TABLE_MISMATCH" in check_report(draft, spec, inp, result).codes()
    # 자릿수를 바꾸기 전에 만든 초안(소수 첫째 자리)은 전처럼 통과한다
    cash.rows[-1] = [cash.rows[-1][0]] + [f"{float(c):.1f}" for c in [*cash.rows[-1][1:-1], good]]
    assert "TABLE_MISMATCH" not in check_report(draft, spec, inp, result).codes()


def test_other_units_keep_one_decimal() -> None:
    inp, result = _run()
    unit = inp.meta.currency_unit.value
    text = Resolver(inp, result).resolve("{{v:tech_value}}")
    assert text == f"{result.tech_value:,.1f}{unit}"


def test_benchmark_tolerance_follows_the_unit() -> None:
    _, result = _eok()
    small = result.model_copy(update={"tech_value": 4.94})
    row = compare(Benchmark(values={"tech_value": 4.9}), small).rows[0]
    assert not row.match  # 0.04억원 = 400만원, 0.8%
    assert compare(Benchmark(values={"tech_value": 4.94}), small).rows[0].match
    _, mil = _run()
    mil = mil.model_copy(update={"tech_value": 4.94})
    assert compare(Benchmark(values={"tech_value": 4.9}), mil).rows[0].match


def test_preview_uses_the_same_decimals(
    client: TestClient,  # noqa: F811
    service: ProjectService,  # noqa: F811
) -> None:
    pid = _new_project(client, "ip_collateral")
    inp, result = _eok()
    service.set_input(service.get_user("kim"), pid, inp.model_dump(mode="json"))
    page = visible(client.get(f"/projects/{pid}/inputs").text)
    assert f"{result.tech_value:,.3f}" in page


# calc-7, 8, 9: 표 설명 -------------------------------------------------------------


def test_unavailable_note_names_missing_yearly_inputs() -> None:
    inp, result = _run(_direct(5, n=5))
    table = tables.sensitivity_one_way(inp, result)
    assert ["경제적 수명", "+1년", "계산 불가"] in table.rows
    assert "늘어난 연도의 추정값이 입력되지 않아" in (table.note or "")


def test_capped_life_shift_is_explained() -> None:
    inp, result = _run(_direct(9, legal_remaining_years=6))
    note = tables.sensitivity_one_way(inp, result).note or ""
    assert "경제적 수명 +1년은 법적 잔존기간으로 제한되어 6.00년으로 계산한 값이다." in note
    inp, result = _run(_direct(5, legal_remaining_years=6))
    assert "법적 잔존기간" not in (tables.sensitivity_one_way(inp, result).note or "")


@pytest.mark.parametrize("convention", ["mid_year", "end_of_year"])
def test_cashflow_note_explains_year_end_recovery(convention: str) -> None:
    patch = _direct(5)
    patch["discounting"] = {"convention": convention}
    inp, result = _run(patch)
    assert result.table[-1].investment_recovery
    note = tables.cashflow_table(inp, result).note or ""
    assert ("투자액 회수는 기간 말 시점으로 할인" in note) == (convention == "mid_year")


# calc-10: 첫 해 매출 0 -------------------------------------------------------------


def _conservatism(patch: dict[str, Any]) -> list[str]:
    inp, result = _run(patch)
    spec = ReportSpec.builtin("ip_collateral")
    qa = check_report(build_report(spec, inp, result), spec, inp, result)
    return [i.message for i in qa.issues if i.code == "CONSERVATISM"]


@pytest.mark.parametrize("first", [[60.0], [0.0], [0.0, 0.0]])
def test_growth_warning_starts_from_the_first_year_with_revenue(first: list[float]) -> None:
    values = [*first, 200.0, 600.0, 1800.0, 5400.0, 16200.0]
    patch = _direct(len(values))
    patch["revenue"]["values"] = values
    found = [m for m in _conservatism(patch) if "성장률" in m]
    assert len(found) == 1
    assert ("200.0%" in found[0]) == (first[0] == 0)


def test_no_growth_warning_without_two_revenue_years() -> None:
    patch = _direct(3)
    patch["revenue"]["values"] = [0.0, 0.0, 500.0]
    assert not [m for m in _conservatism(patch) if "성장률" in m]


def test_share_warning_starts_from_the_first_positive_share() -> None:
    patch = _direct(4)
    patch["revenue"] |= {
        "method": "market_share",
        "values": [],
        "market_size": [1000.0] * 4,
        "market_share": [0.0, 0.01, 0.05, 0.2],
    }
    assert [m for m in _conservatism(patch) if "점유율" in m and "20.0배" in m]


# 저장된 결과 ----------------------------------------------------------------------


def test_result_stored_before_the_change_still_loads() -> None:
    inp, result = _run(_direct(9, legal_remaining_years=6))
    stored = result.model_dump(mode="json")
    life = next(t for t in stored["sensitivity"]["one_way"] if t["parameter"] == "economic_life")
    for p in life["points"]:  # 전에는 상한에 걸려도 늘린 수명을 적었다
        p["parameter_value"] = 6.0 + p["shift"]
    old = ValuationResult.model_validate(stored)
    assert tables.sensitivity_one_way(inp, old).rows == tables.sensitivity_one_way(inp, result).rows
