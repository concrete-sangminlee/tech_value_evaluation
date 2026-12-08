"""Phase F2: 내부 품질관리 점검표 (실무가이드 <표 8>, 품질관리지침)."""

from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient
from tve_engine.io import read_document

from tve_core.quality import CHECKLIST, QualityReview, Verdict, all_ok, parse_checklist
from tve_core.service import ProjectService, StateError
from tve_core.storage import ProjectRow
from tve_core.web.app import create_app

from .conftest_engine import EXAMPLE
from .test_e1_security import _ready, _users
from .test_workbench import _login, service  # noqa: F401


def test_checklist_covers_table_8_and_validates() -> None:
    assert len(CHECKLIST) == 16
    assert {i.group for i in CHECKLIST} == {"basic", "factors", "valuation"}
    labels = " ".join(i.label for i in CHECKLIST)
    for article in ("제14조", "제71조", "제66조", "제37조", "제43조", "제42조", "제45조"):
        assert article in labels
    with pytest.raises(ValueError, match="없는 항목"):
        parse_checklist({"Z9": "ok"})
    with pytest.raises(ValueError, match="판정"):
        parse_checklist({"B1": "good"})
    with pytest.raises(ValueError, match="1000자"):
        parse_checklist({"B1": {"verdict": "ok", "note": "가" * 1001}})
    items = parse_checklist({"B1": {"verdict": "", "note": " 메모\x07 "}})
    assert items["B1"].verdict is None and items["B1"].note == "메모"


def test_review_requires_complete_checklist_without_fixes(
    service: ProjectService,  # noqa: F811
) -> None:
    u = _users(service)
    pid = _ready(service, u["kim"])
    with pytest.raises(StateError, match="점검표를 작성"):
        service.pass_gate(u["lee"], pid, "review")
    partial = all_ok()
    del partial["V5"]
    with pytest.raises(StateError, match="판정하지 않은 항목: V5"):
        service.pass_gate(u["lee"], pid, "review", partial)
    fixing = all_ok() | {"A2": {"verdict": "fix", "note": "시장점유율 근거 보완"}}
    with pytest.raises(StateError, match="보완 항목"):
        service.pass_gate(u["lee"], pid, "review", fixing)
    # 승인자는 검토 점검표 없이 승인할 수 없다
    with pytest.raises(Exception, match="검토"):
        service.pass_gate(u["park"], pid, "approval")

    marks = all_ok() | {"V5": {"verdict": "na", "note": "기관 자체 매뉴얼 없음"}}
    service.pass_gate(u["lee"], pid, "review", marks)
    review = service.quality_review(u["park"], pid)
    assert review is not None and review.outcome == "passed" and review.by == "lee"
    assert review.counts() == {"ok": 15, "fix": 0, "na": 1, "blank": 0}
    event = [e for e in service.audit.events if e.action == "quality.review"][-1]
    assert event.data["counts"]["na"] == 1 and "매뉴얼" not in str(event.data)
    service.pass_gate(u["park"], pid, "approval")
    service.issue(u["park"], pid)


def test_approval_only_for_the_reviewed_report(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    pid = _ready(service, u["kim"])
    service.pass_gate(u["lee"], pid, "review", all_ok())
    # 점검표가 다른 보고서 내용에 대한 것이면 승인할 수 없다 (방어적 확인)
    with service.db.session() as s, s.begin():
        row = s.get(ProjectRow, pid)
        assert row is not None and row.quality_review is not None
        row.quality_review = {**row.quality_review, "report_sha256": "0" * 64}
    with pytest.raises(StateError, match="바뀌었습니다"):
        service.pass_gate(u["park"], pid, "approval")
    # 평가자가 보고서를 고치면 검토 단계가 풀려 다시 검토를 받아야 한다
    service.pass_gate(u["lee"], pid, "review", all_ok())
    service.add_sentence(u["kim"], pid, "opinion", "검토 뒤에 덧붙인 문장이다.")
    service.approve_section(u["kim"], pid, "opinion")
    with pytest.raises(Exception, match=r"검토|바뀌었습니다"):
        service.pass_gate(u["park"], pid, "approval")


def test_return_with_checklist_attaches_fix_items(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    pid = _ready(service, u["kim"])
    with pytest.raises(ValueError, match="의견을 적으세요: A2"):
        service.return_to_evaluator(u["lee"], pid, "", {"A2": {"verdict": "fix"}})
    service.return_to_evaluator(
        u["lee"],
        pid,
        "",
        {"A2": {"verdict": "fix", "note": "점유율 근거 없음"}, "B1": {"verdict": "ok"}},
    )
    comment = service.review_comments(u["kim"], pid)[-1]
    assert comment["text"] == "품질관리 보완: [A2] 점유율 근거 없음"
    review = service.quality_review(u["kim"], pid)
    assert review is not None and review.outcome == "returned"
    assert review.items["A2"].verdict == Verdict.FIX
    assert [i.id for i, _ in review.fixes()] == ["A2"]
    # 반려 뒤에는 승인할 수 없고, 다시 검토할 때 점검표를 새로 채운다
    with pytest.raises(StateError):
        service.pass_gate(u["park"], pid, "approval")
    service.return_to_evaluator(
        u["lee"], pid, "추가 의견", {"A2": {"verdict": "fix", "note": "재"}}
    )
    assert service.review_comments(u["kim"], pid)[-1]["text"] == (
        "추가 의견 (품질관리 보완: [A2] 재)"
    )
    service.pass_gate(u["lee"], pid, "review", all_ok())
    passed = service.quality_review(u["kim"], pid)
    assert passed is not None and passed.outcome == "passed"


def test_checklist_screen_hints_and_read_only_views(
    service: ProjectService,  # noqa: F811
) -> None:
    u = _users(service)
    pid = service.create_project(u["kim"], "점검 화면", date(2026, 12, 31))
    assert service.set_input(u["kim"], pid, read_document(EXAMPLE)) == []
    service.confirm_parameters(u["kim"], pid)
    service.run_valuation(u["kim"], pid)
    service.build_report(u["kim"], pid)

    reviewer = TestClient(create_app(service), follow_redirects=False)
    token = _login(reviewer, "lee")
    html = reviewer.get(f"/projects/{pid}").text
    assert 'id="quality"' in html and html.count('name="q.') == 16 * 3
    # 자동 점검 참고: 평가 기본사항 빈 항목, 필수 기재사항 QA, 평점 근거 메모
    assert "평가 기본사항 빈 항목: 의뢰자" in html
    assert "근거 메모 없는 항목" in html
    assert "적용: 수익접근법(기술요소법)" in html

    r = reviewer.post(
        f"/projects/{pid}/return",
        data={"csrf": token, "comment": "", "q.B2": "fix", "n.B2": "의뢰자 미기재"},
    )
    assert r.status_code == 303
    assert "[B2] 의뢰자 미기재" in service.review_comments(u["kim"], pid)[-1]["text"]
    html = reviewer.get(f"/projects/{pid}").text
    # 이전 판정이 채워져 있다
    assert 'name="q.B2" value="fix" checked' in html and 'value="의뢰자 미기재"' in html

    evaluator = TestClient(create_app(service), follow_redirects=False)
    _login(evaluator, "kim")
    html = evaluator.get(f"/projects/{pid}").text
    assert 'id="quality"' not in html
    assert "품질관리 점검표: 보완 요청" in html and "B2 보완: 의뢰자 미기재" in html


def test_review_model_round_trip() -> None:
    review = QualityReview.model_validate(
        {
            "items": {"B1": {"verdict": "ok", "note": ""}},
            "by": "lee",
            "at": "2026-12-08T10:00:00+00:00",
            "report_sha256": "a" * 64,
            "outcome": "returned",
        }
    )
    assert review.counts()["blank"] == 15 and review.fixes() == []
