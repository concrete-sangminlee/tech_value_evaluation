"""Phase J: 진행 단계 수(J1)와 유사 과거 평가 추천(J2)."""

from __future__ import annotations

import copy
from datetime import date
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tve_engine.io import read_document

from tve_core.archive import ArchiveEntry, SimilarCase, ranges, similar
from tve_core.auth import AuthorizationError, Role
from tve_core.graph import NodeStatus, ValuationGraph
from tve_core.service import ProjectService
from tve_core.storage import ProjectRow
from tve_core.web.app import create_app

from .test_archive import EXAMPLES
from .test_workbench import PASSWORD, _login, service  # noqa: F401

# ------------------------------------------------------------------ J1 진행 단계 수


def test_progress_skips_optional_steps() -> None:
    g = ValuationGraph.for_purpose("ip_collateral")
    assert g.progress() == (0, 8)  # 선택 단계 4개는 실행하기 전엔 세지 않는다
    g.mark("documents", NodeStatus.DONE, by="kim")
    g.mark("extraction", NodeStatus.DONE, by="kim")
    assert g.progress() == (2, 9)
    g.mark("parameters", NodeStatus.CONFIRMED, by="kim")
    assert g.progress() == (3, 9)
    assert {n["id"] for n in g.summary() if n["optional"]} == {
        "extraction",
        "tech_analysis",
        "market_research",
        "business_analysis",
    }


# ------------------------------------------------------------------ J2 유사 평가


def _entry(pid: str, name: str, ipc: str = "", industry: str = "", **values: Any) -> ArchiveEntry:
    return ArchiveEntry(
        project_id=pid,
        name=name,
        purpose=values.pop("purpose", "ip_collateral"),
        valuation_date=date(2026, 1, 1),
        created_by="kim",
        methods=["income"],
        ipc=[ipc] if ipc else [],
        industries=[industry] if industry else [],
        **({"tech_value": 100.0} | values),
    )


def test_similar_scoring_and_ranges() -> None:
    target = _entry("t", "전고체 전해질 담보", "H01M 10/052", "C28 (예시)", discount_rate=0.30)
    entries = [
        target,
        _entry("a", "리튬 음극재", "H01M 4/38", "C28", discount_rate=0.18),  # 소분류·업종
        _entry("b", "연료전지 분리막", "H01B", "", discount_rate=0.20),  # 대분류만
        _entry("c", "전고체 전해질 기술이전", "", "", discount_rate=0.22, purpose="tech_transfer"),
        _entry("d", "항체 신약", "A61K", "C21", discount_rate=0.10),  # 관련 없음
        _entry("e", "리튬 양극재", "H01M", "C28", tech_value=None),  # 산정 전
        _entry("f", "이전 판", "H01M", "C28", discount_rate=0.25),
    ]
    cases = similar(target, entries, exclude={"f"})
    assert [c.entry.project_id for c in cases] == ["a", "b", "c"]
    assert cases[0].reasons == [
        "IPC 같은 소분류 (H01M)",
        "업종 같은 중분류 (C28)",
        "같은 평가 목적",
    ]
    assert cases[1].reasons == ["IPC 같은 대분류 (H01)", "같은 평가 목적"]
    assert cases[2].reasons == ["평가명 유사"]  # 목적이 달라 가점 없음

    by_key = {r.key: r for r in ranges(target, cases)}
    rate = by_key["discount_rate"]
    assert (rate.low, rate.median, rate.high, rate.cases) == (0.18, 0.20, 0.22, 3)
    assert rate.status == "outside"  # 30%는 유사 사례 18~22% 밖
    assert by_key["royalty_rate"].status == "none"
    few = ranges(_entry("t", "x", discount_rate=0.2), cases[:2])
    assert {r.key: r.status for r in few}["discount_rate"] == "few"
    inside = ranges(_entry("t", "x", discount_rate=0.2), cases)
    assert {r.key: r.status for r in inside}["discount_rate"] == "inside"
    assert similar(target, [target]) == []
    assert isinstance(cases[0], SimilarCase)


def _project(svc: ProjectService, user: Any, name: str, ipc: str, rate: float) -> str:
    data = copy.deepcopy(read_document(EXAMPLES / "ip_collateral_example.yaml"))
    data["meta"]["name"] = name
    data["economic_life"]["tct"]["ipc"] = ipc
    pid = svc.create_project(user, name, date(2026, 6, 30))
    svc.set_input(user, pid, data)
    svc.confirm_parameters(user, pid)
    svc.run_valuation(user, pid)
    return pid


def test_similar_cases_service_scope_and_screen(service: ProjectService) -> None:  # noqa: F811
    admin = service.create_user("admin", "관리자", PASSWORD, [Role.ADMIN])
    kim = service.create_user("kim", "kim", PASSWORD, [Role.EVALUATOR], by=admin)
    lee = service.create_user("lee", "lee", PASSWORD, [Role.EVALUATOR], by=admin)
    rev = service.create_user("rev", "rev", PASSWORD, [Role.REVIEWER], by=admin)
    target = _project(service, kim, "전고체 전해질", "H01M", 0.2)
    mine = _project(service, kim, "음극재", "H01M", 0.2)
    other = _project(service, lee, "양극재 (이씨)", "H01M", 0.2)
    antibody = _project(service, kim, "항체", "A61K", 0.2)

    # 평가자는 참여한 평가만, 검토자는 기관 전체에서 고른다
    view = service.similar_cases(kim, target)
    assert [c.entry.project_id for c in view.cases] == [mine, antibody]  # 항체는 업종만 같다
    assert view.cases[1].reasons[0].startswith("업종")
    view = service.similar_cases(rev, target)
    assert {c.entry.project_id for c in view.cases} == {mine, other, antibody}
    assert view.target.discount_rate is not None
    with pytest.raises(AuthorizationError):
        service.similar_cases(lee, target)  # 참여하지 않은 평가자
    ev = [e for e in service.audit.events if e.action == "archive.similar"][-1]
    assert ev.subject == target and set(ev.data["cases"]) == {mine, other, antibody}

    # 개정판(같은 계보)은 서로 추천하지 않는다 — 입력을 그대로 옮겨 오므로 늘 가장 비슷하다
    with service.db.session() as s, s.begin():
        row = s.get(ProjectRow, mine)
        assert row is not None
        row.revision_of = target
    assert [c.entry.project_id for c in service.similar_cases(rev, target).cases] == [
        other,
        antibody,
    ]
    assert [c.entry.project_id for c in service.similar_cases(rev, mine).cases] == [other, antibody]
    with service.db.session() as s, s.begin():
        row = s.get(ProjectRow, mine)
        assert row is not None
        row.revision_of = None

    with TestClient(create_app(service), follow_redirects=False) as client:
        _login(client, "rev")
        html = client.get(f"/projects/{target}/similar").text
        assert "가정 비교" in html and "양극재 (이씨)" in html and "IPC 같은 소분류" in html
        assert "유사 과거 평가와 가정 비교" in client.get(f"/projects/{target}").text
        home = client.get("/").text
        # 파라미터 확정·가치 산정 2단계. 건너뛴 선택 단계 4개는 분모에서 빠진다 (예전: 2 / 12)
        assert "<td>2 / 8</td>" in home
