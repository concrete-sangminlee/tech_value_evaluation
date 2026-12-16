"""Phase L: 보고서 섹션 담당(L1)과 문장 작성자 표시(L2)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tve_core.auth import AuthorizationError
from tve_core.service import ProjectService
from tve_core.service._common import NotFoundError, StateError
from tve_core.web.app import create_app

from .test_e1_security import _ready, _users
from .test_workbench import _csrf, _login, service  # noqa: F401


def _target(svc: ProjectService, user: object, pid: str) -> tuple[str, str]:
    """평가자 승인이 필요한 섹션 하나 (id, 제목)."""
    draft = svc.latest_report(user, pid)[1]  # type: ignore[arg-type,index]
    sec = next(s for s in draft.sections if s.requires_evaluator)
    return sec.id, sec.title


def test_assign_and_enforce_section_owner(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    pid = _ready(service, u["kim"])
    service.set_member(u["kim"], pid, "choi", True)
    service.set_member(u["kim"], pid, "dual", True)
    sec, title = _target(service, u["kim"], pid)

    with pytest.raises(AuthorizationError, match="책임 평가자"):
        service.assign_section(u["choi"], pid, sec, "choi")  # 참여자지만 작성자가 아니다
    with pytest.raises(ValueError, match="참여 평가자"):
        service.assign_section(u["kim"], pid, sec, "lee")
    with pytest.raises(NotFoundError):
        service.assign_section(u["kim"], pid, "nope", "choi")

    service.assign_section(u["kim"], pid, sec, "choi")
    assert service.section_owners(u["lee"], pid) == {sec: "choi"}  # 검토자도 본다
    ev = [e for e in service.audit.events if e.action == "report.assign"]
    assert len(ev) == 1 and ev[0].data == {"section": sec, "owner": "choi"}
    service.assign_section(u["kim"], pid, sec, "choi")  # 같은 값이면 기록하지 않는다
    assert len([e for e in service.audit.events if e.action == "report.assign"]) == 1

    # 다른 참여자는 담당 섹션을 고치지 못하고, 거절은 감사 기록보다 먼저다
    before = len(service.audit.events)
    with pytest.raises(AuthorizationError, match=f"'{title}' 섹션은 choi"):
        service.add_sentence(u["dual"], pid, sec, "다른 사람 문장")
    with pytest.raises(AuthorizationError):
        service.approve_section(u["dual"], pid, sec)
    assert len(service.audit.events) == before

    # 담당자와 책임 평가자는 고친다. 문장마다 쓴 사람이 남는다
    service.add_sentence(u["choi"], pid, sec, "담당자가 쓴 문장")
    draft = service.latest_report(u["kim"], pid)[1]  # type: ignore[index]
    added = draft.section(sec).sentences[-1]
    assert added.text == "담당자가 쓴 문장" and added.by == "choi"
    service.edit_sentence(u["kim"], pid, added.id, "책임 평가자가 다듬은 문장")
    draft = service.latest_report(u["kim"], pid)[1]  # type: ignore[index]
    assert draft.section(sec).sentences[-1].by == "kim"
    with pytest.raises(AuthorizationError):
        service.remove_sentence(u["dual"], pid, added.id)

    # 담당이 없는 섹션은 참여 평가자 누구나
    other = next(s for s in draft.sections if s.id != sec and not s.requires_evaluator)
    service.add_sentence(u["dual"], pid, other.id, "담당 없는 섹션 문장")

    # 할 일 목록: 담당자에게 승인할 섹션이 나오고, 승인하면 사라진다
    items = [w for w in service.worklist(u["choi"]) if w.step.key == "sections"]
    assert len(items) == 1 and items[0].step.label == "담당 섹션 승인 (1)"
    assert title in items[0].note
    assert not [w for w in service.worklist(u["dual"]) if w.step.key == "sections"]
    service.approve_section(u["choi"], pid, sec)
    assert not [w for w in service.worklist(u["choi"]) if w.step.key == "sections"]

    # 참여자에서 빠지면 맡던 섹션은 담당 없음
    service.set_member(u["kim"], pid, "choi", False)
    assert service.section_owners(u["kim"], pid) == {}
    service.assign_section(u["kim"], pid, sec, "dual")
    service.assign_section(u["kim"], pid, sec, None)
    assert service.section_owners(u["kim"], pid) == {}
    assert [e.data["owner"] for e in service.audit.events if e.action == "report.assign"][-2:] == [
        "dual",
        None,
    ]


def test_assign_blocked_after_issue(service: ProjectService) -> None:  # noqa: F811
    from tve_core.quality import all_ok

    u = _users(service)
    pid = _ready(service, u["kim"])
    sec, _ = _target(service, u["kim"], pid)
    service.approve_section(u["kim"], pid, sec)
    service.pass_gate(u["lee"], pid, "review", all_ok())
    service.pass_gate(u["park"], pid, "approval")
    service.issue(u["park"], pid)
    with pytest.raises(StateError, match="발행"):
        service.assign_section(u["kim"], pid, sec, "kim")


def test_report_page_assign_form(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    pid = _ready(service, u["kim"])
    service.set_member(u["kim"], pid, "choi", True)
    sec, _ = _target(service, u["kim"], pid)
    with TestClient(create_app(service), follow_redirects=False) as client:
        _login(client, "kim")
        token = _csrf(client, f"/projects/{pid}/report")
        r = client.post(
            f"/projects/{pid}/report/sections/{sec}/owner", data={"csrf": token, "owner": "choi"}
        )
        assert r.status_code == 303 and r.headers["location"].endswith(f"#{sec}")
        html = client.get(f"/projects/{pid}/report").text
        assert "담당 choi" in html and 'name="owner"' in html
        service.add_sentence(u["choi"], pid, sec, "담당자 문장")  # 섹션 승인이 풀린다
        _login(client, "choi")  # 담당자는 지정 양식이 없다
        html = client.get(f"/projects/{pid}/report").text
        assert "담당 choi" in html and 'name="owner"' not in html
        home = client.get("/").text
        assert "담당 섹션 승인 (1)" in home
