"""Phase F1: 평가 기본사항과 보고서 필수 기재사항 (운영지침 제71조, 실무가이드 <표 7>)."""

from __future__ import annotations

import io
import zipfile
from datetime import date

import docx
import pytest
from fastapi.testclient import TestClient
from tve_engine.io import read_document

from tve_core.auth import AuthorizationError
from tve_core.clock import kst
from tve_core.engagement import DEFAULT_LIMITATIONS, Engagement
from tve_core.institution import InstitutionProfile, Qualification
from tve_core.quality import all_ok
from tve_core.service import ProjectService, StateError
from tve_core.web.app import create_app

from .conftest_engine import EXAMPLE
from .test_e1_security import ENGAGEMENT, _ready, _report, _users, fill_engagement
from .test_workbench import _login, service  # noqa: F401


def _codes(svc: ProjectService, user: object, pid: str) -> dict[str, str]:
    _, _, qa = svc.latest_report(user, pid)  # type: ignore[arg-type,misc]
    return {i.code: i.severity.value for i in qa.issues}


def _table(svc: ProjectService, user: object, pid: str, table_id: str) -> list[list[str]]:
    draft = svc.latest_report(user, pid)[1]  # type: ignore[arg-type,index]
    return next(t for s in draft.sections for t in s.tables if t.id == table_id).rows


def test_defaults_by_purpose_and_legacy_rows() -> None:
    ip = Engagement.for_purpose("ip_collateral")
    assert "공정시장가치" in ip.value_basis and ip.limitations == DEFAULT_LIMITATIONS
    assert "상법" not in ip.standards
    assert "상법" in Engagement.for_purpose("in_kind_contribution").standards
    # 이 기능 전에 만든 프로젝트(빈 값)는 기본값으로 읽는다
    assert Engagement.load({}, "tech_transfer") == Engagement.for_purpose("tech_transfer")
    missing = {code: sev for code, sev, _ in ip.missing()}
    assert missing == {
        "REQ_CLIENT": "error",
        "REQ_SCOPE": "error",
        "REQ_METHOD_RATIONALE": "error",
        "REQ_CLIENT_REQUEST": "warning",
    }


def test_validation_cleans_text_and_rejects_oversize() -> None:
    e = Engagement(client=" 가상\x07기술 ", limitations=["  ", "첫째\x00 조건", ""])
    assert e.client == "가상기술" and e.limitations == ["첫째 조건"]
    with pytest.raises(ValueError):
        Engagement(scope="가" * 2001)
    with pytest.raises(ValueError):
        Engagement(limitations=[f"조건 {i}" for i in range(21)])


def test_missing_items_block_review_until_filled(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    pid = service.create_project(u["kim"], "기재사항", date(2026, 12, 31))
    assert service.set_input(u["kim"], pid, read_document(EXAMPLE)) == []
    service.confirm_parameters(u["kim"], pid)
    service.run_valuation(u["kim"], pid)
    _, qa = service.build_report(u["kim"], pid)
    errors = {i.code for i in qa.errors}
    assert {"REQ_CLIENT", "REQ_SCOPE", "REQ_METHOD_RATIONALE"} <= errors
    # 일반사항 표·제한조건·평가자 적격성은 초안에 바로 들어간다
    general = dict(map(tuple, _table(service, u["kim"], pid, "engagement")))  # type: ignore[arg-type]
    assert general["의뢰자"] == "(미기재)" and general["보고일"] == "(발행 시 기재)"
    assert general["평가기준일"] == "2026-12-31" and "공정시장가치" in general["가치 기준"]
    assert "수익접근법(기술요소법)" in general["적용한 평가방법"]
    assessors = _table(service, u["kim"], pid, "assessors")
    assert assessors == [["평가자", "kim", "(미등록)"]]
    with pytest.raises(StateError, match="QA"):
        service.pass_gate(u["lee"], pid, "review", all_ok())

    # 평가 기본사항을 적으면 초안을 다시 만들지 않아도 표가 바뀌고 오류가 사라진다
    _report(service, u["kim"], pid)
    codes = _codes(service, u["kim"], pid)
    assert not {c for c, sev in codes.items() if c.startswith("REQ_") and sev == "error"}
    assert codes.get("REQ_QUALIFICATION") == "warning"
    assert codes.get("REQ_INSTITUTION_HEAD") == "warning"
    general = dict(map(tuple, _table(service, u["kim"], pid, "engagement")))  # type: ignore[arg-type]
    assert general["의뢰자"] == ENGAGEMENT["client"] and general["평가대상과 평가범위"]
    service.pass_gate(u["lee"], pid, "review", all_ok())


def test_editing_after_review_invalidates_gates_and_keeps_evaluator_lines(
    service: ProjectService,  # noqa: F811
) -> None:
    u = _users(service)
    pid = _ready(service, u["kim"])
    service.add_sentence(u["kim"], pid, "limitations", "평가자가 덧붙인 제한조건이다.")
    service.pass_gate(u["lee"], pid, "review", all_ok())
    data = service.engagement(u["kim"], pid).model_dump()
    data["limitations"] = ["새 제한조건 하나", "2027년 이후 정책 변화는 반영하지 않았다."]
    service.save_engagement(u["kim"], pid, data)
    statuses = {n["id"]: n["status"] for n in service.project(u["kim"], pid).graph}
    assert statuses["review"] != "confirmed"
    draft = service.latest_report(u["kim"], pid)[1]  # type: ignore[index]
    texts = [x.text for x in draft.section("limitations").sentences]
    assert texts == [*data["limitations"], "평가자가 덧붙인 제한조건이다."]
    # 평가자가 적은 제한조건의 숫자는 오류가 아니라 경고 (근거 인용이 없는 숫자)
    _, _, qa = service.latest_report(u["kim"], pid)  # type: ignore[misc]
    assert not [i for i in qa.errors if i.code == "RAW_NUMBER"]
    # 보고서를 다시 만들어도 평가자 문장과 새 제한조건이 함께 남는다
    service.build_report(u["kim"], pid)
    draft = service.latest_report(u["kim"], pid)[1]  # type: ignore[index]
    assert [x.text for x in draft.section("limitations").sentences] == texts
    # 같은 값으로 다시 저장하면 아무 것도 바뀌지 않는다 (검토 기록·감사 그대로)
    count = len([e for e in service.audit.events if e.action == "project.engagement"])
    service.save_engagement(u["kim"], pid, data)
    assert len([e for e in service.audit.events if e.action == "project.engagement"]) == count
    # 감사 기록에는 바뀐 항목 이름만 남는다 (의뢰자명은 기밀일 수 있다)
    events = [e for e in service.audit.events if e.action == "project.engagement"]
    assert all(ENGAGEMENT["client"] not in str(e.data) for e in events)
    assert events[-1].data == {"changed": ["limitations"]}


def test_engagement_editor_is_an_author_and_permissions(
    service: ProjectService,  # noqa: F811
) -> None:
    u = _users(service)
    pid = _ready(service, u["kim"])
    service.set_member(u["kim"], pid, "dual", add=True)
    # 참여하지 않은 평가자·검토자는 고칠 수 없다
    with pytest.raises(AuthorizationError):
        service.save_engagement(u["choi"], pid, ENGAGEMENT)
    with pytest.raises(AuthorizationError):
        service.save_engagement(u["lee"], pid, ENGAGEMENT)
    data = service.engagement(u["dual"], pid).model_dump() | {"client": "다른 의뢰자"}
    service.save_engagement(u["dual"], pid, data)
    with pytest.raises(AuthorizationError, match="직무 분리"):
        service.pass_gate(u["dual"], pid, "review", all_ok())
    with pytest.raises(ValueError, match="평가 기본사항"):
        service.save_engagement(u["kim"], pid, data | {"scope": "가" * 3000})


def test_issued_report_has_general_items_assessors_and_head(
    service: ProjectService,  # noqa: F811
) -> None:
    u = _users(service)
    service.set_institution(
        u["admin"],
        InstitutionProfile(
            name="가상기술평가원", head="홍길동", qualifications=[Qualification.INVENTION_ACT]
        ),
    )
    service.set_qualification(u["kim"], "기술가치평가사, 공학박사, 경력 8년")
    with pytest.raises(AuthorizationError):
        service.set_qualification(u["kim"], "남의 경력", username="choi")
    service.set_qualification(u["admin"], "변리사", username="choi")
    assert service.qualification("choi") == "변리사"
    pid = _ready(service, u["kim"])
    codes = _codes(service, u["kim"], pid)
    assert "REQ_QUALIFICATION" not in codes and "REQ_INSTITUTION_HEAD" not in codes
    service.pass_gate(u["lee"], pid, "review", all_ok())
    service.pass_gate(u["park"], pid, "approval")
    draft = service.issue(u["park"], pid)
    assert draft.issued_at is not None
    general = dict(map(tuple, _table(service, u["kim"], pid, "engagement")))  # type: ignore[arg-type]
    assert general["보고일"] == kst(draft.issued_at, "%Y-%m-%d")

    doc = docx.Document(io.BytesIO(service.report_docx(u["kim"], pid)))
    cells = [c.text for t in doc.tables for row in t.rows for c in row.cells]
    assert ENGAGEMENT["client"] in cells and kst(draft.issued_at, "%Y-%m-%d") in cells
    assert "기술가치평가사, 공학박사, 경력 8년" in cells
    assert "기술평가기관장" in cells and "홍길동" in cells
    body = "\n".join(p.text for p in doc.paragraphs)
    assert "제반 가정 및 제한조건" in body and "평가자의 적격성" in body
    assert "평가기관: 가상기술평가원" in body

    with zipfile.ZipFile(io.BytesIO(service.report_hwpx(u["kim"], pid))) as z:
        section = z.read("Contents/section0.xml").decode()
    assert "홍길동" in section and ENGAGEMENT["client"] in section

    # 발행 뒤에는 고칠 수 없고, 개정판은 기본사항을 이어받는다
    with pytest.raises(StateError, match="발행"):
        service.save_engagement(u["kim"], pid, ENGAGEMENT)
    new = service.create_revision(u["kim"], pid, "자료 반영")
    assert service.engagement(u["kim"], new).client == ENGAGEMENT["client"]


def test_engagement_and_qualification_forms(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    pid = service.create_project(u["kim"], "화면", date(2026, 12, 31), "in_kind_contribution")
    client = TestClient(create_app(service), follow_redirects=False)
    token = _login(client, "kim")
    html = client.get(f"/projects/{pid}").text
    assert 'id="engagement"' in html and "상법" in html and "의뢰자 (필수)" in html
    r = client.post(
        f"/projects/{pid}/engagement",
        data={
            "csrf": token,
            "client": "가상 출자자",
            "scope": "특허 제10-1111111호",
            "value_basis": "공정시장가치",
            "method_rationale": "보수적 하한을 위해 복수 방법 적용",
            "standards": "운영지침",
            "limitations": "첫째\r\n\r\n둘째",
        },
    )
    assert r.status_code == 303
    e = service.engagement(u["kim"], pid)
    assert e.client == "가상 출자자" and e.limitations == ["첫째", "둘째"]
    assert e.client_request == ""
    r = client.post("/account/qualification", data={"csrf": token, "qualification": "기술사"})
    assert r.status_code == 303 and service.qualification("kim") == "기술사"
    assert "기술사" in client.get("/account").text
    # 검토자 화면에서는 읽기만 한다
    reviewer = TestClient(create_app(service), follow_redirects=False)
    _login(reviewer, "lee")
    html = reviewer.get(f"/projects/{pid}").text
    assert 'name="client" maxlength="2000" value="가상 출자자" disabled' in html


def test_fill_engagement_helper_keeps_defaults(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    pid = service.create_project(u["kim"], "기본값", date(2026, 12, 31))
    fill_engagement(service, u["kim"], pid)
    e = service.engagement(u["kim"], pid)
    assert e.limitations == DEFAULT_LIMITATIONS and e.missing() == []
