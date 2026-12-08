"""Phase E1 보안 시정: 점검에서 확인된 공격을 재현하고 막히는지 확인한다."""

from __future__ import annotations

import io
import zipfile
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tve_engine.io import read_document

from tve_core.auth import AuthorizationError, Role, User
from tve_core.quality import all_ok
from tve_core.service import ProjectService, StateError
from tve_core.web.app import create_app

from .builders import make_docx
from .conftest_engine import EXAMPLE
from .test_workbench import PASSWORD, _csrf, _login, service  # noqa: F401


def _users(svc: ProjectService) -> dict[str, User]:
    admin = svc.create_user("admin", "관리자", PASSWORD, [Role.ADMIN])
    spec = {
        "kim": [Role.EVALUATOR],
        "choi": [Role.EVALUATOR],
        "dual": [Role.EVALUATOR, Role.REVIEWER],
        "lee": [Role.REVIEWER],
        "park": [Role.APPROVER],
        "both": [Role.REVIEWER, Role.APPROVER],
    }
    users = {"admin": admin}
    for name, roles in spec.items():
        users[name] = svc.create_user(name, name, PASSWORD, roles, by=admin)
    return users


def _ready(svc: ProjectService, author: User, doc: bytes | None = None) -> str:
    pid = svc.create_project(author, "보안 점검", date(2026, 12, 31))
    if doc is not None:
        svc.upload(author, pid, "a.txt", doc)
    assert svc.set_input(author, pid, read_document(EXAMPLE)) == []
    svc.confirm_parameters(author, pid)
    svc.run_valuation(author, pid)
    _report(svc, author, pid)
    return pid


ENGAGEMENT = {
    "client": "가상기술 주식회사",
    "client_request": "IP 담보대출 심사용 기술가치 산정",
    "scope": "특허 제10-0000000호 (시험용 가상 특허)",
    "method_rationale": "거래사례가 부족하여 수익접근법을 적용함",
}


def fill_engagement(svc: ProjectService, author: User, pid: str) -> None:
    """보고서 필수 기재사항(평가 기본사항)을 채운다. 나머지는 목적별 기본값."""
    data = svc.engagement(author, pid).model_dump()
    data.update(ENGAGEMENT)
    svc.save_engagement(author, pid, data)


def _report(svc: ProjectService, author: User, pid: str) -> None:
    """LLM 없이 만든 초안은 서술 섹션이 비어 있다: 평가자가 직접 채운다."""
    fill_engagement(svc, author, pid)
    _, qa = svc.build_report(author, pid)
    for issue in qa.errors:
        if issue.code == "EMPTY_SECTION" and issue.section_id:
            svc.add_sentence(author, pid, issue.section_id, "평가자가 검토하여 작성한 문장이다.")
    draft = svc.latest_report(author, pid)[1]  # type: ignore[index]
    for section in draft.sections:
        if section.requires_evaluator:
            svc.approve_section(author, pid, section.id)


def test_s2_non_member_cannot_write_even_with_extra_roles(
    service: ProjectService,  # noqa: F811
) -> None:
    u = _users(service)
    pid = _ready(service, u["kim"])
    # 검토 역할 덕분에 열람은 되지만, 참여하지 않았으니 평가자 작업은 못 한다
    assert service.project(u["dual"], pid).id == pid
    for action in (
        lambda: service.set_input(u["dual"], pid, read_document(EXAMPLE)),
        lambda: service.confirm_parameters(u["dual"], pid),
        lambda: service.run_valuation(u["dual"], pid),
        lambda: service.build_report(u["dual"], pid),
        lambda: service.upload(u["dual"], pid, "a.txt", b"x"),
        lambda: service.set_terms(u["dual"], pid, ["x"]),
        lambda: service.run_analysis(u["dual"], pid),
    ):
        with pytest.raises(AuthorizationError, match="참여"):
            action()


def test_s1_separation_of_duties_covers_members_editors_and_reviewer(
    service: ProjectService,  # noqa: F811
) -> None:
    u = _users(service)
    pid = _ready(service, u["kim"])
    # 참여자로 추가된 겸임자가 입력을 고치면 검토할 수 없다
    service.set_member(u["kim"], pid, "dual", add=True)
    with pytest.raises(AuthorizationError, match="직무 분리"):
        service.pass_gate(u["dual"], pid, "review", all_ok())
    # 참여자에서 빠져도 수정 기록이 남아 있으면 여전히 안 된다
    service.save_input_section(
        u["dual"], pid, service.input_draft(u["dual"], pid)[0], {"x": "메모"}, "basics"
    )
    service.set_member(u["kim"], pid, "dual", add=False)
    service.confirm_parameters(u["kim"], pid)
    service.run_valuation(u["kim"], pid)
    _report(service, u["kim"], pid)
    with pytest.raises(AuthorizationError, match="직무 분리"):
        service.pass_gate(u["dual"], pid, "review", all_ok())

    # 검토·승인을 함께 가진 사람이 검토하면, 같은 사람이 승인·발행할 수 없다
    service.pass_gate(u["both"], pid, "review", all_ok())
    with pytest.raises(AuthorizationError, match="검토한 사람"):
        service.pass_gate(u["both"], pid, "approval")
    service.pass_gate(u["park"], pid, "approval")
    with pytest.raises(AuthorizationError):
        service.issue(u["both"], pid)
    with pytest.raises(AuthorizationError):
        service.issue(u["kim"], pid)  # 승인 역할 없음
    assert service.issue(u["park"], pid).status == "issued"


def test_s7_s12_lockout_shared_in_db_and_typed_password_not_logged(
    service: ProjectService,  # noqa: F811
) -> None:
    _users(service)
    for _ in range(5):
        assert service.login("kim", "wrong-password")[0] is None
    # 다른 프로세스(새 서비스 객체)에서도 잠금이 유지된다
    other = ProjectService(service.settings)
    assert other.login("kim", PASSWORD) == (None, "locked")

    secret_typed_as_username = "Sup3r-Secret-Pa55"
    service.login(secret_typed_as_username, "x")
    text = " ".join(f"{e.actor} {e.data}" for e in service.audit.events)
    assert secret_typed_as_username not in text
    assert any(e.actor.startswith("unknown:") for e in service.audit.events)


def test_s8_delete_requires_whole_revision_family(
    service: ProjectService,  # noqa: F811
) -> None:
    u = _users(service)
    pid = _ready(service, u["kim"], "회사명: 사본테스트\n본문".encode())
    service.pass_gate(u["lee"], pid, "review", all_ok())
    service.pass_gate(u["park"], pid, "approval")
    service.issue(u["park"], pid)
    rev = service.create_revision(u["kim"], pid, "오기 정정")
    assert service.revision_family(rev) == [pid, rev]
    with pytest.raises(ValueError, match="판이 2개"):
        service.delete_project(u["admin"], pid, "의뢰기업 요청")
    counts = service.delete_project(u["admin"], rev, "의뢰기업 요청", include_revisions=True)
    assert counts["documents"] == 2
    assert service.list_projects(u["admin"]) == []


def test_s9_unauthenticated_body_is_not_parsed_and_size_is_capped(
    service: ProjectService,  # noqa: F811
) -> None:
    _users(service)
    client = TestClient(create_app(service), follow_redirects=False)
    # 세션 없음: 본문을 읽기 전에 거부
    r = client.post("/projects/x/documents", files={"file": ("a.bin", b"x" * 1024)})
    assert r.status_code == 403
    # 로그인 페이지에서 CSRF를 받아도 로그인 전에는 업로드 본문을 해석하지 않는다
    token = _csrf(client, "/login")
    r = client.post(
        "/projects/x/documents", data={"csrf": token}, files={"file": ("a.bin", b"x" * 1024)}
    )
    assert r.status_code in (303, 401) and "/login" in r.headers.get("location", "/login")
    # 크기 상한
    r = client.post("/login", content=b"x", headers={"content-length": str(200 * 1024 * 1024)})
    assert r.status_code == 413


def _docx_with_external_image() -> bytes:
    src = make_docx("양식", ["본문"])
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(src)) as zin, zipfile.ZipFile(out, "w") as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "word/_rels/document.xml.rels":
                data = data.replace(
                    b"</Relationships>",
                    b'<Relationship Id="rIdX" Type="http://schemas.openxmlformats.org/'
                    b'officeDocument/2006/relationships/image" '
                    b'Target="http://attacker.example/p.png" TargetMode="External"/>'
                    b"</Relationships>",
                )
            zout.writestr(item, data)
    return out.getvalue()


def test_s10_template_upload_rejects_external_links(
    service: ProjectService,  # noqa: F811
) -> None:
    u = _users(service)
    with pytest.raises(ValueError, match="외부 연결"):
        service.set_report_template(u["admin"], "t.docx", _docx_with_external_image())
    with pytest.raises(ValueError):
        service.set_report_template(u["admin"], "t.docx", b"not a zip")
    service.set_report_template(u["admin"], "t.docx", make_docx("양식", ["본문"]))


def test_s11_s13_control_chars_history_and_lock(
    service: ProjectService,  # noqa: F811
    tmp_path: Path,
) -> None:
    u = _users(service)
    pid = _ready(service, u["kim"])
    draft = service.latest_report(u["kim"], pid)[1]  # type: ignore[index]
    section = next(s for s in draft.sections if any(not x.clause for x in s.sentences))
    target = next(x for x in section.sentences if not x.clause)
    original = target.text
    service.edit_sentence(u["kim"], pid, target.id, "고친\x01 문장\x0b입니다")
    draft = service.latest_report(u["kim"], pid)[1]  # type: ignore[index]
    edited = next(x for _, x in draft.sentences() if x.id == target.id)
    assert edited.text == "고친 문장입니다" and edited.previous == [original]
    ev = [e for e in service.audit.events if e.action == "report.edit"][-1]
    assert "before_sha256" in ev.data and "고친" not in str(ev.data)
    # 내보내기가 깨지지 않는다
    assert service.report_docx(u["kim"], pid)[:2] == b"PK"
    assert service.report_hwpx(u["kim"], pid)[:2] == b"PK"

    # 근거 메모만 바꿔도 확정이 풀린다 (검토 전에 다시 확인)
    data, _ = service.input_draft(u["kim"], pid)
    service.save_input_section(u["kim"], pid, data, {"discount": "새 근거"}, "discount")
    with pytest.raises(StateError):
        service.run_valuation(u["kim"], pid)

    # 로그아웃 기록
    client = TestClient(create_app(service), follow_redirects=False)
    _login(client, "kim")
    client.post("/logout", data={"csrf": _csrf(client, "/")})
    assert "auth.logout" in {e.action for e in service.audit.events}
