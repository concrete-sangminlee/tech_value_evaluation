"""Phase Q4: 기관 계산 방식 기본값."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tve_engine import ValuationInput, evaluate
from tve_engine.io import read_document

from tve_core.auth import AuthorizationError
from tve_core.calc_defaults import CalcDefaults
from tve_core.service import ProjectService
from tve_core.web.app import create_app

from .html_util import visible
from .test_inputs import _new_project, _post, client  # noqa: F401
from .test_p_market import MARKET_FORM
from .test_workbench import _csrf, _login, service  # noqa: F401

EXAMPLE = Path(__file__).parents[2] / "engine" / "examples" / "tech_transfer_example.yaml"


def test_fill_only_missing_keys() -> None:
    d = CalcDefaults(market_adjustment="add", nwc_idle="hold")
    draft = {
        "operating": {"nwc_idle": "release", "peers": {"companies": []}},
        "market": {"comparables": []},
    }
    d.fill(draft)
    assert draft["operating"]["nwc_idle"] == "release"  # 평가자가 고른 값은 그대로
    assert draft["operating"]["peers"]["weighting"] == "recent"
    assert draft["market"] == {"comparables": [], "adjustment": "add", "aggregation": "median"}
    assert "cost" not in draft  # 없는 블록은 만들지 않는다


def test_institution_defaults_apply_to_new_inputs(
    client: TestClient,  # noqa: F811
    service: ProjectService,  # noqa: F811
) -> None:
    admin, kim = service.get_user("admin"), service.get_user("kim")
    with pytest.raises(AuthorizationError):
        service.set_calc_defaults(kim, {"nwc_idle": "hold"})
    with pytest.raises(ValueError, match="선택지"):
        service.set_calc_defaults(admin, {"nwc_idle": "maybe"})

    # 관리자 화면에서 저장
    ac = TestClient(create_app(service), follow_redirects=False)
    _login(ac, "admin")
    page = ac.get("/admin/institution").text
    assert "계산 방식 기본값" in visible(page) and "(A5)" in page
    token = _csrf(ac, "/admin/institution")
    r = ac.post(
        "/admin/institution/calc",
        data={"csrf": token, "market_adjustment": "add", "nwc_idle": "hold"},
    )
    assert r.status_code == 303
    assert service.calc_defaults() == CalcDefaults(market_adjustment="add", nwc_idle="hold")
    events = [e for e in service.audit.events if e.action == "institution.calc_defaults"]
    assert events and set(events[-1].data["changed"]) == {"market_adjustment", "nwc_idle"}

    # 새 평가: 운전자본 방식이 기관 기본값으로 시작한다
    pid = _new_project(client, "tech_transfer")
    draft, _ = service.input_draft(kim, pid)
    assert draft["operating"]["nwc_idle"] == "hold"

    # 시장접근법을 켜고 조정 방식을 고르지 않으면 기관 기본값(합)
    service.set_input(kim, pid, read_document(EXAMPLE))
    form = {k: v for k, v in MARKET_FORM.items() if k != "market.aggregation"}
    page = _post(client, pid, "market", form)
    draft, errors = service.input_draft(kim, pid)
    assert errors == [], errors
    assert draft["market"]["adjustment"] == "add"
    assert draft["market"]["aggregation"] == "median"
    assert 'value="add" selected' in page
    result = evaluate(ValuationInput.model_validate(draft))
    assert "market.additive" in {a.id for a in result.assumptions}

    # 평가자가 직접 고르면 그 값을 쓴다
    _post(client, pid, "market", {**form, "market.adjustment": "multiply"})
    draft, _ = service.input_draft(kim, pid)
    assert draft["market"]["adjustment"] == "multiply"

    # 기관 기본값을 바꿔도 이미 저장한 평가는 그대로
    service.set_calc_defaults(admin, {"market_adjustment": "multiply", "nwc_idle": "release"})
    draft, _ = service.input_draft(kim, pid)
    assert draft["market"]["adjustment"] == "multiply"
