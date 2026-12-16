"""Phase P: 시장접근법(거래사례비교법)·유사기업 재무정보·유사 평가 후보."""

from __future__ import annotations

import copy
import math
from datetime import date
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from tve_engine import ValuationInput
from tve_engine.io import read_document

from tve_core.auth import Role
from tve_core.reports.placeholders import Resolver, methods_text
from tve_core.reports.spec import ReportSpec
from tve_core.service import ProjectService

from .html_util import visible
from .test_cost import _form_body
from .test_inputs import _new_project, _post, client  # noqa: F401
from .test_workbench import PASSWORD, service  # noqa: F401

EXAMPLES = Path(__file__).parents[2] / "engine" / "examples"
EXAMPLE = EXAMPLES / "tech_transfer_example.yaml"

MARKET_FORM = {
    "market": "on",
    "market.aggregation": "median",
    "market.rationale": "같은 세분류 업종의 특허 양도 사례",
    "mkt.0.name": "A대 특허 양도",
    "mkt.0.price": "400",
    "mkt.0.year": "2025",
    "mkt.0.time": "1.05",
    "mkt.0.f0": "1.1",
    "mkt.0.f1": "0.9",
    "mkt.0.adopted": "on",
    "mkt.0.source": "NTB",
    "mkt.0.basis": "성능 우위, 잔존 권리기간 짧음, 생산자물가지수",
    "mkt.1.name": "B사 실시권",
    "mkt.1.price": "500",
    "mkt.1.year": "2026",
    "mkt.1.f2": "0.8",
    "mkt.1.adopted": "on",
    "mkt.1.source": "NTB",
    "mkt.1.basis": "목표시장 작음",
    "mkt.2.name": "C 패키지",
    "mkt.2.price": "900",
    "mkt.2.basis": "설비 포함 패키지 거래",
}


def test_market_form_valuation_and_report(
    client: TestClient,  # noqa: F811
    service: ProjectService,  # noqa: F811
) -> None:
    kim = service.get_user("kim")
    pid = _new_project(client, "tech_transfer")
    service.set_input(kim, pid, read_document(EXAMPLE))
    page = client.get(f"/projects/{pid}/inputs").text
    assert "시장접근법을 함께 적용" in page and "<h3>거래사례</h3>" not in visible(page)
    assert "유사 평가에서 쓴 후보 보기" in page

    _post(client, pid, "market", MARKET_FORM)
    draft, errors = service.input_draft(kim, pid)
    assert errors == [], errors
    cases = draft["market"]["comparables"]
    assert cases[0] == {
        "name": "A대 특허 양도",
        "price": 400,
        "adopted": True,
        "source": "NTB",
        "year": 2025,
        "time_factor": 1.05,
        "time_basis": "성능 우위, 잔존 권리기간 짧음, 생산자물가지수",
        "adjustments": [
            {"factor": "기술성", "ratio": 1.1, "rationale": cases[0]["time_basis"]},
            {"factor": "권리성", "ratio": 0.9, "rationale": cases[0]["time_basis"]},
        ],
    }
    assert cases[2]["adopted"] is False and cases[2]["note"] == "설비 포함 패키지 거래"

    # 결론: 가중치 칸에 켠 방법(시장접근법)이 나오고, 채택 방법으로 고를 수 있다
    page = client.get(f"/projects/{pid}/inputs").text
    assert 'name="w.시장접근법"' in page and 'name="w.rNPV"' not in page
    _post(
        client,
        pid,
        "conclusion",
        {
            "conclusion.method": "selected",
            "conclusion.selected": "시장접근법",
            "conclusion.rationale": "활발한 거래 사례",
        },
    )
    service.confirm_parameters(kim, pid)
    r = service.run_valuation(kim, pid)
    assert r.market is not None
    adjusted = [400 * 1.05 * 1.1 * 0.9, 500 * 0.8]
    assert math.isclose(r.market.value, sum(adjusted) / 2)
    assert math.isclose(r.concluded_value, r.market.value)
    assert any("채택한 거래사례가 2건" in w for w in r.warnings)

    report, qa = service.build_report(kim, pid)
    sections = {s.id: s for s in report.sections}
    spec = ReportSpec.builtin("tech_transfer")
    inp = ValuationInput.model_validate(service.input_draft(kim, pid)[0])
    resolver = Resolver(inp, r, spec.clauses, spec.validity)
    text = resolver.resolve(sections["market_approach"].sentences[0].text)
    assert "거래사례 3건 중 2건을 채택하여 (1건은 비교 가능성이 낮아 제외)" in text
    assert "비교 가능성의 문제가 상존한다" in text
    table = sections["market_approach"].tables[0]
    assert table.rows[2][0] == "C 패키지 (불채택)"
    assert table.rows[-1][0] == "기술가치 (채택 2건 중앙값)"
    assert "peers" not in sections
    assert not [i for i in qa.issues if i.code == "MISSING_SECTION"]
    assert "시장접근법(거래사례비교법)" in methods_text(r)

    # 끄면 블록이 지워진다
    _post(client, pid, "market", {})
    draft, _ = service.input_draft(kim, pid)
    assert "market" not in draft


def test_market_form_round_trip_keeps_extra_factors(
    client: TestClient,  # noqa: F811
    service: ProjectService,  # noqa: F811
) -> None:
    kim = service.get_user("kim")
    pid = _new_project(client, "tech_transfer")
    data: dict[str, Any] = read_document(EXAMPLE)
    data["market"] = {
        "aggregation": "mean",
        "rationale": "기준",
        "comparables": [
            {
                "name": "A",
                "price": 400,
                "year": 2024,
                "time_factor": 1.05,
                "time_basis": "물가",
                "source": "NTB",
                "adjustments": [
                    {"factor": "기술성", "ratio": 1.1, "rationale": "물가"},
                    {"factor": "거래조건", "ratio": 1.25, "rationale": "통상실시권"},
                ],
            },
            {"name": "B", "price": 300, "adopted": False, "note": "비교 불가"},
        ],
    }
    service.set_input(kim, pid, data)
    before, errors = service.input_draft(kim, pid)
    assert errors == [], errors
    body = _form_body(client, pid, "market")
    assert client.post(f"/projects/{pid}/inputs/market", data=body).status_code == 303
    after, errors = service.input_draft(kim, pid)
    assert errors == [], errors
    a = ValuationInput.model_validate(before).market
    b = ValuationInput.model_validate(after).market
    assert a is not None and b is not None
    # 화면에 없는 비교 요소(거래조건)는 그대로 남는다 (순서만 뒤로)
    assert {x.factor: x.ratio for x in b.comparables[0].adjustments} == {
        "기술성": 1.1,
        "거래조건": 1.25,
    }
    assert b.aggregation == "mean" and b.comparables[1] == a.comparables[1]
    assert b.comparables[0].time_factor == 1.05 and b.comparables[0].year == 2024


PEER_FORM = {
    "operating.peers.weighting": "",
    "operating.peers.rationale": "동일 제품군 상장사",
    "peer.0.name": "갑",
    "peer.0.year": "2023",
    "peer.0.cogs": "60",
    "peer.0.sga": "20",
    "peer.0.source": "DART",
    "peer.1.name": "갑",
    "peer.1.year": "2024",
    "peer.1.cogs": "62",
    "peer.2.name": "을",
    "peer.2.year": "2024",
    "peer.2.cogs": "52",
    "peer.2.sga": "18",
    "peer.2.source": "DART",
    "peer.3.name": "병",
    "peer.3.year": "2024",
    "peer.3.cogs": "56",
    "peer.3.source": "DART",
    "peer.apply.cogs_ratio": "on",
}


def test_peers_form_applies_average(
    client: TestClient,  # noqa: F811
    service: ProjectService,  # noqa: F811
) -> None:
    kim = service.get_user("kim")
    pid = _new_project(client, "tech_transfer")
    service.set_input(kim, pid, read_document(EXAMPLE))
    _post(client, pid, "peers", PEER_FORM)
    draft, errors = service.input_draft(kim, pid)
    assert errors == [], errors
    peers = draft["operating"]["peers"]
    assert peers["apply"] == ["cogs_ratio"]
    assert peers["weighting"] == "recent"  # 고르지 않으면 기관 기본값
    assert [c["name"] for c in peers["companies"]] == ["갑", "을", "병"]
    assert peers["companies"][0]["years"][1] == {"year": 2024, "cogs_ratio": 0.62}
    assert "cogs_ratio" not in draft["operating"]  # 유사기업 평균으로 대신한다

    # 비용·투자 섹션을 다시 저장해도 적용한 비율은 비운 채로 남는다
    body = _form_body(client, pid, "operating")
    assert client.post(f"/projects/{pid}/inputs/operating", data=body).status_code == 303
    draft, errors = service.input_draft(kim, pid)
    assert errors == [], errors
    assert "cogs_ratio" not in draft["operating"] and draft["operating"]["peers"]

    service.confirm_parameters(kim, pid)
    r = service.run_valuation(kim, pid)
    assert r.peers is not None
    cogs = next(a for a in r.peers.averages if a.key == "cogs_ratio")
    # 2023 0.60, 2024 (0.62+0.52+0.56)/3 → (0.60×1 + 0.5667×2)/3
    assert math.isclose(cogs.value, (0.60 + (0.62 + 0.52 + 0.56) / 3 * 2) / 3)
    assert cogs.applied and cogs.companies == 3

    report, _ = service.build_report(kim, pid)
    sections = {s.id: s for s in report.sections}
    table = sections["peers"].tables[0]
    assert table.rows[0][:2] == ["갑", "2023"]
    assert table.rows[-1][2].endswith("(적용)")
    spec = ReportSpec.builtin("tech_transfer")
    inp = ValuationInput.model_validate(service.input_draft(kim, pid)[0])
    text = Resolver(inp, r, spec.clauses, spec.validity).resolve(
        sections["peers"].sentences[0].text
    )
    assert "유사기업 3개사(갑, 을, 병)" in text and "(적용)" in text

    # 표를 비우면 유사기업 자료가 지워진다 (매출원가율은 다시 넣어야 한다)
    _post(client, pid, "peers", {})
    draft, errors = service.input_draft(kim, pid)
    assert "peers" not in draft["operating"]
    assert any("cogs_ratio" in e for e in errors)


def _project(svc: ProjectService, user: Any, name: str, ipc: str, extra: dict[str, Any]) -> str:
    data = copy.deepcopy(read_document(EXAMPLES / "ip_collateral_example.yaml"))
    data["meta"]["name"] = name
    data["economic_life"]["tct"]["ipc"] = ipc
    data.update(copy.deepcopy(extra))
    pid = svc.create_project(user, name, date(2026, 6, 30))
    svc.set_input(user, pid, data)
    svc.confirm_parameters(user, pid)
    svc.run_valuation(user, pid)
    return pid


def test_similar_cases_offer_market_and_peer_candidates(
    service: ProjectService,  # noqa: F811
) -> None:
    admin = service.create_user("admin", "관리자", PASSWORD, [Role.ADMIN])
    kim = service.create_user("kim", "kim", PASSWORD, [Role.EVALUATOR], by=admin)
    market = {
        "market": {
            "rationale": "x",
            "comparables": [
                {"name": "X사 특허 양도", "price": 120, "year": 2024, "source": "NTB"},
                {"name": "제외 사례", "price": 999, "adopted": False, "note": "패키지"},
            ],
        }
    }
    first = _project(service, kim, "음극재", "H01M", market)
    second = _project(service, kim, "양극재", "H01M", market)
    target = _project(service, kim, "전고체 전해질", "H01M", {})
    base = read_document(EXAMPLES / "ip_collateral_example.yaml")
    with_peers = copy.deepcopy(base)
    with_peers["operating"]["peers"] = {
        "companies": [{"name": "갑전지", "source": "DART", "years": [{"year": 2024}]}]
    }
    service.set_input(kim, second, with_peers | {"market": market["market"]})

    view = service.similar_cases(kim, target)
    assert {c.entry.project_id for c in view.cases} >= {first, second}
    names = [c.name for c in view.market_candidates]
    assert names == ["X사 특허 양도"]  # 불채택 사례는 후보에서 뺀다
    assert view.market_candidates[0].used == 2
    assert "2024년 · 거래금액 120.0" in view.market_candidates[0].detail
    assert [c.name for c in view.peer_candidates] == ["갑전지"]
