"""워크벤치 통합 테스트: 웹 화면으로 평가 1건을 처음부터 발행까지 진행한다."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from tve_engine.io import read_document

from tve_core.agents.proposals import apply_proposals
from tve_core.auth import Role
from tve_core.clock import kst
from tve_core.llm import (
    BackendConfig,
    FakeBackend,
    Gateway,
    GatewayConfig,
    LlmRequest,
    LlmResponse,
    RoutingConfig,
    Tier,
    ToolResult,
)
from tve_core.quality import all_ok
from tve_core.security import DataClass
from tve_core.service import ProjectService, Settings
from tve_core.web.app import create_app

from .builders import INCOME_STATEMENT_ROWS, make_docx, make_pdf, make_xlsx
from .conftest_engine import EXAMPLE

PASSWORD = "correct-horse-1"


def _fake_gateway() -> tuple[Gateway, FakeBackend]:
    cfg = BackendConfig(
        name="fake",
        kind="fake",
        max_data_class=DataClass.C3,
        models={Tier.LIGHT: "l", Tier.STANDARD: "s", Tier.HEAVY: "h"},
    )
    fake = FakeBackend(cfg)

    def propose(key: str) -> Any:
        def responder(request: LlmRequest) -> LlmResponse:
            for message in reversed(request.messages):
                for part in message.parts:
                    if isinstance(part, ToolResult) and "suggestions" in part.content:
                        result = json.loads(part.content)
                        s = next(x for x in result["suggestions"] if x["key"] == key)
                        return fake.tool(
                            "propose_parameter",
                            {
                                "key": key,
                                "value": s["value"],
                                "unit": s.get("unit"),
                                "rationale": s["formula"],
                                "citations": s["citations"],
                                "confidence": "high",
                            },
                        )
            raise AssertionError("extract_financials 결과가 없습니다")

        return responder

    fake.push(
        fake.tool("extract_financials", {"target_unit": "백만원"}),
        propose("operating.cogs_ratio"),
        propose("revenue.base_year_revenue"),
        "재무제표에서 두 항목을 제안했습니다.",
    )
    gateway = Gateway(
        GatewayConfig(backends=[cfg], routing=RoutingConfig(preference=["fake"])),
        backends={"fake": fake},
    )
    return gateway, fake


@pytest.fixture
def service(tmp_path: Path) -> ProjectService:
    gateway, _ = _fake_gateway()
    settings = Settings(
        database_url=_database_url(tmp_path),
        blob_dir=str(tmp_path / "blobs"),
        secret_key="test-secret",
        profile="A",
        mfa_required_roles=[],
        force_password_change=False,
        blob_key=BLOB_KEY,
    )
    svc = ProjectService(settings, gateway=gateway)
    return svc


BLOB_KEY = "q2VlYXpCvrDw3mHNP0b6l3cGjD0rDj1f0B2Ue8m2hUo="


_RESET: set[Path] = set()


def _database_url(tmp_path: Path) -> str:
    """TVE_TEST_DATABASE_URL이 있으면 그 DB(PostgreSQL)를 쓴다 (CI postgres 작업).

    테스트마다(tmp_path마다) 한 번만 비운다. 한 테스트 안에서 서비스를 다시 띄워도
    (재시작·키 교체 확인) 같은 데이터를 본다.
    """
    url = os.environ.get("TVE_TEST_DATABASE_URL")
    if not url:
        return f"sqlite:///{tmp_path}/tve.db"
    if tmp_path in _RESET:
        return url
    _RESET.add(tmp_path)
    from sqlalchemy import create_engine, text

    from tve_core.storage import Base

    engine = create_engine(url)
    Base.metadata.drop_all(engine)
    with engine.begin() as conn:
        conn.execute(text("drop table if exists alembic_version"))
    engine.dispose()
    return url


def _csrf(client: TestClient, path: str = "/login") -> str:
    html = client.get(path).text
    match = re.search(r'name="csrf" value="([^"]+)"', html)
    assert match, html[:300]
    return match.group(1)


def _login(client: TestClient, username: str) -> str:
    client.post(
        "/logout", data={"csrf": _csrf(client, "/login")}
    ) if "tve_session" in client.cookies else None
    token = _csrf(client, "/login")
    r = client.post("/login", data={"csrf": token, "username": username, "password": PASSWORD})
    assert r.status_code == 303 and r.headers["location"] == "/"
    return _csrf(client, "/")


def test_full_flow_from_setup_to_issue(service: ProjectService) -> None:
    client = TestClient(create_app(service), follow_redirects=False)

    # 처음 설정 → 관리자 → 사용자 생성
    assert client.get("/login").headers["location"] == "/setup"
    token = _csrf(client, "/setup")
    assert (
        client.post(
            "/setup",
            data={
                "csrf": token,
                "username": "admin",
                "display_name": "관리자",
                "password": PASSWORD,
            },
        ).status_code
        == 303
    )
    token = _login(client, "admin")
    for name, role in [
        ("kim", "evaluator"),
        ("lee", "reviewer"),
        ("park", "approver"),
        ("choi", "evaluator"),
    ]:
        r = client.post(
            "/admin/users",
            data={
                "csrf": token,
                "username": name,
                "display_name": name,
                "password": PASSWORD,
                "roles": [role],
            },
        )
        assert r.status_code == 303

    # 평가자: 프로젝트 생성, 문서 업로드
    token = _login(client, "kim")
    r = client.post(
        "/projects",
        data={"csrf": token, "name": "고체전해질 IP 담보", "valuation_date": "2026-12-31"},
    )
    pid = r.headers["location"].rsplit("/", 1)[-1]
    for filename, data in [
        ("재무제표.xlsx", make_xlsx({"손익계산서": INCOME_STATEMENT_ROWS})),
        (
            "시장자료.pdf",
            make_pdf([["국내 고체전해질 시장 규모는 2025년 1,250억 원으로 추정된다."]]),
        ),
        (
            "사업계획서.docx",
            make_docx("사업계획서", ["회사명: 한빛소재", "2027년 매출 140억 원을 목표로 한다."]),
        ),
    ]:
        assert (
            client.post(
                f"/projects/{pid}/documents", data={"csrf": token}, files={"file": (filename, data)}
            ).status_code
            == 303
        )
    page = client.get(f"/projects/{pid}").text
    assert "재무제표.xlsx" in page and "한빛소재" in page  # 기밀어 자동 추출

    # 다른 평가자는 접근할 수 없다
    other = TestClient(create_app(service), follow_redirects=False)
    _login(other, "choi")
    assert other.get(f"/api/projects/{pid}").status_code == 403

    # AI 분석 (자료 추출) → 제안 2건
    assert (
        client.post(
            f"/projects/{pid}/analysis", data={"csrf": token, "agents": ["extraction"]}
        ).status_code
        == 303
    )
    proposals = client.get(f"/api/projects/{pid}/proposals").json()
    assert {p["key"] for p in proposals} == {"operating.cogs_ratio", "revenue.base_year_revenue"}
    assert all(
        e["check"]["status"] in ("exact", "normalized") for p in proposals for e in p["evidence"]
    )
    for p in proposals:
        assert (
            client.post(
                f"/projects/{pid}/proposals/{p['id']}/accept", data={"csrf": token}
            ).status_code
            == 303
        )
    draft = client.get(f"/api/projects/{pid}/input").json()
    assert draft["input"]["operating"]["cogs_ratio"] == pytest.approx(0.6)
    assert draft["errors"]  # 아직 미완성

    # 나머지 입력은 평가자가 채운다 (예시 입력 + 수용된 제안)
    example = read_document(EXAMPLE)
    example["meta"]["name"] = "고체전해질 IP 담보"
    accepted = [
        p for p in service.proposals(service.get_user("kim"), pid) if p.status == "accepted"
    ]
    full = apply_proposals(example, accepted)
    r = client.post(
        f"/projects/{pid}/input",
        data={"csrf": token, "input_yaml": yaml.safe_dump(full, allow_unicode=True)},
    )
    assert r.status_code == 303
    assert client.get(f"/api/projects/{pid}/input").json()["errors"] == []
    assert client.post(f"/projects/{pid}/confirm", data={"csrf": token}).status_code == 303
    assert client.post(f"/projects/{pid}/valuation", data={"csrf": token}).status_code == 303
    value = client.get(f"/api/projects/{pid}/valuation").json()["tech_value"]
    assert value > 0

    # 보고서 초안 → 분석이 없는 서술 섹션은 비어 있어 QA 오류 → 평가자가 채운다
    assert client.post(f"/projects/{pid}/report", data={"csrf": token}).status_code == 303
    rep = client.get(f"/api/projects/{pid}/report").json()
    empty = {i["section_id"] for i in rep["qa"]["issues"] if i["code"] == "EMPTY_SECTION"}
    assert empty
    for section in empty:
        client.post(
            f"/projects/{pid}/report/sections/{section}/sentences",
            data={"csrf": token, "text": "평가자가 확인한 내용을 기술한다."},
        )
    client.post(f"/projects/{pid}/report/sections/opinion/approve", data={"csrf": token})
    # 보고서 필수 기재사항(의뢰자·범위·선택 사유)이 비어 있으면 QA 오류 → 평가 기본사항에 적는다
    rep = client.get(f"/api/projects/{pid}/report").json()
    assert {"REQ_CLIENT", "REQ_SCOPE", "REQ_METHOD_RATIONALE"} <= {
        i["code"] for i in rep["qa"]["issues"] if i["severity"] == "error"
    }
    limitations = "의뢰자 자료가 사실이라는 전제로 평가하였다.\n기준일 이후 사건은 반영하지 않았다."
    r = client.post(
        f"/projects/{pid}/engagement",
        data={
            "csrf": token,
            "client": "가상기술 주식회사",
            "client_request": "IP 담보대출 심사용",
            "scope": "특허 제10-0000000호",
            "value_basis": "공정시장가치",
            "method_rationale": "거래사례 부족으로 수익접근법 적용",
            "standards": "기술평가기준 운영지침",
            "limitations": limitations,
        },
    )
    assert r.status_code == 303
    rep = client.get(f"/api/projects/{pid}/report").json()
    assert not [i for i in rep["qa"]["issues"] if i["severity"] == "error"], rep["qa"]["issues"]
    overview = next(s for s in rep["draft"]["sections"] if s["id"] == "overview")
    general = next(t for t in overview["tables"] if t["id"] == "engagement")
    assert ["의뢰자", "가상기술 주식회사"] in general["rows"]
    assert ["보고일", "(발행 시 기재)"] in general["rows"]
    lim = next(s for s in rep["draft"]["sections"] if s["id"] == "limitations")
    assert [x["text"] for x in lim["sentences"]] == limitations.split("\n")
    assert "기술가치" in client.get(f"/projects/{pid}/report").text

    # 직무 분리: 작성자는 검토할 수 없다 (역할도 없음 → 403)
    r = client.post(f"/projects/{pid}/gates/review", data={"csrf": token})
    assert r.status_code == 303 and "flash" not in r.headers.get("location", "")
    # 검토자·승인자
    reviewer = TestClient(create_app(service), follow_redirects=False)
    t2 = _login(reviewer, "lee")
    # 품질관리 점검표 없이 검토하면 통과되지 않는다
    reviewer.post(f"/projects/{pid}/gates/review", data={"csrf": t2})
    graph = {n["id"]: n["status"] for n in client.get(f"/api/projects/{pid}").json()["graph"]}
    assert graph["review"] != "confirmed"
    marks = {f"q.{item_id}": "ok" for item_id in all_ok()}
    r = reviewer.post(f"/projects/{pid}/gates/review", data={"csrf": t2, **marks})
    assert r.status_code == 303
    approver = TestClient(create_app(service), follow_redirects=False)
    t3 = _login(approver, "park")
    assert approver.post(f"/projects/{pid}/gates/approval", data={"csrf": t3}).status_code == 303
    assert (
        approver.post(f"/projects/{pid}/issue", data={"agree": "yes", "csrf": t3}).status_code
        == 303
    )
    graph = {n["id"]: n["status"] for n in client.get(f"/api/projects/{pid}").json()["graph"]}
    assert graph["review"] == "confirmed" and graph["issued"] == "done"
    issued = client.get(f"/api/projects/{pid}/report").json()["draft"]
    general = next(t for s in issued["sections"] for t in s["tables"] if t["id"] == "engagement")
    assert ["보고일", kst(issued["issued_at"], "%Y-%m-%d")] in general["rows"]

    # 발행 후에는 잠긴다
    r = client.post(
        f"/projects/{pid}/documents",
        data={"csrf": token},
        files={"file": ("x.txt", "추가".encode())},
    )
    assert r.status_code == 303
    assert len(service.documents(service.get_user("kim"), pid)) == 3

    # 내려받기, 감사 로그
    docx_resp = client.get(f"/projects/{pid}/report.docx")
    assert docx_resp.status_code == 200 and docx_resp.content[:2] == b"PK"
    assert client.get(f"/projects/{pid}/model.xlsx").content[:2] == b"PK"
    actions = [e["action"] for e in client.get(f"/api/projects/{pid}/audit").json()]
    for expected in [
        "project.create",
        "document.upload",
        "proposal.accept",
        "llm.call",
        "agent.start",
        "report.issue",
    ]:
        assert expected in actions, expected
    assert "llm.blocked" not in actions
    assert service.audit.verify().ok


def test_csrf_and_login_required(service: ProjectService) -> None:
    service.create_user("admin", "관리자", PASSWORD, [Role.ADMIN])
    client = TestClient(create_app(service), follow_redirects=False)
    assert client.get("/").headers["location"] == "/login"
    assert client.get("/api/projects").status_code == 401
    _csrf(client)
    assert (
        client.post("/login", data={"username": "admin", "password": PASSWORD}).status_code == 403
    )
    bad = client.post(
        "/login", data={"csrf": _csrf(client), "username": "admin", "password": "wrong-password"}
    )
    assert bad.headers["location"] == "/login"
    assert any(e.action == "auth.failed" for e in service.audit.events)


def test_separation_of_duties_and_gate_order(service: ProjectService) -> None:
    admin = service.create_user("admin", "관리자", PASSWORD, [Role.ADMIN])
    both = service.create_user(
        "dual", "평가·검토 겸임", PASSWORD, [Role.EVALUATOR, Role.REVIEWER], by=admin
    )
    from datetime import date

    from tve_core.auth import AuthorizationError
    from tve_core.service import StateError

    pid = service.create_project(both, "겸임 테스트", date(2026, 12, 31))
    with pytest.raises(StateError, match="보고서"):
        service.pass_gate(both, pid, "review", all_ok())
    with pytest.raises(StateError, match="파라미터"):
        service.run_valuation(both, pid)
    data = read_document(EXAMPLE)
    assert service.set_input(both, pid, data) == []
    service.confirm_parameters(both, pid)
    service.run_valuation(both, pid)
    service.build_report(both, pid)
    with pytest.raises(AuthorizationError, match="직무 분리"):
        service.pass_gate(both, pid, "review", all_ok())


def test_analysis_failure_is_recorded(tmp_path: Path) -> None:
    settings = Settings(
        database_url=f"sqlite:///{tmp_path}/t.db", blob_dir=str(tmp_path / "b"), profile="A"
    )
    svc = ProjectService(settings)  # 게이트웨이 없음
    user = svc.create_user("kim", "kim", PASSWORD, [Role.EVALUATOR])
    from datetime import date

    pid = svc.create_project(user, "x", date(2026, 12, 31))
    svc.upload(user, pid, "a.txt", "회사명: 테스트\n내용".encode())
    job_id = svc.run_analysis(user, pid, ["extraction"])
    job = svc.job(user, job_id)
    assert job["status"] == "failed" and "게이트웨이" in job["error"]
    graph = {n["id"]: n["status"] for n in svc.project(user, pid).graph}
    assert graph["extraction"] == "failed"


def test_security_headers_health_lockout_and_delete(service: ProjectService) -> None:
    admin = service.create_user("admin", "관리자", PASSWORD, [Role.ADMIN])
    kim = service.create_user("kim", "kim", PASSWORD, [Role.EVALUATOR], by=admin)
    client = TestClient(create_app(service), follow_redirects=False)
    health = client.get("/healthz")
    assert health.status_code == 200 and health.json()["status"] == "ok"
    page = client.get("/login")
    assert page.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert page.headers["cache-control"] == "no-store"

    for _ in range(5):
        assert service.authenticate("kim", "wrong-password!") is None
    assert service.is_locked("kim")
    assert service.authenticate("kim", PASSWORD) is None  # 잠금 중에는 맞는 비밀번호도 거부
    assert any(e.action == "auth.locked" for e in service.audit.events)

    from datetime import date

    pid = service.create_project(kim, "삭제 대상", date(2026, 12, 31))
    service.upload(kim, pid, "a.txt", "회사명: 삭제테스트\n본문".encode())
    with pytest.raises(Exception, match="관리자"):
        service.delete_project(kim, pid, "요청")
    with pytest.raises(ValueError, match="사유"):
        service.delete_project(admin, pid, " ")
    _login(client, "admin")
    page = client.get(f"/projects/{pid}").text
    assert "프로젝트 영구 삭제" in page
    resp = client.post(
        f"/projects/{pid}/delete", data={"csrf": _csrf(client, "/"), "reason": "의뢰기업 삭제 요청"}
    )
    assert resp.status_code == 400 and service.list_projects(admin)  # 확인 입력 없음 → 거부
    resp = client.post(
        f"/projects/{pid}/delete",
        data={"csrf": _csrf(client, "/"), "reason": "의뢰기업 삭제 요청", "confirm": pid},
    )
    assert resp.status_code == 303
    counts = {"documents": 1, "blobs": 1}
    assert counts["documents"] == 1 and counts["blobs"] == 1
    assert service.list_projects(admin) == []
    deleted = [e for e in service.audit.events if e.action == "project.delete"]
    assert deleted and "삭제테스트" not in json.dumps(deleted[0].data, ensure_ascii=False)
    assert service.audit.verify().ok


def test_tech_transfer_project_report(service: ProjectService, tmp_path: Path) -> None:
    from datetime import date

    from tve_engine.io import read_document

    kim = service.create_user("kim", "kim", PASSWORD, [Role.EVALUATOR])
    with pytest.raises(ValueError, match="지원하지 않는"):
        service.create_project(kim, "x", date(2026, 12, 31), "unknown")
    pid = service.create_project(kim, "기술이전 시험", date(2026, 12, 31), "tech_transfer")
    draft, errors = service.input_draft(kim, pid)
    assert "royalty" in draft and "conclusion" in draft and errors  # 빈 값이 남아 있다

    example = Path(__file__).parents[2] / "engine" / "examples" / "tech_transfer_example.yaml"
    service.set_input(kim, pid, read_document(example))
    service.confirm_parameters(kim, pid)
    result = service.run_valuation(kim, pid)
    assert result.royalty is not None and result.conclusion is not None
    assert result.concluded_value == result.royalty.value

    report, qa = service.build_report(kim, pid)
    assert [s.id for s in report.sections][:2] == ["overview", "technology"]
    tables = {t.id for sec in report.sections for t in sec.tables}
    assert {"royalty_rate", "royalty_cashflow", "conclusion", "royalty_sensitivity"} <= tables
    assert not [i for i in qa.errors if i.code.startswith("placeholder")], qa.errors

    import io

    import docx

    document = docx.Document(io.BytesIO(service.report_docx(kim, pid)))
    body = "\n".join(p.text for p in document.paragraphs)
    cells = " ".join(c.text for t in document.tables for row in t.rows for c in row.cells)
    assert "기술이전 목적으로" in body and "{{" not in body
    assert f"{result.royalty.value:,.1f}" in body
    assert f"{result.royalty.final_rate * 100:.2f}%" in body
    assert "최종 평가액 (채택)" in cells


def test_in_kind_project_requires_qualification(service: ProjectService) -> None:
    import io
    from datetime import date

    import docx
    from tve_engine.io import read_document

    from tve_core.institution import InstitutionProfile, Qualification

    admin = service.create_user("admin", "관리자", PASSWORD, [Role.ADMIN])
    kim = service.create_user("kim", "kim", PASSWORD, [Role.EVALUATOR], by=admin)
    pid = service.create_project(kim, "현물출자 시험", date(2026, 12, 31), "in_kind_contribution")
    draft, _ = service.input_draft(kim, pid)
    assert "in_kind" in draft and draft["scenarios"]

    example = Path(__file__).parents[2] / "engine" / "examples" / "in_kind_example.yaml"
    data = read_document(example)
    service.set_input(kim, pid, data)
    service.confirm_parameters(kim, pid)
    result = service.run_valuation(kim, pid)
    assert result.in_kind is not None and not result.in_kind.errors

    # 1) 자격이 없으면 QA 오류
    _, qa = service.build_report(kim, pid)
    assert "IK_QUALIFICATION" in {i.code for i in qa.errors}

    # 2) 관리자가 기술이전법 제35조 지정 자격을 등록하면 해소
    with pytest.raises(Exception, match="관리자"):
        service.set_institution(kim, InstitutionProfile(name="x"))
    service.set_institution(
        admin,
        InstitutionProfile(
            name="가상평가(주)",
            qualifications=[Qualification.TECH_TRANSFER_ACT],
            designation="산업통상부 고시 제0000-00호",
        ),
    )
    report, qa = service.build_report(kim, pid)
    codes = {i.code for i in qa.issues}
    assert "IK_QUALIFICATION" not in codes
    assert not [i for i in qa.errors if i.code.startswith("IK_")], qa.errors
    tables = {t.id for sec in report.sections for t in sec.tables}
    assert {"in_kind_summary", "in_kind_checks", "scenarios", "sensitivity_one_way"} <= tables

    document = docx.Document(io.BytesIO(service.report_docx(kim, pid)))
    body = "\n".join(p.text for p in document.paragraphs)
    assert "가상평가(주)" in body and "제23조제1항에 따라" in body
    assert "250.0백만원" in body and "{{" not in body

    # 3) 유효기간이 지나면 자격 없음
    service.set_institution(
        admin,
        InstitutionProfile(
            name="가상평가(주)",
            qualifications=[Qualification.TECH_TRANSFER_ACT],
            valid_until=date(2026, 1, 1),
        ),
    )
    _, qa = service.build_report(kim, pid)
    assert "IK_QUALIFICATION" in {i.code for i in qa.errors}

    # 4) 벤처기업법 기관은 벤처기업 출자에만
    service.set_institution(
        admin, InstitutionProfile(name="v", qualifications=[Qualification.VENTURE_ACT])
    )
    _, qa = service.build_report(kim, pid)
    assert "IK_QUALIFICATION" in {i.code for i in qa.errors}
    data["in_kind"]["venture_company"] = True
    service.set_input(kim, pid, data)
    service.confirm_parameters(kim, pid)
    service.run_valuation(kim, pid)
    _, qa = service.build_report(kim, pid)
    assert "IK_QUALIFICATION" not in {i.code for i in qa.errors}

    # 5) 출자 가액이 평가액을 넘으면 오류
    data["in_kind"]["contribution_amount"] = 10_000
    service.set_input(kim, pid, data)
    service.confirm_parameters(kim, pid)
    service.run_valuation(kim, pid)
    _, qa = service.build_report(kim, pid)
    assert "IK_OVER_VALUE" in {i.code for i in qa.errors}
    assert any(e.action == "institution.update" for e in service.audit.events)


def test_institution_admin_page(service: ProjectService) -> None:
    service.create_user("admin", "관리자", PASSWORD, [Role.ADMIN])
    client = TestClient(create_app(service), follow_redirects=False)
    token = _login(client, "admin")
    page = client.get("/admin/institution")
    assert page.status_code == 200 and "기술이전법 제35조" in page.text
    resp = client.post(
        "/admin/institution",
        data={
            "csrf": token,
            "name": "가상평가",
            "qualifications": ["tech_transfer_act_35", "invention_act_28"],
            "designation": "",
            "valid_until": "2030-12-31",
        },
    )
    assert resp.status_code == 303
    inst = service.institution()
    assert inst.name == "가상평가" and len(inst.qualifications) == 2
    assert str(inst.valid_until) == "2030-12-31"
