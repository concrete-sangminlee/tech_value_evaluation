"""Phase K: 기관 보고서 번호 체계(K1)와 검토 점검표의 유사 사례 참고(K2)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from tve_core import reportno
from tve_core.archive import AssumptionRange
from tve_core.institution import InstitutionProfile
from tve_core.pilot import KST
from tve_core.quality import all_ok
from tve_core.service import ProjectService
from tve_core.web.app import create_app
from tve_core.web.quality_view import similar_hints

from .test_e1_security import _ready, _users
from .test_workbench import _csrf, _login, service  # noqa: F401

# ------------------------------------------------------------------ K1 번호 형식


def test_format_validate_and_render() -> None:
    assert reportno.validate("") == reportno.DEFAULT_FORMAT
    # 기본 형식은 예전 번호와 같은 모양 (연도-프로젝트 앞 6자-판 2자리)
    assert reportno.example(reportno.DEFAULT_FORMAT) == "TVE-2026-3FA2C1-01"
    assert reportno.example("기평-{YYYY}-{SEQ:4}") == "기평-2026-0012"
    assert reportno.example("{PURPOSE}{YY}{MM}-{SEQ:3}-{REV:2}") == "IP2612-012-01"
    assert reportno.example(" 제{SEQ}호 ") == "제12호"

    for bad, msg in [
        ("기평-{YEAR}-{SEQ}", "모르는 자리표시자"),
        ("기평-{YYYY}", "SEQ"),
        ("기평<{SEQ}>", "쓸 수 있습니다"),
        ("{SEQ:12}", "자릿수"),
        ("가" * 60 + "{SEQ}", "64자"),
        ("{seq}", "모르는 자리표시자"),
    ]:
        with pytest.raises(ValueError, match=msg):
            reportno.validate(bad)
    with pytest.raises(ValidationError):
        InstitutionProfile(report_no_format="{ID")  # 닫히지 않은 괄호는 글자로 남아 거부된다

    # 일련번호 범위: 연도가 있으면 한국 시간 기준 그해, 없으면 전체
    new_year_kst = datetime(2026, 12, 31, 16, 0, tzinfo=UTC)  # 한국 시간 2027-01-01 01:00
    assert reportno.seq_scope("{YYYY}-{SEQ}", new_year_kst) == "2027"
    assert reportno.seq_scope("제{SEQ}호", new_year_kst) == "all"
    assert not reportno.uses_seq("{ID}-{REV}")


def _issue(svc: ProjectService, u: dict[str, object]) -> str:
    pid = _ready(svc, u["kim"])  # type: ignore[arg-type]
    svc.pass_gate(u["lee"], pid, "review", all_ok())  # type: ignore[arg-type]
    svc.pass_gate(u["park"], pid, "approval")  # type: ignore[arg-type]
    no = svc.issue(u["park"], pid).report_no  # type: ignore[arg-type]
    assert no is not None
    return no


def test_issue_uses_institution_format_and_sequence(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    first = _issue(service, u)  # 기본 형식
    assert first.startswith(f"TVE-{datetime.now(KST).year}-") and first.endswith("-01")

    profile = service.institution().model_copy(update={"report_no_format": "기평-{YYYY}-{SEQ:4}"})
    service.set_institution(u["admin"], profile)
    year = datetime.now(KST).year
    assert _issue(service, u) == f"기평-{year}-0001"
    assert _issue(service, u) == f"기평-{year}-0002"

    # 연도 없는 형식은 따로 이어서 센다
    service.set_institution(
        u["admin"], profile.model_copy(update={"report_no_format": "제{SEQ}호"})
    )
    assert _issue(service, u) == "제1호"

    ready = {i.label: i for i in service.readiness(u["admin"])}
    assert ready["보고서 번호 형식"].status == "ok"
    assert "제12호" in ready["보고서 번호 형식"].detail


def test_institution_form_rejects_bad_format(service: ProjectService) -> None:  # noqa: F811
    _users(service)
    with TestClient(create_app(service), follow_redirects=False) as client:
        _login(client, "admin")
        html = client.get("/admin/institution").text
        assert 'name="report_no_format"' in html and "TVE-2026-3FA2C1-01" in html
        token = _csrf(client, "/admin/institution")
        form = {"csrf": token, "name": "가상평가원", "report_no_format": "기평-{YYYY}"}
        r = client.post("/admin/institution", data=form)
        assert r.status_code == 303
        page = client.get(r.headers["location"]).text
        assert "{SEQ}" in page and "일련번호" in page  # 사람이 읽는 오류 문구
        assert service.institution().report_no_format == reportno.DEFAULT_FORMAT

        form["report_no_format"] = "기평-{YYYY}-{SEQ:3}"
        assert client.post("/admin/institution", data=form).status_code == 303
        assert service.institution().report_no_format == "기평-{YYYY}-{SEQ:3}"
        assert "기평-2026-012" in client.get("/admin/institution").text


# ------------------------------------------------------------------ K2 검토 점검표 참고


def test_similar_hints_text() -> None:
    rows = [
        AssumptionRange(
            key="discount_rate",
            label="할인율",
            unit="rate",
            current=0.3,
            low=0.18,
            median=0.2,
            high=0.22,
            cases=3,
            status="outside",
        ),
        AssumptionRange(
            key="economic_life", label="경제적 수명", unit="years", current=8, status="inside"
        ),
    ]
    lines = similar_hints(rows)
    assert lines[0].startswith(
        "유사 과거 평가 3건 대비 범위 밖: 할인율 30.00% (유사 18.00%~22.00%)"
    )
    assert lines[1] == "유사 과거 평가 범위 안: 경제적 수명"
    assert similar_hints([rows[0].model_copy(update={"status": "few"})]) == [
        "유사 과거 평가가 3건 미만이라 가정 범위를 판정하지 않았습니다"
    ]


def test_reviewer_checklist_shows_similar_hint(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    pid = _ready(service, u["kim"])
    with TestClient(create_app(service), follow_redirects=False) as client:
        _login(client, "lee")
        html = client.get(f"/projects/{pid}").text
        assert "가정 범위를 판정하지 않았습니다" in html  # 비교할 과거 평가가 아직 없다
        assert any(e.action == "archive.similar" for e in service.audit.events)
        _login(client, "kim")  # 평가자 화면은 계산하지 않는다
        before = len(service.audit.events)
        client.get(f"/projects/{pid}")
        assert not any(e.action == "archive.similar" for e in service.audit.events[before:])
