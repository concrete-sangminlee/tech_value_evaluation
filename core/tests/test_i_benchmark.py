"""Phase I: 과거 보고서 대조(I1)와 할 일 목록(I2)."""

from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient

from tve_core.auth import AuthorizationError
from tve_core.benchmark import CASH_FLOW_HINT, Benchmark, form_value, parse_form
from tve_core.benchmark import ITEM_BY_KEY as ITEMS
from tve_core.pilot import to_csv
from tve_core.quality import all_ok
from tve_core.service import ProjectService
from tve_core.web.app import create_app

from .test_e1_security import _ready, _users
from .test_workbench import _login, service  # noqa: F401


def _exact(svc: ProjectService, user: object, pid: str) -> dict[str, float]:
    r = svc.latest_valuation(user, pid)[2]  # type: ignore[arg-type,index]
    return {
        "tech_value": round(r.tech_value, 1),  # 보고서에 적힌 대로 반올림한 값
        "business_value": r.business_value,
        "discount_rate": r.discount_rate.rate,
        "economic_life": r.economic_life.years,
        "contribution": r.contribution.value,
    }


# ------------------------------------------------------------------ I1 과거 보고서 대조


def test_parse_form_and_validation() -> None:
    values = parse_form({"tech_value": "1,234.5", "discount_rate": "12.5%", "economic_life": ""})
    assert values == {"tech_value": 1234.5, "discount_rate": 0.125}
    assert form_value(ITEMS["discount_rate"], 0.125) == "12.5"
    with pytest.raises(ValueError, match="할인율: 숫자"):
        parse_form({"discount_rate": "약 12"})
    with pytest.raises(ValueError, match="0~100%"):
        Benchmark(values=parse_form({"contribution": "150"}))
    with pytest.raises(ValueError, match="모르는"):
        Benchmark(values={"magic": 1.0})
    with pytest.raises(ValueError, match="숫자"):
        Benchmark(values={"tech_value": float("nan")})


def test_benchmark_matches_and_points_to_inputs(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    pid = _ready(service, u["kim"])
    assert service.benchmark_comparison(u["kim"], pid).status == "none"
    exact = _exact(service, u["kim"], pid)

    with pytest.raises(AuthorizationError):
        service.set_benchmark(u["lee"], pid, exact)  # 검토자
    with pytest.raises(AuthorizationError):
        service.set_benchmark(u["dual"], pid, exact)  # 참여하지 않은 평가자
    with pytest.raises(ValueError, match="하나 이상"):
        service.set_benchmark(u["kim"], pid, {})

    service.set_benchmark(
        u["kim"], pid, {**exact, "royalty_rate": 0.03}, report_no="2025-기평-001\x07"
    )
    cmp = service.benchmark_comparison(u["lee"], pid)  # 검토자도 본다
    assert cmp.status == "match" and cmp.hints == []
    royalty = next(r for r in cmp.rows if r.key == "royalty_rate")
    assert royalty.actual is None and not royalty.match  # 로열티공제법을 쓰지 않은 평가
    assert service.benchmark(u["kim"], pid).report_no == "2025-기평-001"  # type: ignore[union-attr]

    # 할인율이 다르면 할인율 입력을 안내한다
    service.set_benchmark(u["kim"], pid, {**exact, "discount_rate": exact["discount_rate"] + 0.01})
    cmp = service.benchmark_comparison(u["kim"], pid)
    row = next(r for r in cmp.rows if r.key == "discount_rate")
    assert cmp.status == "differ" and not row.match and round(row.diff_pct or 0, 2) == -1.0
    assert any("무위험수익률" in h for h in cmp.hints)

    # 할인율·수명·기여도가 같은데 금액만 다르면 현금흐름 입력을 안내한다
    service.set_benchmark(u["kim"], pid, {**exact, "tech_value": exact["tech_value"] * 1.05})
    cmp = service.benchmark_comparison(u["kim"], pid)
    assert cmp.status == "differ" and cmp.hints[0] == CASH_FLOW_HINT
    assert round(cmp.max_diff_pct or 0, 1) == 4.8

    service.clear_benchmark(u["kim"], pid)
    assert service.benchmark(u["kim"], pid) is None
    actions = [e.action for e in service.audit.query(pid)]
    assert actions.count("benchmark.update") == 3 and "benchmark.clear" in actions

    # 파일럿 지표에 들어간다
    service.set_benchmark(u["kim"], pid, exact)
    report = service.pilot_report(u["admin"])
    assert report.projects[0].benchmark_status == "match"
    assert report.summary()["benchmarked"] == report.summary()["benchmark_matched"] == 1
    assert ",일치," in to_csv(report)


# ------------------------------------------------------------------ I2 할 일 목록


def test_worklist_follows_the_flow_and_separation_of_duties(
    service: ProjectService,  # noqa: F811
) -> None:
    u = _users(service)

    def todo(name: str) -> list[str]:
        return [w.step.label for w in service.worklist(u[name])]

    pid = service.create_project(u["kim"], "할 일", date(2026, 12, 31))
    assert todo("kim") == ["입력·파라미터 확정"] and todo("lee") == []
    service.delete_project(u["admin"], pid, "시험")

    pid = _ready(service, u["kim"])
    assert todo("kim") == [] and todo("lee") == ["검토"] and todo("dual") == ["검토"]
    assert todo("park") == [] and todo("both") == ["검토"]

    service.return_to_evaluator(u["lee"], pid, "근거 보완 필요\n둘째 줄")
    kim = service.worklist(u["kim"])
    assert [w.step.key for w in kim] == ["returned"] and kim[0].note == "근거 보완 필요"
    assert todo("lee") == ["재검토 (반려 후)"]

    service.pass_gate(u["lee"], pid, "review", all_ok())
    assert todo("kim") == [] and todo("lee") == [] and todo("park") == ["최종 승인"]
    assert todo("both") == ["최종 승인"]
    service.pass_gate(u["park"], pid, "approval")
    assert todo("park") == ["발행"] and todo("lee") == []
    service.issue(u["park"], pid)
    assert all(todo(n) == [] for n in ("kim", "lee", "park", "both", "dual"))
    assert service.next_steps(u["kim"])[pid] == "발행됨"

    with pytest.raises(AuthorizationError):  # 참여하지 않은 평가자에게는 보이지 않는다
        service.project(u["choi"], pid)
    assert todo("choi") == []


# ------------------------------------------------------------------ 화면


def test_benchmark_and_worklist_screens(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    pid = _ready(service, u["kim"])
    exact = _exact(service, u["kim"], pid)
    client = TestClient(create_app(service), follow_redirects=False)

    token = _login(client, "kim")
    home = client.get("/").text
    assert "<button>만들기</button>" in home and "다음 단계" in home
    page = client.get(f"/projects/{pid}").text
    assert 'id="benchmark"' in page and "과거 보고서 수치 적기" in page
    form = {
        "csrf": token,
        "report_no": "2025-001",
        "issued_on": "2025-06-30",
        "tech_value": f"{exact['tech_value']:,.1f}",
        "discount_rate": f"{exact['discount_rate'] * 100:.4f}",
        "economic_life": f"{exact['economic_life']:.2f}",
    }
    assert client.post(f"/projects/{pid}/benchmark", data=form).status_code == 303
    page = client.get(f"/projects/{pid}").text
    assert "적은 항목이 모두 허용 오차 안에" in page and "2025-001" in page
    bad = {**form, "discount_rate": "abc"}
    client.post(f"/projects/{pid}/benchmark", data=bad)
    assert "할인율: 숫자" in client.get(f"/projects/{pid}").text
    assert client.post(f"/projects/{pid}/benchmark/clear", data={"csrf": token}).status_code == 303

    _login(client, "lee")
    home = client.get("/").text
    assert "내 할 일" in home and "검토</span>" in home and f"/projects/{pid}#gates" in home
