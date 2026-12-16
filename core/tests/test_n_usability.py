"""Phase N: 프로젝트 화면 "지금 할 일"(N1), 바로가기·접기(N2), 참여자 선택(N3)."""

from __future__ import annotations

from datetime import date

from fastapi.testclient import TestClient

from tve_core.quality import all_ok
from tve_core.service import ProjectService
from tve_core.web.app import create_app

from .test_e1_security import _ready, _users, fill_engagement
from .test_workbench import _csrf, _login, service  # noqa: F401


def test_project_todo(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    fresh = service.create_project(u["kim"], "새 평가", date(2026, 12, 31))
    todo = service.project_todo(u["kim"], fresh)
    assert [i.step.key for i in todo.items] == ["parameters"]
    assert service.project_todo(u["lee"], fresh).items == []
    assert service.project_todo(u["lee"], fresh).waiting == ["입력·파라미터 확정 (참여 평가자 kim)"]

    pid = _ready(service, u["kim"])
    fill_engagement(service, u["kim"], pid)
    assert service.worklist(u["kim"], only=pid) == []
    assert service.project_todo(u["kim"], pid).items == []
    assert service.project_todo(u["kim"], pid).waiting == ["검토 (검토자 (지정 안 함))"]
    assert [i.step.key for i in service.project_todo(u["lee"], pid).items] == ["review"]
    service.set_approval_line(u["kim"], pid, ["lee"], "park")
    assert service.project_todo(u["kim"], pid).waiting == ["검토 (검토자 lee)"]
    assert service.project_todo(u["both"], pid).items == []  # 지정되지 않은 검토자
    service.pass_gate(u["lee"], pid, "review", all_ok())
    assert [i.step.key for i in service.project_todo(u["park"], pid).items] == ["approval"]


def test_project_page_guides_next_step(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    fresh = service.create_project(u["kim"], "새 평가", date(2026, 12, 31))
    pid = _ready(service, u["kim"])
    fill_engagement(service, u["kim"], pid)
    client = TestClient(create_app(service), follow_redirects=False)
    _login(client, "kim")

    page = client.get(f"/projects/{fresh}").text
    assert 'id="todo"' in page and "입력·파라미터 확정" in page and 'href="#input"' in page
    assert 'nav class="jump"' in page
    assert "보고서 화면 ↗" not in page  # 보고서가 없으면 바로가기도 없다
    assert "보고서 초안 만들기" in page and "다시 만들기" not in page

    page = client.get(f"/projects/{pid}").text
    assert "지금 내 차례인 일은 없습니다" in page and "검토자 (지정 안 함)" in page
    assert "필수 기재사항을 모두 적었습니다" in page  # 기본사항은 접혀 있다
    assert "보고서 초안 다시 만들기" in page and "보고서 화면 ↗" in page

    # 참여자는 평가자 역할 사용자 중에서 고르고, 넣은 사람은 빼기 단추로 뺀다
    assert '<option value="choi">' in page and '<option value="lee">' not in page
    r = client.post(
        f"/projects/{pid}/members",
        data={"csrf": _csrf(client, f"/projects/{pid}"), "username": "choi", "action": "add"},
    )
    assert r.status_code == 303
    page = client.get(f"/projects/{pid}").text
    assert 'aria-label="choi 빼기"' in page and '<option value="choi">' not in page

    _login(client, "lee")
    page = client.get(f"/projects/{pid}").text
    assert "<strong>검토</strong> · 보고서를 읽고 내부 품질관리 점검표를 채워" in page
    assert 'href="#quality"' in page
    assert "참여자 추가" not in page  # 작성자·관리자가 아니면 참여자 양식이 없다
