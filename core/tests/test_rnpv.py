"""D2 rNPV: 입력 화면에서 켜고 단계·현금 항목을 입력하고, 결과·보고서에 반영한다."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from tve_engine import ValuationInput
from tve_engine.io import read_document

from tve_core.reports.placeholders import Resolver
from tve_core.reports.spec import ReportSpec
from tve_core.service import ProjectService

from .html_util import visible
from .test_inputs import _diff, _Forms, _new_project, _post, client  # noqa: F401
from .test_workbench import _csrf, service  # noqa: F401

EXAMPLE = Path(__file__).parents[2] / "engine" / "examples" / "tech_transfer_example.yaml"
STAGES = [
    {"name": "임상3상", "years": 1, "success_rate": 0.6, "source": "업계 통계"},
    {"name": "NDA", "years": 1, "success_rate": 0.9},
]


def _form_body(client: TestClient, pid: str, section: str) -> dict[str, list[str]]:  # noqa: F811
    parser = _Forms()
    parser.feed(client.get(f"/projects/{pid}/inputs").text)
    body: dict[str, list[str]] = {"csrf": [_csrf(client, f"/projects/{pid}/inputs")]}
    for k, v in parser.forms[section]:
        if k != "csrf":
            body.setdefault(k, []).append(v)
    return body


def test_enable_rnpv_and_report(client: TestClient, service: ProjectService) -> None:  # noqa: F811
    kim = service.get_user("kim")
    pid = _new_project(client, "tech_transfer")
    service.set_input(kim, pid, read_document(EXAMPLE))
    page = client.get(f"/projects/{pid}/inputs").text
    assert "rNPV를 함께 적용" in page and "개발 단계 (현재 단계부터" not in visible(page)

    page = _post(client, pid, "rnpv", {"rnpv": "on"})
    assert "개발 단계 (현재 단계부터" in page and "Front 수입·기술개발비용" not in visible(page)
    _post(
        client,
        pid,
        "rnpv",
        {
            "rnpv": "on",
            "rnpv.variant": "general",
            "rnpv.probability_source": "BIO 2021",
            "stg.0.name": "임상3상",
            "stg.0.years": "1",
            "stg.0.rate": "60",
            "stg.1.name": "NDA",
            "stg.1.years": "1",
            "stg.1.rate": "90",
        },
    )
    draft, errors = service.input_draft(kim, pid)
    assert errors == [], errors
    assert [s["success_rate"] for s in draft["rnpv"]["stages"]] == [0.6, 0.9]

    service.confirm_parameters(kim, pid)
    r = service.run_valuation(kim, pid)
    assert r.rnpv is not None and r.rnpv.variant == "general"
    assert math.isclose(r.rnpv.cumulative_probability, 0.54)
    assert [x.approval_probability for x in r.rnpv.table[:3]] == [1.0, 0.6, 0.54]

    report, qa = service.build_report(kim, pid)
    sections = {s.id: s for s in report.sections}
    assert "rnpv" in sections
    spec = ReportSpec.builtin("tech_transfer")
    inp = ValuationInput.model_validate(service.input_draft(kim, pid)[0])
    text = Resolver(inp, r, spec.clauses, spec.validity).resolve(sections["rnpv"].sentences[0].text)
    assert "누적 성공확률 54.00%" in text and "기술 현금흐름" in text
    ids = [t.id for t in sections["rnpv"].tables]
    assert ids == ["rnpv_probability", "rnpv_cashflow"]
    assert not [i for i in qa.issues if i.code == "MISSING_SECTION"]

    # 끄면 rNPV 입력이 사라지고 보고서에서도 빠진다
    _post(client, pid, "rnpv", {})
    draft, _ = service.input_draft(kim, pid)
    assert "rnpv" not in draft
    service.confirm_parameters(kim, pid)
    service.run_valuation(kim, pid)
    report, _ = service.build_report(kim, pid)
    assert "rnpv" not in {s.id for s in report.sections}


def test_royalty_rnpv_form_round_trip(client: TestClient, service: ProjectService) -> None:  # noqa: F811
    kim = service.get_user("kim")
    pid = _new_project(client, "tech_transfer")
    data: dict[str, Any] = read_document(EXAMPLE)
    data["rnpv"] = {
        "variant": "royalty",
        "royalty_rate": 0.0672,
        "stages": STAGES,
        "front_payments": [{"period": 2, "amount": 100, "label": "마일스톤"}],
        "development_costs": [{"period": 1, "amount": 50}],
    }
    data["economic_life"]["term_extension_years"] = 2
    data["economic_life"]["legal_remaining_years"] = 30
    service.set_input(kim, pid, data)
    before, errors = service.input_draft(kim, pid)
    assert errors == [], errors
    page = client.get(f"/projects/{pid}/inputs").text
    assert "Front 수입·기술개발비용" in page and 'value="6.72"' in page

    for section in ("rnpv", "life"):
        body = _form_body(client, pid, section)
        assert client.post(f"/projects/{pid}/inputs/{section}", data=body).status_code == 303
    after, errors = service.input_draft(kim, pid)
    assert errors == [], errors
    a = ValuationInput.model_validate(before).model_dump(mode="json")
    b = ValuationInput.model_validate(after).model_dump(mode="json")
    assert a == b, _diff(a, b)

    # 일반 rNPV로 바꾸면 로열티 기반 전용 입력은 정리된다
    body = _form_body(client, pid, "rnpv")
    body["rnpv.variant"] = ["general"]
    client.post(f"/projects/{pid}/inputs/rnpv", data=body)
    draft, errors = service.input_draft(kim, pid)
    assert errors == [], errors
    assert (
        set(draft["rnpv"]) == {"variant", "stages", "probability_source"}
        or "royalty_rate" not in draft["rnpv"]
    )
    assert "front_payments" not in draft["rnpv"]


def test_rnpv_form_errors(client: TestClient, service: ProjectService) -> None:  # noqa: F811
    pid = _new_project(client, "tech_transfer")
    service.set_input(service.get_user("kim"), pid, read_document(EXAMPLE))
    _post(client, pid, "rnpv", {"rnpv": "on"})
    token = _csrf(client, f"/projects/{pid}/inputs")
    r = client.post(
        f"/projects/{pid}/inputs/rnpv",
        data={"csrf": token, "rnpv": "on", "stg.0.name": "임상1상", "stg.0.years": "1.5"},
    )
    assert "1 이상의 정수" in (
        r.text if r.status_code != 303 else client.get(r.headers["location"]).text
    )
