"""Phase R: 보고서 서술이 실제 결론 방식·계산 방식과 맞는지."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from tve_engine import ValuationInput, evaluate
from tve_engine.io import read_document

from tve_core.reports.builder import build_report
from tve_core.reports.placeholders import Resolver, conclusion_text
from tve_core.reports.spec import ReportSpec

EXAMPLES = Path(__file__).parents[2] / "engine" / "examples"

MARKET = {
    "rationale": "같은 업종 특허 양도",
    "adjustment": "add",
    "comparables": [
        {
            "name": "A대 특허",
            "price": 400,
            "year": 2025,
            "source": "NTB",
            "adjustments": [{"factor": "기술성", "ratio": 1.1, "rationale": "성능"}],
        },
        {
            "name": "B사 실시권",
            "price": 500,
            "year": 2026,
            "source": "NTB",
            "adjustments": [{"factor": "시장성", "ratio": 0.8, "rationale": "시장 작음"}],
        },
    ],
}
COST = {
    "method": "replacement",
    "rationale": "참고",
    "items": [{"name": "개발비", "amount": 300, "source": "결산"}],
}


def _doc(purpose: str = "tech_transfer", **blocks: Any) -> dict[str, Any]:
    d = copy.deepcopy(read_document(EXAMPLES / f"{purpose}_example.yaml"))
    d.pop("conclusion", None)
    d.update(copy.deepcopy(blocks))
    return d


def _report(doc: dict[str, Any], purpose: str = "tech_transfer") -> tuple[Any, dict[str, Any]]:
    inp = ValuationInput.model_validate(doc)
    result = evaluate(inp)
    spec = ReportSpec.builtin(purpose)
    draft = build_report(spec, inp, result)
    meta = {"institution_name": "기관", "in_kind_qualification": "자격", "in_kind_basis": "근거"}
    meta["in_kind_basis_text"] = "근거"
    resolver = Resolver(inp, result, spec.clauses, spec.validity, extra_meta=meta)
    wanted = ("overview", "cost", "market_approach", "sensitivity")
    texts = {
        s.id: [resolver.resolve(x.text) for x in s.sentences if x.origin == "template"]
        for s in draft.sections
        if s.id in wanted
    }
    return draft, {"result": result, "texts": texts, "unit": inp.meta.currency_unit.value}


def test_overview_follows_weighted_conclusion() -> None:
    doc = _doc(
        market=MARKET,
        conclusion={
            "method": "weighted",
            "weights": {"기술요소법": 1, "시장접근법": 1},
            "rationale": "두 방법을 같은 비중으로",
        },
    )
    _, ctx = _report(doc)
    overview = " ".join(ctx["texts"]["overview"])
    assert "주된 평가 방법은 로열티공제법" not in overview
    assert "시장접근법(거래사례비교법)" in overview  # 적용한 방법이 모두 나열된다
    assert "기술요소법 50.00%, 시장접근법 50.00%의 가중치로 평균한" in overview
    assert "로열티공제법 0" not in overview  # 가중치 0인 방법은 적지 않는다


def test_conclusion_text_selected_manual_and_none() -> None:
    selected = _doc(
        conclusion={"method": "selected", "selected": "로열티공제법", "rationale": "주"}
    )
    r = evaluate(ValuationInput.model_validate(selected))
    text = conclusion_text(r, "백만원")
    assert text.startswith("방법별 결과를 검토하여 로열티공제법에 의한")
    assert "최종 평가액으로 채택하였다" in text

    manual = _doc(conclusion={"method": "manual", "value": 300, "rationale": "범위 검토"})
    r = evaluate(ValuationInput.model_validate(manual))
    assert "평가자가 최종 평가액을 300.0백만원으로 정하였다" in conclusion_text(r, "백만원")

    # 결론이 없고 방법이 여럿이면 기술요소법 값을 쓴다는 사실을 밝힌다
    r = evaluate(ValuationInput.model_validate(_doc()))
    assert r.royalty is not None and r.conclusion is None
    assert "결론)을 따로 정하지 않아 기술요소법에 의한" in conclusion_text(r, "백만원")


def test_single_method_overview_ip_collateral() -> None:
    _, ctx = _report(_doc("ip_collateral"), "ip_collateral")
    r = ctx["result"]
    if r.conclusion is None and r.royalty is None and r.cost is None:
        assert any("평가 결과 대상 기술의 가치는" in t for t in ctx["texts"]["overview"])
    assert all("{{" not in t for t in ctx["texts"]["overview"])


def test_in_kind_overview_mentions_methods_and_coverage() -> None:
    _, ctx = _report(_doc("in_kind"), "in_kind_contribution")
    overview = " ".join(ctx["texts"]["overview"])
    assert "평가 방법은" in overview
    assert "이는 출자 가액의" in overview


def test_income_title_has_no_fixed_comparison_label() -> None:
    draft, _ = _report(_doc())
    titles = [s.title for s in draft.sections]
    assert "가치 산정 — 기술요소법" in titles
    assert all("(비교)" not in t for t in titles)


def test_cost_text_skips_zero_items_and_states_order() -> None:
    _, ctx = _report(_doc(cost=COST))
    text = ctx["texts"]["cost"][0]
    assert "기회비용" not in text
    assert "진부화" not in text.split("원가접근법에 의한")[0]
    assert "그대로 적용한 결과" in text

    cost = dict(
        COST,
        obsolescence_order="sequential",
        functional_obsolescence={"rate": 0.2, "rationale": "대체기술"},
        economic_obsolescence={"elapsed_years": 2, "useful_life_years": 10, "rationale": "경과"},
    )
    _, ctx = _report(_doc(cost=cost))
    text = ctx["texts"]["cost"][0]
    assert "기능적 진부화 60.0백만원과 경제적 진부화 48.0백만원을 차감한" in text
    assert "경제적 진부화는 기능적 진부화를 뺀 금액에 적용" in text


def test_market_text_and_table_state_adjustment_mode() -> None:
    draft, ctx = _report(_doc(market=MARKET))
    assert "증감률(조정 비율 − 1)을 합하여" in ctx["texts"]["market_approach"][0]
    table = next(t for s in draft.sections for t in s.tables if t.id == "market")
    assert "조정 배수" in table.columns

    plain = dict(MARKET, adjustment="multiply")
    draft, ctx = _report(_doc(market=plain))
    assert "조정 비율을 곱하여" in ctx["texts"]["market_approach"][0]
    table = next(t for s in draft.sections for t in s.tables if t.id == "market")
    assert "조정 비율" in table.columns


def test_tech_transfer_sensitivity_without_royalty() -> None:
    doc = _doc()
    doc.pop("royalty")
    draft, ctx = _report(doc)  # 로열티공제법이 없어도 보고서가 만들어진다
    sens = next(s for s in draft.sections if s.id == "sensitivity")
    ids = [t.id for t in sens.tables]
    assert "royalty_sensitivity" not in ids
    assert "scenarios" in ids
    assert "로열티공제법" not in " ".join(ctx["texts"]["sensitivity"])
