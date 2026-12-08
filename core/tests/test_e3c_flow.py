"""Phase E3c: 한 번 저장으로 평가방법 켜기, 보고서 화면 한국어, 현물출자·IP 담보 보고서 보강."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
from tve_engine.io import read_document

from tve_core.service import ProjectService

from .html_util import visible
from .test_e1_security import _report, _users
from .test_inputs import _Forms, _new_project, client  # noqa: F401
from .test_workbench import _csrf, _login, service  # noqa: F401

EXAMPLES = Path(__file__).parents[2] / "engine" / "examples"


def _body(client: TestClient, pid: str, section: str) -> dict[str, list[str]]:  # noqa: F811
    parser = _Forms()
    parser.feed(client.get(f"/projects/{pid}/inputs").text)
    body: dict[str, list[str]] = {"csrf": [_csrf(client, f"/projects/{pid}/inputs")]}
    for k, v in parser.forms[section]:
        if k != "csrf":
            body.setdefault(k, []).append(v)
    return body


def test_enable_method_and_fill_in_one_save(
    client: TestClient,  # noqa: F811
    service: ProjectService,  # noqa: F811
) -> None:
    kim = service.get_user("kim")
    pid = _new_project(client, "in_kind_contribution")
    service.set_input(kim, pid, read_document(EXAMPLES / "in_kind_example.yaml"))
    page = client.get(f"/projects/{pid}/inputs").text
    # 숨은 칸도 그려 두고 표시 규칙을 싣는다 (static/inputs.js가 바로 보인다)
    q1 = 'name="royalty.base_rate.industry.q1"'
    assert q1 in page and q1 not in visible(page)
    assert 'data-show="' in page and '<script src="/static/inputs.js"' in page
    assert client.get("/static/inputs.js").status_code == 200

    body = _body(client, pid, "royalty")
    assert "royalty" not in body  # 꺼진 방법의 체크박스는 체크되어 있지 않다
    body["royalty"] = ["on"]
    body["royalty.base_rate.industry.industry_code"] = ["C20"]
    for key, value in (("q1", "2"), ("median", "3.5"), ("q3", "5")):
        body[f"royalty.base_rate.industry.{key}"] = [value]
    r = client.post(f"/projects/{pid}/inputs/royalty", data=body)
    assert r.status_code == 303
    draft, _ = service.input_draft(kim, pid)
    industry = draft["royalty"]["base_rate"]["industry"]
    assert industry["industry_code"] == "C20" and industry["median"] == 0.035


def test_changed_select_applies_dependent_fields_in_same_save(
    client: TestClient,  # noqa: F811
    service: ProjectService,  # noqa: F811
) -> None:
    kim = service.get_user("kim")
    pid = _new_project(client, "tech_transfer")
    service.set_input(kim, pid, read_document(EXAMPLES / "tech_transfer_example.yaml"))
    body = _body(client, pid, "royalty")
    body["royalty.base_rate.method"] = ["rule_of_thumb"]
    paths = [k for k in body if k.startswith("royalty.base_rate.") and "industry" not in k]
    hidden = [k for k in paths if k not in ("royalty.base_rate.method",)]
    assert hidden  # 상관행법 칸도 함께 제출된다
    r = client.post(f"/projects/{pid}/inputs/royalty", data=body)
    assert r.status_code == 303
    draft, _ = service.input_draft(kim, pid)
    assert draft["royalty"]["base_rate"]["method"] == "rule_of_thumb"


def test_ip_collateral_inputs_offer_conclusion(
    client: TestClient,  # noqa: F811
    service: ProjectService,  # noqa: F811
) -> None:
    pid = _new_project(client, "ip_collateral")
    parser = _Forms()
    parser.feed(client.get(f"/projects/{pid}/inputs").text)
    assert "conclusion" in parser.forms


def test_report_page_is_korean(service: ProjectService) -> None:  # noqa: F811
    from datetime import date

    u = _users(service)
    pid = service.create_project(u["kim"], "표기", date(2026, 12, 31))
    service.set_input(u["kim"], pid, read_document(EXAMPLES / "ip_collateral_example.yaml"))
    service.confirm_parameters(u["kim"], pid)
    service.run_valuation(u["kim"], pid)
    service.build_report(u["kim"], pid)
    web = TestClient(create_app_for(service), follow_redirects=False)
    _login(web, "kim")
    html = web.get(f"/projects/{pid}/report").text
    assert "상태 초안" in html and "[오류]" in html
    assert "[error]" not in html and ">template<" not in html
    _report(service, u["kim"], pid)
    html = web.get(f"/projects/{pid}/report").text
    assert "평가자 작성" in html or "정형 문구" in html


def create_app_for(service: ProjectService):  # type: ignore[no-untyped-def]  # noqa: F811
    from tve_core.web.app import create_app

    return create_app(service)


def test_in_kind_report_shows_methods_behind_conservative_bound(
    service: ProjectService,  # noqa: F811
) -> None:
    from datetime import date

    u = _users(service)
    data = read_document(EXAMPLES / "in_kind_example.yaml")
    data["royalty"] = read_document(EXAMPLES / "tech_transfer_example.yaml")["royalty"]
    pid = service.create_project(
        u["kim"], "현물출자", date(2026, 12, 31), purpose="in_kind_contribution"
    )
    assert service.set_input(u["kim"], pid, data) == []
    service.confirm_parameters(u["kim"], pid)
    service.run_valuation(u["kim"], pid)
    draft, _ = service.build_report(u["kim"], pid)
    assert "royalty" in [s.id for s in draft.sections]
    latest = service.latest_valuation(u["kim"], pid)
    assert latest is not None and latest[2].in_kind is not None
    basis = latest[2].in_kind.conservative_basis
    web = TestClient(create_app_for(service), follow_redirects=False)
    _login(web, "kim")
    html = web.get(f"/projects/{pid}/report").text
    assert "로열티공제법" in html and f"({basis})" in html


def test_evaluator_cites_document_passage(service: ProjectService) -> None:  # noqa: F811
    from datetime import date

    u = _users(service)
    pid = service.create_project(u["kim"], "근거", date(2026, 12, 31))
    doc = service.upload(
        u["kim"],
        pid,
        "기술설명서.txt",
        "회사명: 가상소재\n저온 합성으로 에너지를 30% 줄인다".encode(),
    )
    service.set_input(u["kim"], pid, read_document(EXAMPLES / "ip_collateral_example.yaml"))
    service.confirm_parameters(u["kim"], pid)
    service.run_valuation(u["kim"], pid)
    service.build_report(u["kim"], pid)
    block = next(b for b in doc.blocks if "30%" in b.text)

    web = TestClient(create_app_for(service), follow_redirects=False)
    token = _login(web, "kim")
    page = web.get(f"/projects/{pid}/documents/{doc.id}").text
    assert "근거로 등록" in page
    r = web.post(
        f"/projects/{pid}/documents/{doc.id}/evidence",
        data={
            "csrf": token,
            "block": str(block.index),
            "reliability": "B",
            "note": "의뢰기업 제출",
        },
    )
    assert r.status_code == 303
    (ev,) = service.evidence(u["kim"], pid).values()
    assert ev.quote and "30%" in ev.quote and ev.verified and ev.reliability.value == "B"
    assert "근거 등록됨" in web.get(f"/projects/{pid}/documents/{doc.id}").text
    assert any(e.action == "evidence.add" for e in service.audit.events)

    # 보고서: 문장을 추가하면서 근거를 고른다
    html = web.get(f"/projects/{pid}/report").text
    assert f'value="{ev.id}"' in html
    r = web.post(
        f"/projects/{pid}/report/sections/technology/sentences",
        data={"csrf": token, "text": "에너지 사용을 30% 줄인다.", "evidence": ev.id},
    )
    assert r.status_code == 303
    draft, qa = service.latest_report(u["kim"], pid)[1:]  # type: ignore[index]
    sentence = next(x for s in draft.sections if s.id == "technology" for x in s.sentences)
    assert sentence.evidence_ids == [ev.id] and ev.id in draft.evidence
    assert not [i for i in qa.issues if i.sentence_id == sentence.id]

    # 수정할 때 근거를 뺄 수 있다 (근거 칸이 없는 요청은 근거를 그대로 둔다)
    web.post(
        f"/projects/{pid}/report/sentences/{sentence.id}",
        data={"csrf": token, "text": "에너지 사용을 30% 줄인다."},
    )
    draft = service.latest_report(u["kim"], pid)[1]  # type: ignore[index]
    assert next(x for _, x in draft.sentences() if x.id == sentence.id).evidence_ids == [ev.id]
    web.post(
        f"/projects/{pid}/report/sentences/{sentence.id}",
        data={"csrf": token, "text": "에너지 사용을 30% 줄인다.", "evidence_shown": "1"},
    )
    draft = service.latest_report(u["kim"], pid)[1]  # type: ignore[index]
    assert next(x for _, x in draft.sentences() if x.id == sentence.id).evidence_ids == []

    # 검토자는 근거를 등록할 수 없고, 없는 위치는 거부한다
    import pytest

    from tve_core.auth import AuthorizationError
    from tve_core.service import NotFoundError

    with pytest.raises(AuthorizationError):
        service.add_document_evidence(u["lee"], pid, doc.id, block.index)
    with pytest.raises(NotFoundError):
        service.add_document_evidence(u["kim"], pid, doc.id, 9999)


def test_industry_average_capex_from_form(
    client: TestClient,  # noqa: F811
    service: ProjectService,  # noqa: F811
) -> None:
    kim = service.get_user("kim")
    pid = _new_project(client, "tech_transfer")
    service.set_input(kim, pid, read_document(EXAMPLES / "tech_transfer_example.yaml"))
    body = _body(client, pid, "operating")
    body["operating.capex_method"] = ["industry_average"]
    body["operating.asset_intensity"] = ["45"] + [""] * (len(body["operating.cogs_ratio"]) - 1)
    body["operating.capex_rationale"] = ["사업주체 미확정, 동업종 평균 재무정보"]
    r = client.post(f"/projects/{pid}/inputs/operating", data=body)
    assert r.status_code == 303
    draft, errors = service.input_draft(kim, pid)
    assert errors == []
    op = draft["operating"]
    assert op["capex_method"] == "industry_average" and op["asset_intensity"] == 0.45
    assert op["capex_ratio"] == 0.0
    # 다시 직접 추정으로 바꾸면 업종 평균 값은 지운다
    body = _body(client, pid, "operating")
    body["operating.capex_method"] = ["ratio"]
    client.post(f"/projects/{pid}/inputs/operating", data=body)
    draft, errors = service.input_draft(kim, pid)
    assert errors == [] and "asset_intensity" not in draft["operating"]
