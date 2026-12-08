"""D4 과거 평가 검색: 권한 범위, 필터, 본문 검색, 감사 기록."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from tve_engine.io import read_document

from tve_core.archive import ArchiveQuery
from tve_core.auth import Role
from tve_core.service import ProjectService
from tve_core.web.app import create_app

from .test_workbench import PASSWORD, _csrf, _login, service  # noqa: F401

EXAMPLES = Path(__file__).parents[2] / "engine" / "examples"


def _project(svc: ProjectService, user: Any, name: str, example: str, **extra: Any) -> str:
    data = read_document(EXAMPLES / f"{example}.yaml")
    data["meta"]["name"] = name
    for k, v in extra.items():
        data[k] = v
    pid = svc.create_project(
        user,
        name,
        date.fromisoformat(str(data["meta"]["valuation_date"])),
        data["meta"]["purpose"],
    )
    svc.set_input(user, pid, data)
    return pid


def test_archive_scope_filters_and_text(service: ProjectService) -> None:  # noqa: F811
    admin = service.create_user("admin", "관리자", PASSWORD, [Role.ADMIN])
    kim = service.create_user("kim", "kim", PASSWORD, [Role.EVALUATOR], by=admin)
    lee = service.create_user("lee", "lee", PASSWORD, [Role.EVALUATOR], by=admin)
    rev = service.create_user("rev", "rev", PASSWORD, [Role.REVIEWER], by=admin)
    a = _project(service, kim, "고체전해질 담보", "ip_collateral_example")
    b = _project(
        service,
        kim,
        "항체 신약 기술이전",
        "tech_transfer_example",
        rnpv={
            "variant": "general",
            "stages": [{"name": "임상3상", "years": 1, "success_rate": 0.6}],
        },
    )
    c = _project(service, lee, "이씨 프로젝트", "in_kind_example")
    service.confirm_parameters(kim, b)
    service.run_valuation(kim, b)

    # 평가자는 참여한 프로젝트만, 검토자는 전체
    ids = {h.entry.project_id for h in service.search_archive(kim, ArchiveQuery())}
    assert ids == {a, b}
    ids = {h.entry.project_id for h in service.search_archive(rev, ArchiveQuery())}
    assert ids == {a, b, c}

    hits = service.search_archive(kim, ArchiveQuery(method="rnpv"))
    assert [h.entry.project_id for h in hits] == [b]
    entry = hits[0].entry
    assert entry.tech_value is not None and entry.discount_rate is not None
    assert "rnpv" in entry.methods and entry.royalty_rate is not None

    assert [
        h.entry.project_id for h in service.search_archive(kim, ArchiveQuery(text="담보 전해질"))
    ] == [a]
    assert service.search_archive(kim, ArchiveQuery(text="이씨")) == []  # 권한 밖
    assert {
        h.entry.project_id
        for h in service.search_archive(kim, ArchiveQuery(purpose="tech_transfer"))
    } == {b}

    ev = [e for e in service.audit.events if e.action == "archive.search"][-1]
    assert "text" not in ev.data["filters"] and ev.data["query_chars"] == 0


def test_archive_page(service: ProjectService) -> None:  # noqa: F811
    kim = service.create_user("kim", "kim", PASSWORD, [Role.EVALUATOR])
    _project(service, kim, "고체전해질 담보", "ip_collateral_example")
    client = TestClient(create_app(service), follow_redirects=False)
    _login(client, "kim")
    page = client.get("/archive").text
    assert "과거 평가 검색" in page and "결과" not in page
    token = _csrf(client, "/archive")
    page = client.post("/archive", data={"csrf": token, "q": "전해질", "from": ""}).text
    assert "결과 1건" in page and "고체전해질 담보" in page
    # 검색어는 주소에 싣지 않는다 (GET 쿼리는 무시)
    assert "결과" not in client.get("/archive", params={"q": "전해질"}).text
    # 잘못된 날짜는 조용히 무시하지 않고 알린다
    bad = client.post("/archive", data={"csrf": token, "q": "전해질", "from": "2026-13-01"})
    assert bad.status_code == 303
