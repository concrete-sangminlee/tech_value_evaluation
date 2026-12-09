"""Phase G1·G2: 기관 기본 문구와 기관 품질관리 점검표."""

from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient

from tve_core.auth import AuthorizationError, Role
from tve_core.engagement import (
    COMMON_STANDARDS,
    DEFAULT_LIMITATIONS,
    DEFAULT_VALUE_BASIS,
    Engagement,
    EngagementDefaults,
)
from tve_core.quality import (
    DEFAULT_CHECKLIST,
    HINTS,
    QualityReview,
    all_ok,
    parse_checklist_text,
)
from tve_core.service import ProjectService, StateError
from tve_core.storage import ProjectRow
from tve_core.web.app import create_app

from .test_e1_security import _ready, _users
from .test_workbench import PASSWORD, _login, service  # noqa: F401

CUSTOM = """
# 보고기준 심사
R1: 일반사항과 평가대상 기재 [자동:기재사항]
R2: 자료 출처와 근거 목록 [자동:출처]

# 평가요소 기준 심사
E1: 매출 추정의 근거와 보수성 [자동:매출]
E2: 할인율 구성요소의 근거
"""


# ------------------------------------------------------------------ G1 기본 문구


def test_defaults_fall_back_to_builtin_text() -> None:
    e = Engagement.for_purpose("ip_collateral", EngagementDefaults())
    assert e.value_basis == DEFAULT_VALUE_BASIS and e.standards == COMMON_STANDARDS
    assert e.limitations == DEFAULT_LIMITATIONS
    d = EngagementDefaults(
        value_basis="기관 가치 기준", standards_in_kind="상법 제299조의2", limitations=["  ", "가"]
    )
    assert d.limitations == ["가"]
    general = Engagement.for_purpose("tech_transfer", d)
    assert general.value_basis == "기관 가치 기준" and general.standards == COMMON_STANDARDS
    assert Engagement.for_purpose("in_kind_contribution", d).standards == "상법 제299조의2"
    with pytest.raises(ValueError):
        EngagementDefaults(limitations=["가"] * 21)
    with pytest.raises(ValueError):
        EngagementDefaults(value_basis="가" * 2001)


def test_institution_defaults_apply_to_new_projects_only(
    service: ProjectService,  # noqa: F811
) -> None:
    u = _users(service)
    before = service.create_project(u["kim"], "기본 문구 전", date(2026, 12, 31))
    with pytest.raises(AuthorizationError):
        service.set_engagement_defaults(u["kim"], {"value_basis": "x"})
    with pytest.raises(ValueError, match="기본 문구"):
        service.set_engagement_defaults(u["admin"], {"limitations": ["가"] * 21})
    service.set_engagement_defaults(
        u["admin"],
        {
            "value_basis": "기관 가치 기준\x07",
            "standards": "",
            "standards_in_kind": "",
            "limitations": ["기관 제한조건 1", "", "기관 제한조건 2"],
        },
    )
    assert service.engagement_defaults().value_basis == "기관 가치 기준"
    event = [e for e in service.audit.events if e.action == "institution.defaults"][-1]
    assert event.data == {"changed": ["value_basis", "limitations"]}
    # 같은 값을 다시 저장하면 감사 기록을 남기지 않는다
    count = len(service.audit.events)
    service.set_engagement_defaults(u["admin"], service.engagement_defaults().model_dump())
    assert len(service.audit.events) == count

    after = service.create_project(u["kim"], "기본 문구 후", date(2026, 12, 31))
    e = service.engagement(u["kim"], after)
    assert e.value_basis == "기관 가치 기준"
    assert e.limitations == ["기관 제한조건 1", "기관 제한조건 2"]
    assert e.standards == COMMON_STANDARDS
    # 기관 문구를 다시 바꿔도 이미 만든 프로젝트는 그대로다
    service.set_engagement_defaults(u["admin"], {"value_basis": "또 바꾼 문구"})
    assert service.engagement(u["kim"], after).value_basis == "기관 가치 기준"
    # 기본사항을 저장한 적 없는 예전 프로젝트(빈 값)는 지금의 기관 문구로 보인다
    with service.db.session() as s, s.begin():
        row = s.get(ProjectRow, before)
        assert row is not None
        row.engagement = None
    assert service.engagement(u["kim"], before).value_basis == "또 바꾼 문구"


def test_institution_defaults_reach_the_report(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    service.set_engagement_defaults(u["admin"], {"limitations": ["기관 고유 제한조건 문장이다."]})
    pid = _ready(service, u["kim"])
    report = service.latest_report(u["kim"], pid)
    assert report is not None
    section = next(s for s in report[1].sections if s.id == "limitations")
    assert [x.text for x in section.sentences] == ["기관 고유 제한조건 문장이다."]


# ------------------------------------------------------------------ G2 점검표


def test_checklist_text_parses_and_reports_line_numbers() -> None:
    c = parse_checklist_text(CUSTOM, " ○○기관 점검표 ", "2026-1")
    assert c.title == "○○기관 점검표 (2026-1)"
    assert c.ids == ["R1", "R2", "E1", "E2"]
    assert [i.hint for i in c.items] == ["required", "sources", "revenue", None]
    assert list(c.groups.values()) == ["보고기준 심사", "평가요소 기준 심사"]
    # 글 형식으로 다시 쓰고 읽어도 같다 (기본 점검표 포함)
    assert parse_checklist_text(c.to_text(), c.name, c.version) == c
    d = parse_checklist_text(DEFAULT_CHECKLIST.to_text(), "n")
    assert d.to_text() == DEFAULT_CHECKLIST.to_text()
    assert set(HINTS) == {i.hint for i in DEFAULT_CHECKLIST.items if i.hint}

    bad = {
        "R1: 구분 없음": "1번째 줄: 항목 앞에",
        "# a\nR1 내용": "2번째 줄: 'ID: 내용'",
        "# a\nR1: x\nR1: y": "3번째 줄: ID가 겹칩니다",
        "# a\n가나: x": "ID는 영문",
        "# a\nR1: x [자동:모름]": "자동 참고는",
        "# a\n# b\nR1: x": "항목이 없는 구분",
        "#\nR1: x": "구분 이름이 비었습니다",
        "# a\nR1: " + "가" * 501: "내용은 1~500자",
        "# a\n" + "\n".join(f"R{i}: x" for i in range(61)): "항목 60개",
        "# a": "항목이 없습니다",
    }
    for text, message in bad.items():
        with pytest.raises(ValueError, match=message):
            parse_checklist_text(text, "n")
    with pytest.raises(ValueError, match="이름을 적으세요"):
        parse_checklist_text(CUSTOM, " ")


def test_custom_checklist_drives_review_and_keeps_history(
    service: ProjectService,  # noqa: F811
) -> None:
    u = _users(service)
    pid = _ready(service, u["kim"])
    # 기본 점검표로 반려한 기록
    service.return_to_evaluator(u["lee"], pid, "", {"A2": {"verdict": "fix", "note": "근거"}})

    with pytest.raises(AuthorizationError):
        service.set_quality_checklist(u["lee"], CUSTOM, "기관", "1")
    custom = service.set_quality_checklist(u["admin"], CUSTOM, "○○기관 점검표", "2026-1")
    assert service.quality_checklist() == custom
    event = [e for e in service.audit.events if e.action == "quality.checklist"][-1]
    assert event.data["items"] == 4 and event.data["sha256"] == custom.sha256()

    # 지난 기록은 당시(기본) 점검표로 읽는다
    old = service.quality_review(u["kim"], pid)
    assert old is not None and old.checklist == DEFAULT_CHECKLIST
    assert [i.id for i, _ in old.fixes()] == ["A2"]

    # 이제 검토는 기관 점검표 항목으로 한다
    with pytest.raises(ValueError, match="없는 항목"):
        service.pass_gate(u["lee"], pid, "review", all_ok())
    partial = all_ok(checklist=custom)
    del partial["E2"]
    with pytest.raises(StateError, match="판정하지 않은 항목: E2"):
        service.pass_gate(u["lee"], pid, "review", partial)
    service.pass_gate(u["lee"], pid, "review", all_ok(checklist=custom))
    review = service.quality_review(u["kim"], pid)
    assert review is not None and review.checklist.title == "○○기관 점검표 (2026-1)"
    assert review.counts() == {"ok": 4, "fix": 0, "na": 0, "blank": 0}

    # 점검표를 기본으로 되돌려도 이미 통과한 검토는 유효하고 기록은 기관 점검표로 남는다
    service.clear_quality_checklist(u["admin"])
    assert service.quality_checklist() == DEFAULT_CHECKLIST
    service.pass_gate(u["park"], pid, "approval")
    kept = service.quality_review(u["kim"], pid)
    assert kept is not None and kept.checklist.ids == ["R1", "R2", "E1", "E2"]


def test_review_without_checklist_snapshot_reads_as_default() -> None:
    review = QualityReview.model_validate(
        {
            "items": {"V5": {"verdict": "fix", "note": "매뉴얼"}},
            "by": "lee",
            "at": "2026-12-08T10:00:00+00:00",
            "report_sha256": "a" * 64,
            "outcome": "returned",
        }
    )
    assert review.checklist == DEFAULT_CHECKLIST
    assert review.counts()["blank"] == 15 and [i.id for i, _ in review.fixes()] == ["V5"]


def test_admin_screens_for_defaults_and_checklist(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    pid = _ready(service, u["kim"])

    admin = TestClient(create_app(service), follow_redirects=False)
    token = _login(admin, "admin")
    html = admin.get("/admin/institution").text
    assert 'id="defaults"' in html and 'id="checklist"' in html
    assert "B1: 기본사항의 특정" in html and "[자동:기본사항]" in html
    assert "기본 점검표(실무가이드" not in html  # 기본 점검표일 때는 되돌리기 버튼이 없다

    r = admin.post(
        "/admin/institution/defaults",
        data={"csrf": token, "value_basis": "화면에서 적은 가치 기준", "limitations": "가\n\n나"},
    )
    assert r.status_code == 303 and r.headers["location"].endswith("#defaults")
    assert service.engagement_defaults().limitations == ["가", "나"]

    r = admin.post(
        "/admin/institution/checklist",
        data={"csrf": token, "name": "기관 점검표", "version": "1", "text": "# a\nR1 틀림"},
    )
    assert r.status_code == 400 and "2번째 줄" in r.text
    r = admin.post(
        "/admin/institution/checklist",
        data={"csrf": token, "name": "기관 점검표", "version": "1", "text": CUSTOM},
    )
    assert r.status_code == 303
    html = admin.get("/admin/institution").text
    assert "기관 점검표 (1)" in html and "기본 점검표(실무가이드" in html

    # 검토 화면이 기관 점검표 항목과 자동 참고를 보여 주고, 그 항목으로 검토를 통과시킨다
    reviewer = TestClient(create_app(service), follow_redirects=False)
    rtoken = _login(reviewer, "lee")
    html = reviewer.get(f"/projects/{pid}").text
    assert html.count('name="q.') == 4 * 3 and "기관 점검표 (1)" in html
    assert '<span class="muted">· QA 오류' not in html  # 'QA' 참고는 기관 점검표에 없다
    data = {"csrf": rtoken} | {f"q.{i}": "ok" for i in ("R1", "R2", "E1", "E2")}
    assert reviewer.post(f"/projects/{pid}/gates/review", data=data).status_code == 303
    html = reviewer.get(f"/projects/{pid}").text
    assert "품질관리 점검표: 검토 통과" in html

    r = admin.post("/admin/institution/checklist/clear", data={"csrf": token})
    assert r.status_code == 303 and service.quality_checklist() == DEFAULT_CHECKLIST
    service.create_user("kang", "감사자", PASSWORD, [Role.AUDITOR], by=u["admin"])
    auditor = TestClient(create_app(service), follow_redirects=False)
    _login(auditor, "kang")
    audit = auditor.get("/audit").text
    assert "점검표 변경" in audit and "기본 문구 수정" in audit
