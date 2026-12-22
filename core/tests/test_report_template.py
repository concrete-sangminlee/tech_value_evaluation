"""C5: 기관 보고서 양식(DOCX)과 발행 후 개정판."""

from __future__ import annotations

import io
import json
import re
from pathlib import Path

import docx
import pytest
from docx.shared import Pt
from fastapi.testclient import TestClient
from tve_engine.io import read_document

from tve_core.auth import Role
from tve_core.quality import all_ok
from tve_core.service import ProjectService, StateError
from tve_core.web.app import create_app

from .test_e1_security import fill_engagement
from .test_workbench import PASSWORD, _csrf, _login, service  # noqa: F401

EXAMPLE = Path(__file__).parents[2] / "engine" / "examples" / "ip_collateral_example.yaml"


def _template() -> bytes:
    d = docx.Document()
    d.sections[0].header.paragraphs[0].text = "가상평가법인 기술가치평가보고서"
    d.sections[0].footer.paragraphs[0].text = "대외비"
    d.styles["Normal"].font.name = "바탕"
    d.styles["Normal"].font.size = Pt(11)
    d.add_paragraph("견본 본문 — 보고서에 들어가면 안 된다")
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


@pytest.fixture
def svc(service: ProjectService) -> ProjectService:  # noqa: F811
    admin = service.create_user("admin", "관리자", PASSWORD, [Role.ADMIN])
    service.create_user("kim", "kim", PASSWORD, [Role.EVALUATOR], by=admin)
    service.create_user("lee", "lee", PASSWORD, [Role.REVIEWER], by=admin)
    service.create_user("park", "park", PASSWORD, [Role.APPROVER], by=admin)
    return service


def test_report_uses_institution_template(svc: ProjectService) -> None:
    from datetime import date

    admin, kim = svc.get_user("admin"), svc.get_user("kim")
    pid = svc.create_project(kim, "양식", date(2026, 12, 31))
    svc.set_input(kim, pid, read_document(EXAMPLE))
    svc.confirm_parameters(kim, pid)
    svc.run_valuation(kim, pid)
    svc.build_report(kim, pid)

    default = docx.Document(io.BytesIO(svc.report_docx(kim, pid)))
    with pytest.raises(Exception, match="관리자"):
        svc.set_report_template(kim, "t.docx", _template())
    with pytest.raises(ValueError, match="DOCX"):
        svc.set_report_template(admin, "t.docx", b"not docx")
    svc.set_report_template(admin, "기관양식.docx", _template())
    out = docx.Document(io.BytesIO(svc.report_docx(kim, pid)))
    header = [p.text for p in out.sections[0].header.paragraphs]
    assert "가상평가법인 기술가치평가보고서" in header and any("초안" in h for h in header)
    assert out.sections[0].footer.paragraphs[0].text == "대외비"
    assert out.styles["Normal"].font.name == "바탕"
    body = "\n".join(p.text for p in out.paragraphs)
    assert "견본 본문" not in body and "평가 대상" in body
    assert len(out.tables) == len(default.tables)
    svc.clear_report_template(admin)
    assert svc.report_template() is None


def test_revision_after_issue(svc: ProjectService) -> None:
    from datetime import date

    kim, lee, park = svc.get_user("kim"), svc.get_user("lee"), svc.get_user("park")
    pid = svc.create_project(kim, "개정 대상", date(2026, 12, 31))
    svc.upload(kim, pid, "기술설명서.txt", "회사명: 가상소재\n저온 합성 공정".encode())
    svc.set_input(kim, pid, read_document(EXAMPLE))
    svc.confirm_parameters(kim, pid)
    svc.run_valuation(kim, pid)
    fill_engagement(svc, kim, pid)
    report, _ = svc.build_report(kim, pid)
    for sec in report.sections:
        if sec.requires_evaluator or not sec.sentences:
            svc.add_sentence(kim, pid, sec.id, "평가자 작성 문장")
            svc.approve_section(kim, pid, sec.id)
    with pytest.raises(StateError, match="발행된 평가만"):
        svc.create_revision(kim, pid, "사유")
    svc.pass_gate(lee, pid, "review", all_ok())
    svc.pass_gate(park, pid, "approval")
    svc.issue(park, pid)

    with pytest.raises(ValueError, match="사유"):
        svc.create_revision(kim, pid, " ")
    new = svc.create_revision(kim, pid, "의뢰기업 추가 자료 반영")
    view = svc.project(kim, new)
    assert view.revision == 2 and view.revision_of == pid and "(개정 2)" in view.name
    assert len(svc.documents(kim, new)) == 1 and not view.locked
    draft, errors = svc.input_draft(kim, new)
    assert errors == [] and draft["meta"]["name"]
    statuses = {n["id"]: n["status"] for n in view.graph}
    assert statuses["documents"] == "done" and statuses["parameters"] == "pending"
    # 이전 판은 그대로 잠겨 있다
    assert svc.project(kim, pid).locked
    assert any(e.action == "project.revision" for e in svc.audit.events)

    client = TestClient(create_app(svc), follow_redirects=False)
    _login(client, "kim")
    assert "이전 판 보기" in client.get(f"/projects/{new}").text
    assert "개정판 만들기" in client.get(f"/projects/{pid}").text
    r = client.post(
        f"/projects/{pid}/revision",
        data={"csrf": _csrf(client, f"/projects/{pid}"), "reason": "재평가"},
    )
    # 같은 판에서 두 번째 개정판은 만들 수 없다: 원래 화면에 이유와 적은 사유를 보여 준다
    assert (
        r.status_code == 409
        and "재평가"
        in json.loads(
            re.search(r"data-fields='([^']*)'", r.text)[1]  # type: ignore[index]
        )[0]
    )
    assert len([p for p in svc.list_projects(kim) if p.revision_of == pid]) == 1
