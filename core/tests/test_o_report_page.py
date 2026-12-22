"""Phase O: 보고서 화면 목차(O1), 섹션 담당 한 번에 정하기(O2), 담당 아닌 섹션 양식 숨김(O3)."""

from __future__ import annotations

from fastapi.testclient import TestClient

from tve_core.service import ProjectService
from tve_core.web.app import create_app

from .test_e1_security import _ready, _users
from .test_workbench import _csrf, _login, service  # noqa: F401


def _sections(svc: ProjectService, user: object, pid: str) -> list[str]:
    draft = svc.latest_report(user, pid)[1]  # type: ignore[arg-type,index]
    # 평가자 작성 섹션을 앞에 둔다
    return [s.id for s in sorted(draft.sections, key=lambda s: not s.requires_evaluator)]


def test_report_toc_and_bulk_owners(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    pid = _ready(service, u["kim"])
    service.set_member(u["kim"], pid, "choi", True)
    first, second = _sections(service, u["kim"], pid)[:2]
    client = TestClient(create_app(service), follow_redirects=False)
    _login(client, "kim")
    html = client.get(f"/projects/{pid}/report").text
    assert 'aria-label="보고서 목차"' in html and "평가자 승인" in html
    assert 'id="owners"' in html and f'name="owner.{first}"' in html

    token = _csrf(client, f"/projects/{pid}/report")
    r = client.post(
        f"/projects/{pid}/report/owners",
        data={"csrf": token, f"owner.{first}": "choi", f"owner.{second}": ""},
    )
    assert r.status_code == 303 and r.headers["location"].endswith("#owners")
    assert service.section_owners(u["kim"], pid) == {first: "choi"}
    assert len([e for e in service.audit.events if e.action == "report.assign"]) == 1
    # 그대로 다시 보내면 아무것도 기록하지 않는다
    client.post(f"/projects/{pid}/report/owners", data={"csrf": token, f"owner.{first}": "choi"})
    assert len([e for e in service.audit.events if e.action == "report.assign"]) == 1
    # 참여자가 아닌 사람을 고르면 거절된다 (고른 값을 다시 보이며 오류를 알린다)
    r = client.post(f"/projects/{pid}/report/owners", data={"csrf": token, f"owner.{first}": "lee"})
    assert r.status_code == 400 and service.section_owners(u["kim"], pid) == {first: "choi"}


def test_non_owner_sees_no_edit_forms(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    pid = _ready(service, u["kim"])
    service.set_member(u["kim"], pid, "choi", True)
    service.set_member(u["kim"], pid, "dual", True)
    sec = _sections(service, u["kim"], pid)[0]
    service.assign_section(u["kim"], pid, sec, "choi")
    client = TestClient(create_app(service), follow_redirects=False)

    _login(client, "dual")  # 참여자지만 담당도 작성자도 아니다
    html = client.get(f"/projects/{pid}/report").text
    assert "choi 평가자 담당 섹션입니다" in html
    assert f'action="/projects/{pid}/report/sections/{sec}/sentences"' not in html
    assert 'id="owners"' not in html  # 담당 지정은 작성자·관리자만

    _login(client, "choi")
    html = client.get(f"/projects/{pid}/report").text
    assert f'action="/projects/{pid}/report/sections/{sec}/sentences"' in html

    _login(client, "lee")  # 검토자는 읽기만 한다
    html = client.get(f"/projects/{pid}/report").text
    assert "/sentences" not in html and "이 섹션 승인" not in html
