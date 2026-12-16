"""Phase M: 결재선 지정(M1), 기관 결재 정책(M2), 복수 검토(M3), 화면·할 일(M4)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tve_core.approval import ApprovalPolicy
from tve_core.auth import AuthorizationError, Role
from tve_core.service import ProjectService
from tve_core.service._common import NotFoundError, StateError
from tve_core.web.app import create_app

from .test_e1_security import _ready, _users
from .test_f2_quality import all_ok
from .test_workbench import _csrf, _login, service  # noqa: F401


def _edit_report(svc: ProjectService, author: object, pid: str) -> None:
    svc.add_sentence(author, pid, "opinion", "검토 중에 덧붙인 문장이다.")  # type: ignore[arg-type]
    svc.approve_section(author, pid, "opinion")  # type: ignore[arg-type]


def test_line_designation_and_enforcement(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    pid = _ready(service, u["kim"])
    service.set_member(u["kim"], pid, "choi", True)
    service.set_member(u["kim"], pid, "dual", True)

    with pytest.raises(AuthorizationError, match="책임 평가자"):
        service.set_approval_line(u["choi"], pid, ["lee"], "park")
    with pytest.raises(ValueError, match="검토자 역할이 없습니다"):
        service.set_approval_line(u["kim"], pid, ["park"], None)
    with pytest.raises(ValueError, match="다른 사람"):
        service.set_approval_line(u["kim"], pid, ["both"], "both")
    with pytest.raises(ValueError, match=r"직무 분리\): dual"):
        service.set_approval_line(u["kim"], pid, ["dual"], "park")
    with pytest.raises(NotFoundError):
        service.set_approval_line(u["kim"], pid, ["ghost"], None)

    line = service.set_approval_line(u["kim"], pid, ["lee"], "park")
    assert (line.reviewers, line.approver, line.set_by) == (["lee"], "park", "kim")
    ev = [e for e in service.audit.events if e.action == "approval.line"]
    assert ev[-1].data == {"reviewers": ["lee"], "approver": "park"}
    service.set_approval_line(u["kim"], pid, ["lee"], "park")  # 그대로면 기록하지 않는다
    assert len([e for e in service.audit.events if e.action == "approval.line"]) == len(ev)
    # 결재선에 있는 사람은 참여 평가자로 넣을 수 없다
    service.create_user(
        "evrev", "evrev", "demo-password-1", [Role.EVALUATOR, Role.REVIEWER], by=u["admin"]
    )
    service.set_approval_line(u["kim"], pid, ["evrev"], "park")
    with pytest.raises(ValueError, match="결재선"):
        service.set_member(u["kim"], pid, "evrev", True)
    service.set_approval_line(u["kim"], pid, ["lee"], "park")

    # 지정되지 않은 검토자·승인자는 결재할 수 없다 (반려도)
    with pytest.raises(AuthorizationError, match="지정된 검토자가 아닙니다"):
        service.pass_gate(u["both"], pid, "review", all_ok())
    with pytest.raises(AuthorizationError, match="지정된 검토자·승인자"):
        service.return_to_evaluator(u["both"], pid, "보완 필요")
    assert service.pass_gate(u["lee"], pid, "review", all_ok()) == (1, 1)
    with pytest.raises(AuthorizationError, match="지정된 승인자가 아닙니다"):
        service.pass_gate(u["both"], pid, "approval")
    # 검토가 끝나면 검토자는 못 바꾸고 승인자만 바꾼다
    with pytest.raises(StateError, match="검토자를 바꿀 수 없습니다"):
        service.set_approval_line(u["kim"], pid, ["both"], "park")
    service.set_approval_line(u["admin"], pid, ["lee"], "both")
    service.set_approval_line(u["admin"], pid, ["lee"], "park")
    service.pass_gate(u["park"], pid, "approval")
    with pytest.raises(AuthorizationError, match="지정된 승인자가 아닙니다"):
        service.issue(u["both"], pid)
    draft = service.issue(u["park"], pid)
    assert [(s.role, s.username) for s in draft.signatures][-2:] == [
        ("검토자", "lee"),
        ("승인자", "park"),
    ]
    with pytest.raises(StateError, match="발행된"):
        service.set_approval_line(u["kim"], pid, [], None)


def test_two_reviewers_policy(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    service.set_approval_policy(u["admin"], ApprovalPolicy(reviews_required=2))
    assert [e.action for e in service.audit.events][-1] == "approval.policy"
    pid = _ready(service, u["kim"])
    with pytest.raises(ValueError, match="검토자 2명이 필요합니다"):
        service.set_approval_line(u["kim"], pid, ["lee"], "park")

    assert service.pass_gate(u["lee"], pid, "review", all_ok()) == (1, 2)
    graph = {n["id"]: n for n in service.project(u["kim"], pid).graph}
    assert graph["review"]["status"] == "pending"
    with pytest.raises(Exception, match="검토"):
        service.pass_gate(u["park"], pid, "approval")
    # 할 일: 이미 서명한 lee에게는 없고, 다른 검토자에게는 진행 수와 함께 보인다
    assert not [i for i in service.worklist(u["lee"]) if i.project_id == pid]
    [item] = [i for i in service.worklist(u["both"]) if i.project_id == pid]
    assert item.step.label == "검토 (1/2)"
    view = service.approval_view(u["lee"], pid)
    assert view.signed and [s.by for s in view.signoffs] == ["lee"]

    # 보고서가 바뀌면 이전 서명은 세지 않는다
    _edit_report(service, u["kim"], pid)
    assert service.pass_gate(u["both"], pid, "review", all_ok()) == (1, 2)
    assert service.pass_gate(u["lee"], pid, "review", all_ok()) == (2, 2)
    graph = {n["id"]: n for n in service.project(u["kim"], pid).graph}
    assert graph["review"]["status"] == "confirmed" and graph["review"]["note"] == "검토 2/2"
    assert [e.data for e in service.audit.events if e.action == "review.signoff"][-1] == {
        "signed": 2,
        "needed": 2,
    }
    # 검토에 서명한 사람은 (마지막 서명자가 아니어도) 승인할 수 없다
    with pytest.raises(AuthorizationError, match="검토한 사람"):
        service.pass_gate(u["both"], pid, "approval")
    service.pass_gate(u["park"], pid, "approval")
    draft = service.issue(u["park"], pid)
    assert [s.username for s in draft.signatures if s.role == "검토자"] == ["both", "lee"]


def test_return_clears_signoffs(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    service.set_approval_policy(u["admin"], ApprovalPolicy(reviews_required=2))
    pid = _ready(service, u["kim"])
    service.pass_gate(u["lee"], pid, "review", all_ok())
    service.return_to_evaluator(u["both"], pid, "근거 보완")
    assert service.approval_line(u["kim"], pid).signoffs == []
    assert service.pass_gate(u["lee"], pid, "review", all_ok()) == (1, 2)


def test_line_required_policy_and_pages(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    service.set_approval_policy(u["admin"], ApprovalPolicy(line_required=True))
    pid = _ready(service, u["kim"])
    with pytest.raises(StateError, match="결재선"):
        service.pass_gate(u["lee"], pid, "review", all_ok())
    with pytest.raises(ValueError, match="모두 지정"):
        service.set_approval_line(u["kim"], pid, ["lee"], None)
    assert [i.step.key for i in service.worklist(u["kim"]) if i.project_id == pid] == ["line"]
    assert not [i for i in service.worklist(u["lee"]) if i.project_id == pid]

    client = TestClient(create_app(service), follow_redirects=False)
    _login(client, "kim")
    r = client.get(f"/projects/{pid}")
    assert "결재선 지정 (책임 평가자·관리자)" in r.text and "issue-warning" in r.text
    r = client.post(
        f"/projects/{pid}/approval-line",
        data={"csrf": _csrf(client), "reviewers": ["lee"], "approver": "park"},
    )
    assert r.status_code == 303
    assert service.approval_line(u["kim"], pid).approver == "park"
    assert [i.step.key for i in service.worklist(u["lee"]) if i.project_id == pid] == ["review"]

    _login(client, "both")  # 지정되지 않은 검토자: 점검표 양식이 없다
    page = client.get(f"/projects/{pid}").text
    assert f'action="/projects/{pid}/gates/review"' not in page
    _login(client, "lee")
    page = client.get(f"/projects/{pid}").text
    assert f'action="/projects/{pid}/gates/review"' in page

    _login(client, "admin")
    r = client.post(
        "/admin/institution/approval",
        data={"csrf": _csrf(client), "reviews_required": "2"},
    )
    assert r.status_code == 303
    assert service.approval_policy() == ApprovalPolicy(reviews_required=2, line_required=False)
    assert "검토 승인에 필요한 검토자 수" in client.get("/admin/institution").text
