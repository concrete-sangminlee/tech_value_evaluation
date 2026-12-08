"""Phase E3b: 반려, 자료 삭제·원본 내려받기, 감사자 화면, 한국어 오류, 2단계 인증 QR."""

from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient
from tve_engine.io import read_document

from tve_core.auth import AuthorizationError, Role
from tve_core.quality import all_ok
from tve_core.service import NotFoundError, ProjectService, StateError
from tve_core.web.app import create_app

from .conftest_engine import EXAMPLE
from .test_e1_security import _ready, _users
from .test_workbench import PASSWORD, _csrf, _login, service  # noqa: F401


def test_return_to_evaluator_resets_gates(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    pid = _ready(service, u["kim"])
    service.pass_gate(u["lee"], pid, "review", all_ok())
    service.pass_gate(u["park"], pid, "approval")
    # 승인 뒤에 다시 검토하면 승인이 조용히 풀리므로 막는다
    with pytest.raises(StateError, match="반려"):
        service.pass_gate(u["lee"], pid, "review", all_ok())
    with pytest.raises(AuthorizationError):
        service.return_to_evaluator(u["kim"], pid, "의견")
    with pytest.raises(ValueError, match="사유"):
        service.return_to_evaluator(u["park"], pid, "  ")
    service.return_to_evaluator(u["park"], pid, "할인율 근거 보완 필요")
    statuses = {n["id"]: n["status"] for n in service.project(u["kim"], pid).graph}
    assert statuses["review"] == "pending" and statuses["approval"] == "pending"
    comments = service.review_comments(u["kim"], pid)
    assert comments[-1]["text"] == "할인율 근거 보완 필요" and comments[-1]["role"] == "승인자"
    event = next(e for e in service.audit.events if e.action == "gate.return")
    # 감사 기록에는 의견 원문을 남기지 않는다 (기밀일 수 있음)
    assert "할인율" not in str(event.data) and "comment_sha256" in event.data
    with pytest.raises(Exception, match="승인"):
        service.issue(u["park"], pid)
    # 반려한 승인자도 다시 검토를 거친 뒤에는 승인할 수 있다
    service.pass_gate(u["lee"], pid, "review", all_ok())
    service.pass_gate(u["park"], pid, "approval")


def test_return_via_web_and_comments_shown(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    pid = _ready(service, u["kim"])
    client = TestClient(create_app(service), follow_redirects=False)
    _login(client, "lee")
    r = client.post(
        f"/projects/{pid}/return",
        data={"csrf": _csrf(client, f"/projects/{pid}"), "comment": "시장 규모 출처 확인"},
    )
    assert r.status_code == 303
    client = TestClient(create_app(service), follow_redirects=False)
    _login(client, "kim")
    assert "시장 규모 출처 확인" in client.get(f"/projects/{pid}").text


def test_document_download_and_delete(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    pid = service.create_project(u["kim"], "자료", date(2026, 12, 31))
    raw = "회사명: 가상소재\n저온 합성".encode()
    doc = service.upload(u["kim"], pid, "기술 설명서.txt", raw)
    with pytest.raises(StateError, match="이미 올렸"):
        service.upload(u["kim"], pid, "사본.txt", raw)
    keep = service.upload(u["kim"], pid, "시장자료.txt", "시장 규모 1조".encode())
    name, data = service.document_file(u["kim"], pid, doc.id)
    assert name == "기술 설명서.txt" and data == raw
    assert any(e.action == "document.download" for e in service.audit.events)

    client = TestClient(create_app(service), follow_redirects=False)
    token = _login(client, "kim")
    r = client.get(f"/projects/{pid}/documents/{doc.id}/file")
    assert r.status_code == 200 and r.content == raw
    assert "UTF-8''" in r.headers["content-disposition"]
    assert r.headers["cache-control"] == "no-store"

    with pytest.raises(AuthorizationError):
        service.delete_document(u["lee"], pid, doc.id)
    r = client.post(f"/projects/{pid}/documents/{doc.id}/delete", data={"csrf": token})
    assert r.status_code == 303
    assert [d.id for d in service.documents(u["kim"], pid)] == [keep.id]
    with pytest.raises(NotFoundError):
        service.document_file(u["kim"], pid, doc.id)
    assert service.document_file(u["kim"], pid, keep.id)[1] == "시장 규모 1조".encode()
    assert client.get(f"/projects/{pid}/documents/{doc.id}/file").status_code == 404


def test_issued_documents_cannot_be_deleted(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    pid = _ready(service, u["kim"], "회사명: 가상\n내용".encode())
    service.pass_gate(u["lee"], pid, "review", all_ok())
    service.pass_gate(u["park"], pid, "approval")
    service.issue(u["park"], pid)
    doc = service.documents(u["kim"], pid)[0]
    with pytest.raises(StateError, match="발행"):
        service.delete_document(u["kim"], pid, doc.id)
    with pytest.raises(Exception, match="개정판"):
        service.return_to_evaluator(u["park"], pid, "늦은 의견")
    # 개정판에서 이어받은 자료를 지워도 이전 판의 원본은 남는다
    new = service.create_revision(u["kim"], pid, "자료 정리")
    service.delete_document(u["kim"], new, doc.id)
    assert service.document_file(u["kim"], pid, doc.id)[1]


def test_auditor_page(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    service.create_user("audit", "감사", PASSWORD, [Role.AUDITOR], by=u["admin"])
    pid = service.create_project(u["kim"], "감사 대상", date(2026, 12, 31))
    with pytest.raises(AuthorizationError):
        service.audit_search(u["kim"])
    auditor = service.get_user("audit")
    events = service.audit_search(auditor, pid=pid)
    assert events and all(e.subject == pid for e in events)
    assert service.audit_search(auditor, action="project.")
    assert service.audit.events[-1].action == "audit.view"

    client = TestClient(create_app(service), follow_redirects=False)
    _login(client, "audit")
    html = client.get(f"/audit?pid={pid}").text
    assert "감사 기록" in html and pid in html
    client = TestClient(create_app(service), follow_redirects=False)
    _login(client, "kim")
    assert client.get("/audit").status_code == 403


def test_korean_error_pages(service: ProjectService) -> None:  # noqa: F811
    _users(service)
    client = TestClient(create_app(service), follow_redirects=False)
    token = _login(client, "kim")
    r = client.get("/no/such/page")
    assert r.status_code == 404 and "찾을 수 없" in r.text and "Not Found" not in r.text
    r = client.get("/account/password")
    assert r.status_code == 405 and "Method Not Allowed" not in r.text
    # 필수 입력이 빠진 POST는 JSON 대신 화면으로 돌아가 알려 준다
    r = client.post("/account/password", data={"csrf": token}, headers={"referer": "/account"})
    assert r.status_code == 303 and r.headers["location"] == "/account"
    assert "빠진 입력" in client.get("/account").text


def test_mfa_enrollment_shows_qr(service: ProjectService) -> None:  # noqa: F811
    _users(service)
    client = TestClient(create_app(service), follow_redirects=False)
    token = _login(client, "kim")
    client.post("/account/mfa/start", data={"csrf": token})
    html = client.get("/account").text
    assert 'src="data:image/svg+xml' in html and "QR" in html


def test_revision_history_compares_with_previous_edition(
    service: ProjectService,  # noqa: F811
) -> None:
    u = _users(service)
    pid = _ready(service, u["kim"])
    service.pass_gate(u["lee"], pid, "review", all_ok())
    service.pass_gate(u["park"], pid, "approval")
    service.issue(u["park"], pid)
    new = service.create_revision(u["kim"], pid, "자료 반영")
    doc = read_document(EXAMPLE)
    doc["meta"]["name"] = "개정 대상 기술"
    service.set_input(u["kim"], new, doc)
    service.confirm_parameters(u["kim"], new)
    service.run_valuation(u["kim"], new)
    (first,) = service.valuation_history(u["kim"], new)
    assert first["baseline"] == "이전 판" and not first["first"]
    assert any(c["path"] == "meta.name" for c in first["changes"])
