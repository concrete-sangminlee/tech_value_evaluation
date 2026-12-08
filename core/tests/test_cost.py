"""D3 원가접근법: 입력 화면에서 켜고 원가 항목·조정을 입력하고, 결론·보고서에 반영한다."""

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


def _form_body(client: TestClient, pid: str, section: str) -> dict[str, list[str]]:  # noqa: F811
    parser = _Forms()
    parser.feed(client.get(f"/projects/{pid}/inputs").text)
    body: dict[str, list[str]] = {"csrf": [_csrf(client, f"/projects/{pid}/inputs")]}
    for k, v in parser.forms[section]:
        if k != "csrf":
            body.setdefault(k, []).append(v)
    return body


def test_enable_cost_and_report(client: TestClient, service: ProjectService) -> None:  # noqa: F811
    kim = service.get_user("kim")
    pid = _new_project(client, "tech_transfer")
    service.set_input(kim, pid, read_document(EXAMPLE))
    page = client.get(f"/projects/{pid}/inputs").text
    assert "원가접근법을 함께 적용" in page and "원가 항목" not in visible(page)

    page = _post(client, pid, "cost", {"cost": "on"})
    assert "<h3>원가 항목</h3>" in page
    _post(
        client,
        pid,
        "cost",
        {
            "cost": "on",
            "cost.method": "historical",
            "cost.rationale": "교차 검증",
            "cst.0.name": "인건비",
            "cst.0.amount": "500",
            "cst.0.share": "60",
            "cst.0.year": "2024",
            "cst.1.name": "장비",
            "cst.1.amount": "100",
            "cst.1.restatement": "1.05",
            "cost.opportunity_cost.amount": "40",
            "cost.economic_obsolescence.elapsed_years": "2",
            "cost.economic_obsolescence.useful_life_years": "10",
        },
    )
    draft, errors = service.input_draft(kim, pid)
    assert errors == [], errors
    assert "functional_obsolescence" not in draft["cost"]  # 빈 조정은 지운다
    assert draft["cost"]["items"][0] == {
        "name": "인건비",
        "amount": 500,
        "target_share": 0.6,
        "year": 2024,
    }

    service.confirm_parameters(kim, pid)
    r = service.run_valuation(kim, pid)
    assert r.cost is not None
    assert math.isclose(r.cost.cost_base, 405)
    assert math.isclose(r.cost.value, 405 + 40 - 81)

    report, qa = service.build_report(kim, pid)
    sections = {s.id: s for s in report.sections}
    spec = ReportSpec.builtin("tech_transfer")
    inp = ValuationInput.model_validate(service.input_draft(kim, pid)[0])
    text = Resolver(inp, r, spec.clauses, spec.validity).resolve(sections["cost"].sentences[0].text)
    assert "역사적원가법" in text and "미래수익의 창출 가능성을 반영하지" in text
    assert sections["cost"].tables[0].rows[-1][0] == "기술가치"
    assert not [i for i in qa.issues if i.code == "MISSING_SECTION"]

    _post(client, pid, "cost", {})
    draft, _ = service.input_draft(kim, pid)
    assert "cost" not in draft


def test_cost_form_round_trip(client: TestClient, service: ProjectService) -> None:  # noqa: F811
    kim = service.get_user("kim")
    pid = _new_project(client, "tech_transfer")
    data: dict[str, Any] = read_document(EXAMPLE)
    data["cost"] = {
        "method": "replacement",
        "items": [
            {"name": "대체기술 개발비", "amount": 300, "target_share": 0.5, "source": "견적"},
            {"name": "시험", "amount": 50.5, "restatement": 1.1, "year": 2023},
        ],
        "opportunity_cost": {"rate": 0.05, "years": 3, "rationale": "회사채 수익률"},
        "functional_obsolescence": {"rate": 0.1},
        "rationale": "대체기술 다수",
    }
    service.set_input(kim, pid, data)
    before, errors = service.input_draft(kim, pid)
    assert errors == [], errors
    body = _form_body(client, pid, "cost")
    assert client.post(f"/projects/{pid}/inputs/cost", data=body).status_code == 303
    after, errors = service.input_draft(kim, pid)
    assert errors == [], errors
    a = ValuationInput.model_validate(before).model_dump(mode="json")
    b = ValuationInput.model_validate(after).model_dump(mode="json")
    assert a == b, _diff(a, b)
