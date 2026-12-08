"""D1 로열티공제법 모델 Ⅱ: IP 담보 평가에서 켜고, 점수표로 입력하고, 보고서에 반영한다."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from tve_engine import ValuationInput

from tve_core.service import ProjectService

from .html_util import visible
from .test_inputs import _common, _diff, _Forms, _new_project, _post, _sheet, client  # noqa: F401
from .test_workbench import _csrf, service  # noqa: F401

MODEL2: dict[str, Any] = {
    "model": "model_2",
    "base_rate": {
        "method": "industry_stats",
        "industry": {"industry_code": "C25", "q1": 0.025, "median": 0.03, "q3": 0.05},
        "skipped_steps_reason": "비교 가능한 거래사례 없음",
    },
    "tech_share": 0.84,
    "adjustment2": {"scores": [3, 3, 3, 2, 3, 3, 2, 3, 3, 2]},
    "ip_validity": {"scores": [2.5, 2.5, 3.5, 2.5, 3.5, 2.5, 2.5, 3.5]},
}


def test_enable_model2_on_ip_collateral(client: TestClient, service: ProjectService) -> None:  # noqa: F811
    kim = service.get_user("kim")
    pid = _new_project(client, "ip_collateral")
    _common(client, pid)
    page = client.get(f"/projects/{pid}/inputs").text
    assert "로열티공제법을 함께 적용" in page and "조정계수2" not in visible(page)

    # 켜면 모델 Ⅱ 초안이 생기고 점수표가 보인다
    page = _post(client, pid, "royalty", {"royalty": "on"})
    assert "조정계수2 (모델 Ⅱ" in page and "지식재산 유효성 (모델 Ⅱ" in page
    assert "조정계수1 (표 31" not in visible(page) and 'value="2.5"' in page
    draft, _ = service.input_draft(kim, pid)
    assert draft["royalty"]["model"] == "model_2"

    _post(
        client,
        pid,
        "royalty",
        {
            "royalty": "on",
            "royalty.model": "model_2",
            "royalty.base_rate.method": "industry_stats",
            "royalty.base_rate.industry.industry_code": "C25",
            "royalty.base_rate.industry.q1": "2.5",
            "royalty.base_rate.industry.median": "3",
            "royalty.base_rate.industry.q3": "5",
            "royalty.base_rate.point": "median",
            "royalty.base_rate.skipped_steps_reason": "거래사례 없음",
            "royalty.tech_share": "84",
            **_sheet("adjustment2", 10, 4),  # 40점 → 4.00%
            **{f"sheet.ip_validity.{i}": "3.5" for i in range(8)},  # 28/40 = 70%
        },
    )
    _post(
        client,
        pid,
        "conclusion",
        {
            "conclusion.method": "selected",
            "conclusion.selected": "기술요소법",
            "conclusion.rationale": "담보 평가는 기술요소법, 모델 Ⅱ는 교차 검증",
        },
    )
    draft, errors = service.input_draft(kim, pid)
    assert errors == [], errors
    assert draft["royalty"]["ip_validity"]["scores"] == [3.5] * 8
    assert "adjustment" not in draft["royalty"] and "pioneering_rate" not in draft["royalty"]

    service.confirm_parameters(kim, pid)
    r = service.run_valuation(kim, pid)
    assert r.royalty is not None and r.royalty.model == "model_2"
    assert math.isclose(r.royalty.rational_rate or 0, 0.04)
    assert math.isclose(r.royalty.ip_validity or 0, 0.7)
    assert math.isclose(r.royalty.value, (r.royalty.pv_total or 0) * 0.7)

    report, qa = service.build_report(kim, pid)
    sections = {s.id: s for s in report.sections}
    assert {"royalty", "conclusion"} <= set(sections)
    from tve_core.reports.placeholders import Resolver
    from tve_core.reports.spec import ReportSpec

    spec = ReportSpec.builtin("ip_collateral")
    inp = ValuationInput.model_validate(service.input_draft(kim, pid)[0])
    resolver = Resolver(inp, r, spec.clauses, spec.validity)
    text = " ".join(resolver.resolve(x.text) for x in sections["royalty"].sentences)
    assert "조정계수2 획득값 40점" in text and "지식재산 유효성 70.00%" in text
    cash = next(t for t in sections["royalty"].tables if t.id == "royalty_cashflow")
    assert [row[0] for row in cash.rows[-3:]] == ["현재가치 합계", "지식재산 유효성", "기술가치"]
    assert not [i for i in qa.issues if i.code == "MISSING_SECTION"]

    # 끄면 로열티 입력이 사라지고 보고서에서도 빠진다
    _post(client, pid, "royalty", {})
    draft, _ = service.input_draft(kim, pid)
    assert "royalty" not in draft


def test_model2_form_round_trip(client: TestClient, service: ProjectService) -> None:  # noqa: F811
    from tve_engine.io import read_document

    kim = service.get_user("kim")
    pid = _new_project(client, "ip_collateral")
    data = read_document(
        Path(__file__).parents[2] / "engine" / "examples" / "ip_collateral_example.yaml"
    )
    data["royalty"] = MODEL2
    service.set_input(kim, pid, data)
    before, errors = service.input_draft(kim, pid)
    assert errors == [], errors
    parser = _Forms()
    parser.feed(client.get(f"/projects/{pid}/inputs").text)
    fields = parser.forms["royalty"]
    token = _csrf(client, f"/projects/{pid}/inputs")
    body: dict[str, list[str]] = {"csrf": [token]}
    for k, v in fields:
        if k != "csrf":
            body.setdefault(k, []).append(v)
    assert client.post(f"/projects/{pid}/inputs/royalty", data=body).status_code == 303
    after, errors = service.input_draft(kim, pid)
    assert errors == [], errors
    a = ValuationInput.model_validate(before).model_dump(mode="json")
    b = ValuationInput.model_validate(after).model_dump(mode="json")
    assert a == b, _diff(a, b)


def test_royalty_proposal_needs_royalty_input(service: ProjectService) -> None:  # noqa: F811
    from datetime import date

    from tve_core.agents.proposals import PARAMETERS, coerce_value

    assert coerce_value("royalty.ip_validity.scores", [2.5, 3]) == [2.5, 3.0]
    assert {"royalty.adjustment2.scores", "royalty.ip_validity.scores"} <= set(PARAMETERS)
    from tve_core.auth import Role

    from .test_workbench import PASSWORD

    kim = service.create_user("lee", "lee", PASSWORD, [Role.EVALUATOR])
    pid = service.create_project(kim, "담보", date(2026, 12, 31))
    draft, _ = service.input_draft(kim, pid)
    assert "royalty" not in draft
