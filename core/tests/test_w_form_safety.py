"""Phase W: 입력 화면 밖의 폼도 값을 잃거나 바꾸지 않는다."""

from __future__ import annotations

import html
import json
import re
from datetime import date
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from tve_engine.io import read_document

from tve_core.auth import User
from tve_core.benchmark import parse_form
from tve_core.service import ProjectService
from tve_core.storage import ProjectRow, ReportRow, SettingRow, UserRow
from tve_core.web.app import create_app

from .conftest_engine import EXAMPLE
from .html_util import browser_forms
from .test_e1_security import _ready, _users
from .test_workbench import _login, service  # noqa: F401

STANDARDS = "「기술평가기준 운영지침」\n기관 내부 평가 매뉴얼 제3판"


def _client(svc: ProjectService, username: str = "kim") -> TestClient:
    client = TestClient(create_app(svc), follow_redirects=False)
    _login(client, username)
    return client


def _form(client: TestClient, page: str, action: str) -> dict[str, list[str]]:
    return next(body for a, body in browser_forms(client.get(page).text) if a == action)


def _stored(svc: ProjectService) -> dict[str, Any]:
    """저장된 값 전체. 저장한 사람·시각처럼 저장할 때마다 바뀌는 기록은 뺀다."""
    with svc.db.session() as s:
        p = s.scalars(select(ProjectRow)).one()
        bench = {k: v for k, v in (p.benchmark or {}).items() if k not in ("by", "at")}
        time_log = {k: v for k, v in (p.time_log or {}).items() if k != "baseline_at"}
        reports = [r.draft for r in s.scalars(select(ReportRow).order_by(ReportRow.id))]
        return {
            "engagement": p.engagement,
            "input": p.input_draft,
            "graph": p.graph,
            "terms": p.confidential_terms,
            "owners": p.section_owners,
            "line": p.approval_line,
            "retain": p.retain_until,
            "benchmark": bench,
            "time": time_log,
            "reports": reports,
            "settings": {r.key: r.value for r in s.scalars(select(SettingRow)) if r.value},
            "users": {u.username: (u.roles, u.qualification) for u in s.scalars(select(UserRow))},
        }


def _full_project(svc: ProjectService, u: dict[str, User]) -> str:
    """여러 줄 글, 자릿수가 긴 금액, 자료함에서 지운 근거까지 담은 평가."""
    kim, admin = u["kim"], u["admin"]
    svc.set_engagement_defaults(
        admin, {"value_basis": "공정시장가치\n(기관 정의)", "standards": STANDARDS}
    )
    svc.set_qualification(kim, "기술가치평가사\n경력 8년")
    pid = _ready(svc, kim, doc="첫째 구절 시장 규모\n\n둘째 구절 성장률".encode())
    svc.set_member(kim, pid, "choi", True)
    doc = svc.documents(kim, pid)[0]
    ids = [svc.add_document_evidence(kim, pid, doc.id, b.index).id for b in doc.blocks[:2]]
    sentence = next(
        x for _, x in svc.latest_report(kim, pid)[1].sentences() if x.origin == "evaluator"
    )
    svc.edit_sentence(kim, pid, sentence.id, "근거가 둘인 문장이다.\n둘째 줄이다.", ids[::-1])
    svc.delete_document(kim, pid, doc.id)
    for section in svc.latest_report(kim, pid)[1].sections:
        if section.requires_evaluator:
            svc.approve_section(kim, pid, section.id)
    first = svc.latest_report(kim, pid)[1].sections[0].id
    svc.assign_section(kim, pid, first, "choi")
    svc.set_approval_line(kim, pid, ["lee"], "park")
    svc.set_terms(kim, pid, ["가상기술", "고체전해질 A-1"])
    svc.set_retention(admin, pid, date(2031, 12, 31))
    svc.set_time_baseline(kim, pid, 41.5)
    svc.set_benchmark(
        kim,
        pid,
        {"tech_value": 12345678.9, "discount_rate": 0.1234567, "economic_life": 7.25},
        report_no="2025-001",
        note="과거 보고서",
    )
    return pid


SAVES = re.compile(
    r"^/projects/[^/]+/(terms|engagement|input|benchmark|time/baseline|approval-line|retention"
    r"|report/sentences/[^/]+|report/owners)$"
    r"|^/admin/institution(/approval|/defaults|/calc|/checklist)?$"
    r"|^/admin/users/[^/]+/roles$|^/account/qualification$"
)


def test_saving_every_form_unchanged_keeps_what_is_stored(
    service: ProjectService,  # noqa: F811
) -> None:
    u = _users(service)
    pid = _full_project(service, u)
    seen: set[str] = set()
    for username, pages in (
        ("kim", (f"/projects/{pid}", f"/projects/{pid}/report", "/account")),
        ("admin", (f"/projects/{pid}", "/admin/institution", "/admin/users")),
    ):
        client = _client(service, username)
        for page in pages:
            for action, _ in browser_forms(client.get(page).text):
                if not SAVES.match(action) or f"/admin/users/{username}/" in action:
                    continue
                before = _stored(service)
                body = _form(client, page, action)
                if username == "admin" and action.startswith("/projects/"):
                    continue  # 관리자는 참여자가 아니라 평가 내용을 고칠 수 없다
                r = client.post(action, data=body)
                assert r.status_code == 303, (action, r.status_code)
                after = _stored(service)
                if action.startswith("/admin/institution"):
                    # 처음 저장하면 기본값이 기록될 뿐, 쓰이는 값은 같아야 한다
                    after["settings"] = before["settings"] | {
                        k: v for k, v in after["settings"].items() if k in before["settings"]
                    }
                for key in before:
                    assert after[key] == before[key], (action, key)
                seen.add(re.sub(r"(prj|rpt)_\w+|sentences/\w+|users/\w+", "*", action))
    assert len(seen) >= 14, sorted(seen)


def test_unchanged_yaml_keeps_the_confirmation(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    pid = _ready(service, u["kim"])
    client = _client(service)
    before = service.project(u["kim"], pid).graph
    body = _form(client, f"/projects/{pid}", f"/projects/{pid}/input")
    assert client.post(f"/projects/{pid}/input", data=body).status_code == 303
    assert service.project(u["kim"], pid).graph == before


def test_line_breaks_from_yaml_survive_one_line_cells(
    service: ProjectService,  # noqa: F811
) -> None:
    """YAML에서 여러 줄로 적은 글이 입력 화면의 한 줄 칸을 거쳐도 그대로다."""
    u = _users(service)
    kim = u["kim"]
    pid = service.create_project(kim, "여러 줄", date(2026, 12, 31))
    data = read_document(EXAMPLE)
    data["scenarios"] = [
        {
            "name": "보수",
            "description": "수명을 줄이고\n할인율을 높인다\n",
            "overrides": {"economic_life": {"final_years": 4}},
        }
    ]
    assert service.set_input(kim, pid, data) == []
    client = _client(service)
    url = f"/projects/{pid}/inputs/analysis"
    body = _form(client, f"/projects/{pid}/inputs", url)
    assert body["sc.0.description"] == ["수명을 줄이고할인율을 높인다"]
    assert client.post(url, data=body).status_code == 303
    stored = service.input_draft(kim, pid)[0]["scenarios"][0]
    assert stored["description"] == "수명을 줄이고\n할인율을 높인다\n"
    body = _form(client, f"/projects/{pid}/inputs", url)
    client.post(url, data={**body, "sc.0.description": ["새 설명"]})
    assert service.input_draft(kim, pid)[0]["scenarios"][0]["description"] == "새 설명"


@pytest.mark.parametrize(
    ("path", "fields", "status", "message"),
    [
        ("engagement", {"client": "가상기술", "scope": "가" * 2001}, 400, "2000자 이하"),
        ("input", {"input_yaml": "meta: [닫지 않음"}, 400, "YAML 형식 오류"),
        ("benchmark", {"tech_value": "약 100", "note": "메모"}, 400, "숫자를 적으세요"),
        ("time", {"day": "2026-12-01", "kind": "inputs", "note": "메모"}, 400, "1분에서 24시간"),
        ("report/sentences/none", {"text": "길게 쓴 문장"}, 404, "문장을 찾을 수 없습니다"),
    ],
)
def test_failed_save_returns_what_was_typed(
    service: ProjectService,  # noqa: F811
    path: str,
    fields: dict[str, str],
    status: int,
    message: str,
) -> None:
    u = _users(service)
    pid = _ready(service, u["kim"])
    client = _client(service)
    before = _stored(service)
    csrf = _form(client, "/", "/logout")["csrf"]
    r = client.post(f"/projects/{pid}/{path}", data={"csrf": csrf, **fields})
    assert r.status_code == status and message in html.unescape(r.text)
    failed = _failed(r.text)
    assert sorted(failed["fields"]) == sorted([k, v] for k, v in fields.items())
    assert failed["action"] == f"/projects/{pid}/{path}"
    assert failed["url"] == f"/projects/{pid}" + ("/report" if path.startswith("report") else "")
    assert _stored(service) == before
    assert "data-fields" not in client.get(f"/projects/{pid}").text  # 서버에 남기지 않는다


def _failed(page: str) -> dict[str, Any]:
    box = re.search(
        r'id="failed" data-action="([^"]*)" data-url="([^"]*)"[^>]*data-fields=\'([^\']*)\'', page
    )
    assert box, page[:500]
    return {"action": box[1], "url": box[2], "fields": json.loads(html.unescape(box[3]))}


def test_reviewer_checklist_comes_back_when_an_item_is_missing(
    service: ProjectService,  # noqa: F811
) -> None:
    u = _users(service)
    pid = _ready(service, u["kim"])
    client = _client(service, "lee")
    body = _form(client, f"/projects/{pid}", f"/projects/{pid}/gates/review")
    sent = {**body, "q.B1": ["ok"], "n.B1": ["의뢰자와 대상기술이 적혀 있다"]}
    r = client.post(f"/projects/{pid}/gates/review", data=sent)
    assert r.status_code == 409 and "판정하지 않은 항목" in r.text
    fields = _failed(r.text)["fields"]
    assert ["n.B1", "의뢰자와 대상기술이 적혀 있다"] in fields and ["q.B1", "ok"] in fields


def test_secrets_are_never_sent_back(service: ProjectService) -> None:  # noqa: F811
    _users(service)
    client = _client(service, "admin")
    csrf = _form(client, "/", "/logout")["csrf"]
    new = {"username": "kim", "display_name": "겹치는 아이디", "password": "Secret-Pass-77"}
    r = client.post("/admin/users", data={"csrf": csrf, **new, "roles": "evaluator"})
    assert r.status_code == 400
    assert "Secret-Pass-77" not in r.text
    fields = _failed(r.text)["fields"]
    assert ["display_name", "겹치는 아이디"] in fields
    assert {k for k, _ in fields} == {"username", "display_name", "roles"}


def test_stale_page_does_not_overwrite_another_evaluator(
    service: ProjectService,  # noqa: F811
) -> None:
    u = _users(service)
    pid = _ready(service, u["kim"])
    service.set_member(u["kim"], pid, "choi", True)
    kim, choi = _client(service), _client(service, "choi")
    page, url = f"/projects/{pid}", f"/projects/{pid}/engagement"
    mine, theirs = _form(kim, page, url), _form(choi, page, url)
    assert choi.post(url, data={**theirs, "scope": ["최 평가자의 범위"]}).status_code == 303
    r = kim.post(url, data={**mine, "client_request": ["김 평가자의 요구사항"]})
    assert r.status_code == 409 and "저장된 내용이 바뀌었습니다" in r.text
    assert service.engagement(u["kim"], pid).scope == "최 평가자의 범위"
    # 알림을 보고 다시 저장하면 새 화면을 기준으로 저장된다
    again = next(b for a, b in browser_forms(r.text) if a == url)
    assert kim.post(url, data={**again, "client_request": ["확인함"]}).status_code == 303
    now = service.engagement(u["kim"], pid)
    assert (now.scope, now.client_request) == ("최 평가자의 범위", "확인함")

    # 입력 화면: 같은 섹션이면 막고, 다른 섹션이면 그대로 저장한다
    page = f"/projects/{pid}/inputs"
    life, revenue = f"{page}/life", f"{page}/revenue"
    mine, other = _form(kim, page, revenue), _form(kim, page, life)
    changed = {**_form(choi, page, revenue), "revenue.base_year_revenue": ["777"]}
    assert choi.post(revenue, data=changed).status_code == 303
    assert kim.post(life, data=other).status_code == 303
    assert kim.post(revenue, data=mine).status_code == 409
    draft = service.input_draft(u["kim"], pid)[0]
    assert draft["revenue"]["base_year_revenue"] == 777


def test_unchecking_one_evidence_keeps_the_others(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    kim = u["kim"]
    pid = _full_project(service, u)
    client = _client(service)
    sentence = next(x for _, x in service.latest_report(kim, pid)[1].sentences() if x.evidence_ids)
    url = f"/projects/{pid}/report/sentences/{sentence.id}"
    text = client.get(f"/projects/{pid}/report").text
    assert text.count("자료함에서 지운 근거") == 2
    body = _form(client, f"/projects/{pid}/report", url)
    keep = sentence.evidence_ids[1]
    assert client.post(url, data={**body, "evidence": [keep]}).status_code == 303
    draft = service.latest_report(kim, pid)[1]
    assert next(x for _, x in draft.sentences() if x.id == sentence.id).evidence_ids == [keep]


def test_return_comment_is_not_cut(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    pid = _ready(service, u["kim"])
    notes = {i: {"verdict": "fix", "note": f"{i} " + "가" * 900} for i in ("B1", "B2", "B3", "B4")}
    service.return_to_evaluator(u["lee"], pid, "나" * 2000, notes)
    text = service.review_comments(u["kim"], pid)[-1]["text"]
    assert len(text) > 5000 and "[B4] B4 가" in text


def test_benchmark_numbers_are_exact() -> None:
    assert parse_form({"tech_value": "12,345,678.9", "discount_rate": "12.34567%"}) == {
        "tech_value": 12345678.9,
        "discount_rate": 0.1234567,
    }


def test_session_check(service: ProjectService) -> None:  # noqa: F811
    _users(service)
    client = _client(service)
    page = client.get("/").text
    r = client.get("/api/session")
    assert r.json() == {"user": "kim", "csrf": _form(client, "/", "/logout")["csrf"][0]}
    assert 'data-user="kim"' in page and "no-store" in r.headers["cache-control"]
    assert TestClient(create_app(service)).get("/api/session").status_code == 401
