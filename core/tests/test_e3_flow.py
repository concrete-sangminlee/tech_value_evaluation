"""Phase E3 사용 흐름: 실사용 점검에서 막혔던 흐름을 재현하고 풀렸는지 확인한다."""

from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient
from tve_engine.io import read_document

from tve_core.auth import Role
from tve_core.quality import all_ok
from tve_core.service import ProjectService, StateError
from tve_core.web.app import create_app
from tve_core.web.forms import FormError, _number, _royalty_post

from .conftest_engine import EXAMPLE
from .test_e1_security import _ready, _users
from .test_workbench import PASSWORD, _csrf, _login, service  # noqa: F401


def test_failed_analysis_does_not_block_confirmation(
    service: ProjectService,  # noqa: F811
) -> None:
    from tve_core.service import ProjectService as Svc

    svc = Svc(service.settings.model_copy())
    svc.gateway = None  # LLM 없이 분석을 돌리면 실패한다
    u = _users(svc)
    pid = svc.create_project(u["kim"], "분석 실패", date(2026, 12, 31))
    svc.upload(u["kim"], pid, "a.txt", "회사명: 테스트\n내용".encode())
    job = svc.job(u["kim"], svc.run_analysis(u["kim"], pid, ["extraction"]))
    assert job["status"] == "failed"
    # 평가자가 직접 입력하면 확정·산정까지 갈 수 있다
    assert svc.set_input(u["kim"], pid, read_document(EXAMPLE)) == []
    svc.confirm_parameters(u["kim"], pid)
    svc.run_valuation(u["kim"], pid)


def test_failed_post_returns_to_previous_page(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    client = TestClient(create_app(service), follow_redirects=False)
    token = _login(client, "kim")
    assert client.get("/").headers["referrer-policy"] == "same-origin"
    pid = service.create_project(u["kim"], "p", date(2026, 12, 31))
    back = f"http://testserver/projects/{pid}"
    r = client.post(f"/projects/{pid}/valuation", data={"csrf": token}, headers={"referer": back})
    assert r.status_code == 303 and r.headers["location"] == f"/projects/{pid}"
    # 다른 출처나 // 경로로는 보내지 않는다 (열린 리다이렉트 방지)
    for evil in ("https://evil.example/x", "http://testserver//evil.example/x"):
        r = client.post(
            f"/projects/{pid}/valuation", data={"csrf": token}, headers={"referer": evil}
        )
        assert r.headers["location"] == f"/projects/{pid}"


def test_admin_user_table_roles_and_deactivation(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    client = TestClient(create_app(service), follow_redirects=False)
    token = _login(client, "admin")
    html = client.get("/admin/users").text
    assert "kim" in html and "역할 저장" in html

    client.post("/admin/users/lee/roles", data={"csrf": token, "roles": ["reviewer", "approver"]})
    lee = service.login("lee", PASSWORD)[0]
    assert lee is not None and lee.has(Role.APPROVER)
    client.post("/admin/users/kim/active", data={"csrf": token, "active": "0"})
    assert service.login("kim", PASSWORD)[0] is None
    client.post("/admin/users/kim/active", data={"csrf": token, "active": "1"})
    assert service.login("kim", PASSWORD)[0] is not None

    # 마지막 관리자는 스스로를 잠글 수 없다
    with pytest.raises(ValueError, match="자기 계정"):
        service.set_user_active(u["admin"], "admin", False)
    with pytest.raises(ValueError, match="관리자가 한 명"):
        service.set_user_roles(u["admin"], "admin", [Role.EVALUATOR])
    actions = {e.action for e in service.audit.events}
    assert {"user.roles", "user.active"} <= actions


def test_comparable_base_rate_drops_empty_industry_block() -> None:
    royalty = {
        "model": "model_1",
        "base_rate": {
            "method": "comparable",
            "industry": {"industry_code": None, "q1": None, "median": None, "q3": None},
        },
        "adjustment": {"value": 1.0},
    }
    _royalty_post(royalty)
    assert "industry" not in royalty["base_rate"]


@pytest.mark.parametrize("raw", ["inf", "NaN", "1e300", "-1e16"])
def test_form_numbers_reject_non_finite_and_huge(raw: str) -> None:
    with pytest.raises(FormError):
        _number(raw, "매출")
    assert _number("1,234.5", "매출") == 1234.5


def test_project_page_shows_concluded_value(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    pid = _ready(service, u["kim"])
    client = TestClient(create_app(service), follow_redirects=False)
    _login(client, "kim")
    html = client.get(f"/projects/{pid}").text
    assert "최종 평가액" in html and "기술요소법" in html


def test_rebuilding_report_keeps_evaluator_work(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    pid = _ready(service, u["kim"])
    draft = service.latest_report(u["kim"], pid)[1]  # type: ignore[index]
    written = [x for _, x in draft.sentences() if x.origin == "evaluator"]
    assert written
    approved = {s.id for s in draft.sections if s.approved}
    assert approved

    _report_again = service.build_report(u["kim"], pid)[0]
    texts = {x.text for _, x in _report_again.sentences()}
    assert all(x.text in texts for x in written)
    # 같은 산정 결과로 다시 만들면 승인 표시도 남는다
    assert approved <= {s.id for s in _report_again.sections if s.approved}

    # 산정을 다시 하면 문장은 남지만 승인은 다시 해야 한다
    service.run_valuation(u["kim"], pid)
    rebuilt = service.build_report(u["kim"], pid)[0]
    assert all(x.text in {y.text for _, y in rebuilt.sentences()} for x in written)
    assert not any(s.approved for s in rebuilt.sections)


def test_only_one_revision_per_issued_version(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    pid = _ready(service, u["kim"])
    service.pass_gate(u["lee"], pid, "review", all_ok())
    service.pass_gate(u["park"], pid, "approval")
    service.issue(u["park"], pid)
    rev = service.create_revision(u["kim"], pid, "오기 정정")
    with pytest.raises(StateError, match=rev):
        service.create_revision(u["kim"], pid, "또 정정")


# 보고서 품질 ----------------------------------------------------------------


def _docx_text(data: bytes) -> str:
    import io

    import docx

    doc = docx.Document(io.BytesIO(data))
    parts = [p.text for p in doc.paragraphs]
    for t in doc.tables:
        parts += [c.text for row in t.rows for c in row.cells]
    footer = doc.sections[0].footer._element.xml
    return "\n".join(parts) + footer


def test_issued_report_has_number_signatures_and_honest_ai_notice(
    service: ProjectService,  # noqa: F811
) -> None:
    u = _users(service)
    pid = _ready(service, u["kim"])
    draft_text = _docx_text(service.report_docx(u["kim"], pid))
    # LLM을 쓰지 않았으니 활용했다고 적지 않는다
    assert "활용되지 않았다" in draft_text and "활용되었으며" not in draft_text
    assert "(발행 시 기재)" in draft_text and 'w:instr="PAGE"' in draft_text
    assert "백만원와" not in draft_text and "수익접근법(기술요소법)" in draft_text

    service.pass_gate(u["lee"], pid, "review", all_ok())
    service.pass_gate(u["park"], pid, "approval")
    issued = service.issue(u["park"], pid)
    assert issued.report_no and issued.report_no.startswith("TVE-")
    roles = [(x.role, x.username) for x in issued.signatures]
    assert ("평가자", "kim") in roles and ("검토자", "lee") in roles and ("승인자", "park") in roles
    text = _docx_text(service.report_docx(u["kim"], pid))
    assert issued.report_no in text and "발행일" in text and "외부 제출 금지" not in text
    hwpx = service.report_hwpx(u["kim"], pid)
    assert hwpx[:2] == b"PK"


def test_particles_follow_the_filled_value() -> None:
    from tve_core.reports.josa import attach

    assert attach("1,234.5백만원", "와") == "1,234.5백만원과"
    assert attach("4.20%", "을") == "4.20%를"
    assert attach("12.30%", "으로") == "12.30%로"
    assert attach("5년", "로") == "5년으로"
    assert attach("3년 (반올림)", "를") == "3년 (반올림)을"


def test_scenario_table_describes_actual_overrides() -> None:
    from tve_core.reports.tables import scenario_changes

    text = scenario_changes({"discount_rate": {"rate": 0.25}, "economic_life": {"years": 4}})
    assert text == "할인율 25.00%; 경제적 수명 4년"


def test_in_kind_tables_show_per_share_in_won_and_no_internal_codes() -> None:
    from pathlib import Path

    from tve_engine import evaluate, load_input

    from tve_core.reports.tables import in_kind_checks_table, in_kind_summary_table

    example = Path(__file__).resolve().parents[2] / "engine" / "examples" / "in_kind_example.yaml"
    inp = load_input(example)
    data = inp.model_dump(mode="json")
    data["in_kind"]["shares"] = 10_000
    from tve_engine import ValuationInput

    inp = ValuationInput.model_validate(data)
    result = evaluate(inp)
    rows = dict(in_kind_summary_table(inp, result).rows)  # type: ignore[arg-type]
    assert rows["주당 출자 가액"].endswith("원") and rows["주당 출자 가액"] != "0원"
    checks = in_kind_checks_table(inp, result)
    flat = " ".join(" ".join(r) for r in checks.rows)
    assert "IK_" not in flat and "['" not in flat
