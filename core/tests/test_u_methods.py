"""Phase U: rNPV·모델 Ⅱ·유사기업·외부 방법·평가자 결정 조합의 보고서와 화면."""

from __future__ import annotations

import copy
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tve_engine.io import read_document

from tve_core.auth import Role
from tve_core.service import ProjectService

from .html_util import visible
from .test_inputs import _new_project, _post, client  # noqa: F401
from .test_s_report_lint import EXAMPLE, EXAMPLES, FORBIDDEN, _texts
from .test_workbench import PASSWORD, _csrf, service  # noqa: F401

GOLDEN = Path(__file__).parents[2] / "engine" / "tests" / "golden"
STAGES = [
    {"name": "임상3상", "years": 1, "success_rate": 0.6},
    {"name": "NDA", "years": 1, "success_rate": 0.9},
]
EXTERNAL = [{"method": "경매사례법", "value": 200, "weight": 1, "rationale": "외부 감정평가서"}]


def _input(purpose: str, case: str) -> dict[str, Any]:
    d = copy.deepcopy(read_document(EXAMPLES / f"{EXAMPLE[purpose]}_example.yaml"))
    d.pop("conclusion", None)
    d.pop("royalty", None)
    if case == "rnpv":
        d["rnpv"] = {"variant": "royalty", "royalty_rate": 0.04, "stages": STAGES}
        d["conclusion"] = {"method": "selected", "selected": "rNPV", "rationale": "신약"}
    elif case == "model2_manual":
        model2 = read_document(GOLDEN / "g7_royalty_model2_guide_example.yaml")
        d["royalty"] = model2["input"]["royalty"]
        d["conclusion"] = {"method": "manual", "value": 300, "rationale": "범위 검토"}
    elif case == "external":
        d["conclusion"] = {
            "method": "weighted",
            "weights": {"기술요소법": 1},
            "external": EXTERNAL,
            "rationale": "외부 병행",
        }
    else:
        d["operating"].pop("cogs_ratio", None)
        d["operating"]["peers"] = {
            "companies": [
                {"name": n, "source": "DART", "years": [{"year": 2025, "cogs_ratio": 0.6}]}
                for n in ("갑", "을", "병")
            ],
            "apply": ["cogs_ratio"],
            "rationale": "동일 제품군",
        }
    return d


@pytest.mark.parametrize("purpose", list(EXAMPLE))
@pytest.mark.parametrize("case", ["rnpv", "model2_manual", "external", "peers"])
def test_reports_of_less_common_methods(
    service: ProjectService,  # noqa: F811
    purpose: str,
    case: str,
) -> None:
    admin = service.create_user("admin", "관리자", PASSWORD, [Role.ADMIN])
    kim = service.create_user("kim", "kim", PASSWORD, [Role.EVALUATOR], by=admin)
    pid = service.create_project(kim, "점검", date(2026, 12, 31), purpose)
    service.set_input(kim, pid, _input(purpose, case))
    service.confirm_parameters(kim, pid)
    service.run_valuation(kim, pid)
    service.build_report(kim, pid)
    texts = _texts(service, kim, pid)
    for fragment in FORBIDDEN:
        assert not [t for t in texts if fragment in t], fragment
    joined = "\n".join(texts)
    if case == "rnpv":
        assert "rNPV에 의한" in joined and "최종 평가액으로 채택하였다" in joined
        # 넣지 않은 Front 수입·기술개발비용은 문장에 적지 않는다
        assert "경상로열티율 4.00%의 로열티 수입에서 법인세를 뺀 현금흐름" in joined
    elif case == "model2_manual":
        assert "로열티공제법 모델 Ⅱ" in joined
        assert "평가자가 최종 평가액을 300.0백만원으로 정하였다" in joined
    elif case == "external":
        assert "수익접근법(기술요소법) 및 경매사례법" in joined
        assert "경매사례법 산정 근거: 외부 감정평가서" in joined
    else:
        assert "유사기업 3개사(갑, 을, 병)" in joined
    assert service.report_hwpx(kim, pid)


def test_external_method_form_and_screen(
    client: TestClient,  # noqa: F811
    service: ProjectService,  # noqa: F811
) -> None:
    kim = service.get_user("kim")
    pid = _new_project(client, "ip_collateral")
    d = _input("ip_collateral", "peers")
    service.set_input(kim, pid, d)
    form = {
        "conclusion.method": "weighted",
        "conclusion.rationale": "외부 병행",
        "w.기술요소법": "1",
        "ext.0.method": "경매사례법",
        "ext.0.value": "200",
        "ext.0.weight": "1",
        "ext.0.rationale": "외부 감정평가서",
    }
    _post(client, pid, "conclusion", form)
    draft, errors = service.input_draft(kim, pid)
    assert errors == []
    saved = [{"method": "경매사례법", "value": 200.0, "rationale": "외부 감정평가서"}]
    assert draft["conclusion"]["external"] == saved
    assert 'value="외부 감정평가서"' in client.get(f"/projects/{pid}/inputs").text

    service.confirm_parameters(kim, pid)
    service.run_valuation(kim, pid)
    assert "경매사례법 (외부 입력값)" in visible(client.get(f"/projects/{pid}").text)

    # 금액이나 이름이 빠진 줄은 0원·무시로 처리하지 않고 알린다 (저장된 값은 그대로)
    for broken in ({"ext.0.value": ""}, {"ext.0.method": ""}):
        token = _csrf(client, f"/projects/{pid}/inputs")
        data = {"csrf": token, **form, **broken}
        assert client.post(f"/projects/{pid}/inputs/conclusion", data=data).status_code == 422
        assert service.input_draft(kim, pid)[0]["conclusion"]["external"] == saved


def test_non_positive_conclusion_is_flagged_by_qa(service: ProjectService) -> None:  # noqa: F811
    admin = service.create_user("admin", "관리자", PASSWORD, [Role.ADMIN])
    kim = service.create_user("kim", "kim", PASSWORD, [Role.EVALUATOR], by=admin)
    pid = service.create_project(kim, "점검", date(2026, 12, 31), "ip_collateral")
    d = _input("ip_collateral", "rnpv")
    d["rnpv"]["development_costs"] = [{"period": 1, "amount": 5000}]
    service.set_input(kim, pid, d)
    service.confirm_parameters(kim, pid)
    assert service.run_valuation(kim, pid).concluded_value < 0
    _, qa = service.build_report(kim, pid)
    assert "NON_POSITIVE_VALUE" in {i.code for i in qa.warnings}
