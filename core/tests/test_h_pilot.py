"""Phase H: 초안 문장 삭제(H1), 작업 시간 기록(H2), 파일럿 지표(H3), 운영 준비 점검(H4)."""

from __future__ import annotations

import io
import json
import zipfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tve_core import admin
from tve_core.audit import AuditEvent
from tve_core.auth import AuthorizationError, Role
from tve_core.clock import KST
from tve_core.evidence.models import Evidence, Reliability, SourceType
from tve_core.institution import InstitutionProfile, Qualification
from tve_core.pilot import (
    PilotReport,
    _cell,
    active_minutes,
    draft_usage,
    stage_times,
    to_csv,
    to_json,
)
from tve_core.quality import all_ok
from tve_core.reports import ReportDraft
from tve_core.reports.builder import refresh_evidence_table
from tve_core.reports.models import Sentence
from tve_core.service import ProjectService, StateError
from tve_core.storage import ReportRow
from tve_core.timelog import TimeLog, format_minutes, parse_minutes
from tve_core.web.app import create_app

from .test_e1_security import _ready, _users
from .test_workbench import PASSWORD, _login, service  # noqa: F401

AI_TEXT = ["AI가 쓴 첫째 문장이다.", "AI가 쓴 둘째 문장이다.", "AI가 쓴 셋째 문장이다."]


def _inject(svc: ProjectService, pid: str) -> str:
    """LLM 없이 만든 초안에 AI·분석 결과 문장을 넣는다. 넣은 섹션 ID를 돌려준다."""
    with svc.db.session() as s, s.begin():
        row = s.scalars(
            select(ReportRow).where(ReportRow.project_id == pid).order_by(ReportRow.id.desc())
        ).first()
        assert row is not None
        draft = ReportDraft.model_validate(row.draft)
        section = next(
            x for x in draft.sections if x.id not in ("limitations", "overview", "qualification")
        )
        draft.evidence["ev_h"] = Evidence(
            id="ev_h", source_type=SourceType.EVALUATOR, reliability=Reliability.C, note="시험 근거"
        )
        section.sentences += [
            Sentence(id=f"ai{i}", text=t, origin="ai", evidence_ids=["ev_h"])
            for i, t in enumerate(AI_TEXT)
        ]
        section.sentences.append(
            Sentence(id="fd0", text="분석 결과 문장이다.", origin="finding", evidence_ids=["ev_h"])
        )
        refresh_evidence_table(draft)  # 저장할 때처럼 근거 목록도 본문과 맞춘다
        row.draft = draft.model_dump(mode="json")
    return section.id


def _event(seq: int, at: datetime, actor: str, action: str, **data: object) -> AuditEvent:
    return AuditEvent(
        seq=seq, at=at, actor=actor, action=action, subject="p", data=data, prev_hash="", hash=""
    )


# ------------------------------------------------------------------ 순수 함수


def test_stage_times_and_active_minutes() -> None:
    t0 = datetime(2027, 1, 4, 0, 0, tzinfo=UTC)
    events = [
        _event(1, t0, "user:kim", "project.create"),
        _event(2, t0 + timedelta(minutes=10), "user:kim", "document.upload"),
        _event(
            3,
            t0 + timedelta(minutes=20),
            "user:kim",
            "graph.update",
            node="parameters",
            status="confirmed",
        ),
        # 40분 쉬고 다시: 쉰 시간은 빼고, 작업 간격(10+10+5)만 더한다
        _event(
            4,
            t0 + timedelta(minutes=60),
            "user:kim",
            "graph.update",
            node="valuation",
            status="done",
        ),
        _event(
            5, t0 + timedelta(minutes=65), "user:kim", "graph.update", node="report", status="done"
        ),
        _event(6, t0 + timedelta(minutes=66), "system:worker", "job.done"),
        _event(
            7, t0 + timedelta(days=1), "user:lee", "graph.update", node="review", status="confirmed"
        ),
        _event(
            8, t0 + timedelta(days=2), "user:lee", "graph.update", node="review", status="confirmed"
        ),
        _event(9, t0 + timedelta(days=3), "user:park", "report.issue"),
    ]
    stages = stage_times(events)
    assert stages["created"] == t0 and stages["parameters"] == t0 + timedelta(minutes=20)
    assert stages["review"] == t0 + timedelta(days=1)  # 처음 도달한 시각
    assert stages["approval"] is None and stages["issued"] == t0 + timedelta(days=3)
    assert active_minutes(events) == {"kim": 25, "lee": 0, "park": 0}
    revision = [
        _event(1, t0, "user:kim", "graph.update", node="documents", status="done"),
        _event(2, t0, "user:kim", "project.revision", revision_of="p0"),
    ]
    assert stage_times(revision)["created"] == t0 == stage_times(revision)["documents"]


def test_time_parsing_and_formatting() -> None:
    assert parse_minutes("1.5", "10") == 100 and parse_minutes("", "30") == 30
    for bad in (("0", "0"), ("25", "0"), ("x", "0"), ("-1", "90")):
        with pytest.raises(ValueError):
            parse_minutes(*bad)
    assert format_minutes(125) == "2시간 5분" and format_minutes(45) == "45분"
    assert format_minutes(120) == "2시간" and format_minutes(None) == "-"
    assert TimeLog().saving is None
    # 엑셀 수식으로 읽히는 글은 앞에 따옴표를 붙인다
    assert _cell("=HYPERLINK(1)") == "'=HYPERLINK(1)" and _cell(0.25) == "0.25"


# ------------------------------------------------------------------ H1 문장 삭제


def test_remove_sentence_keeps_record_and_leaves_report(
    service: ProjectService,  # noqa: F811
) -> None:
    u = _users(service)
    pid = _ready(service, u["kim"])
    sec = _inject(service, pid)
    service.edit_sentence(u["kim"], pid, "ai0", "평가자가 고친 첫째 문장이다.")
    service.remove_sentence(u["kim"], pid, "ai1")
    added = next(
        x
        for _, x in service.latest_report(u["kim"], pid)[1].sentences()  # type: ignore[index]
        if x.origin == "evaluator" and not x.previous
    )
    service.remove_sentence(u["kim"], pid, added.id)
    with pytest.raises(AuthorizationError):
        service.remove_sentence(u["dual"], pid, "ai2")  # 참여하지 않은 사람
    with pytest.raises(LookupError):
        service.remove_sentence(u["kim"], pid, "ai1")  # 이미 지움
    draft = service.latest_report(u["kim"], pid)[1]  # type: ignore[index]
    clause = next(x for _, x in draft.sentences() if x.clause)
    with pytest.raises(StateError, match="필수 문구"):
        service.remove_sentence(u["kim"], pid, clause.id)

    assert next((r.id, r.source, r.section_id) for r in draft.removed) == ("ai1", "ai", sec)
    assert draft.removed[1].source == "evaluator" and draft.removed[0].by == "kim"
    assert not draft.section(sec).approved
    edited = next(x for _, x in draft.sentences() if x.id == "ai0")
    assert edited.origin == "evaluator" and edited.first_origin == "ai"
    usage = draft_usage(draft)
    assert (usage.kept, usage.edited, usage.removed) == (2, 1, 1)
    assert usage.rate(usage.kept) == 0.5

    # 보고서 파일에는 지운 문장이 없다
    docx = service.report_docx(u["kim"], pid)
    xml = zipfile.ZipFile(io.BytesIO(docx)).read("word/document.xml").decode()
    assert AI_TEXT[1] not in xml and AI_TEXT[2] in xml
    actions = [e for e in service.audit.query(pid) if e.action == "report.remove_sentence"]
    assert len(actions) == 2 and AI_TEXT[1] not in json.dumps(actions[0].data, ensure_ascii=False)

    # 다시 만들어도 지운 문장은 돌아오지 않고 기록은 남는다
    rebuilt, _ = service.build_report(u["kim"], pid)
    texts = {x.text for _, x in rebuilt.sentences()}
    assert AI_TEXT[1] not in texts and AI_TEXT[2] in texts
    assert [r.id for r in rebuilt.removed] == ["ai1", added.id]


def test_issued_report_sentences_cannot_be_removed(
    service: ProjectService,  # noqa: F811
) -> None:
    u = _users(service)
    pid = _ready(service, u["kim"])
    _inject(service, pid)
    service.pass_gate(u["lee"], pid, "review", all_ok())
    service.pass_gate(u["park"], pid, "approval")
    service.issue(u["park"], pid)
    with pytest.raises(StateError, match="발행"):
        service.remove_sentence(u["kim"], pid, "ai0")


# ------------------------------------------------------------------ H2 작업 시간


def test_time_log_permissions_and_baseline(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    pid = service.create_project(u["kim"], "시간 기록", date(2026, 12, 31))
    today = datetime.now(KST).date()
    entry = service.add_time(u["kim"], pid, today, 90, "inputs", "재무 수치 입력\x07")
    service.add_time(u["lee"], pid, today, 30, "review")  # 검토자는 참여자가 아니어도 적는다
    with pytest.raises(AuthorizationError):
        service.add_time(u["admin"], pid, today, 10, "other")  # 관리 역할만으로는 안 된다
    with pytest.raises(AuthorizationError):
        service.add_time(u["choi"], pid, today, 10, "other")  # 참여하지 않은 평가자
    with pytest.raises(ValueError, match="앞으로"):
        service.add_time(u["kim"], pid, today + timedelta(days=2), 10, "other")
    with pytest.raises(ValueError, match="작업 종류"):
        service.add_time(u["kim"], pid, today, 10, "coffee")
    with pytest.raises(ValueError, match="24시간"):
        service.add_time(u["kim"], pid, today, 0, "other")
    with pytest.raises(AuthorizationError, match="자기가"):
        service.remove_time(u["lee"], pid, entry.id)
    with pytest.raises(AuthorizationError):
        service.set_time_baseline(u["lee"], pid, 10)
    with pytest.raises(ValueError):
        service.set_time_baseline(u["kim"], pid, 0)
    service.set_time_baseline(u["kim"], pid, 4)
    log = service.time_log(u["kim"], pid)
    assert log.total_minutes == 120 and log.baseline_minutes == 240 and log.saving == 0.5
    assert log.by_person() == {"kim": 90, "lee": 30} and log.entries[0].note == "재무 수치 입력"
    service.remove_time(u["kim"], pid, entry.id)
    service.set_time_baseline(u["kim"], pid, None)
    log = service.time_log(u["kim"], pid)
    assert log.total_minutes == 30 and log.baseline_minutes is None
    actions = [e.action for e in service.audit.query(pid)]
    assert actions.count("time.log") == 2 and "time.remove" in actions
    assert actions.count("time.baseline") == 2


# ------------------------------------------------------------------ H3 파일럿 지표


def test_pilot_report_measures_the_success_criteria(
    service: ProjectService,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    u = _users(service)
    service.create_user("kang", "감사자", PASSWORD, [Role.AUDITOR], by=u["admin"])
    auditor = service.authenticate("kang", PASSWORD)
    assert auditor is not None
    pid = _ready(service, u["kim"])
    _inject(service, pid)
    service.remove_sentence(u["kim"], pid, "ai0")
    service.edit_sentence(u["kim"], pid, "ai1", "고친 문장이다.")
    today = datetime.now(KST).date()
    service.add_time(u["kim"], pid, today, 180, "report")
    service.set_time_baseline(u["kim"], pid, 6)
    service.return_to_evaluator(u["lee"], pid, "근거 보완")
    service.pass_gate(u["lee"], pid, "review", all_ok())
    service.pass_gate(u["park"], pid, "approval")
    service.issue(u["park"], pid)
    other = service.create_project(u["choi"], "진행 중", date(2026, 12, 31))
    service.login("kim", "wrong-password")

    with pytest.raises(AuthorizationError):
        service.pilot_report(u["kim"])
    with pytest.raises(ValueError, match="시작일"):
        service.pilot_report(u["admin"], today, today - timedelta(days=1))
    report = service.pilot_report(auditor, today, today)
    assert [p.id for p in report.projects] == [pid, other]
    p = report.projects[0]
    assert all(p.stages[k] is not None for k in ("created", "parameters", "review", "issued"))
    assert p.lead_days is not None and p.returns == 1 and p.valuation_runs == 1
    assert (p.usage.kept, p.usage.edited, p.usage.removed) == (2, 1, 1)
    assert p.time.saving == 0.5 and p.audit_total >= 0 and p.qa_errors == 0
    assert p.quality_outcome == "passed"
    assert report.projects[1].lead_days is None
    summary = report.summary()
    assert summary["issued"] == 1 and summary["saving"] == 0.5 and summary["returns"] == 1
    assert summary["usage"].drafted == 4
    assert report.security["로그인 실패"] >= 1
    assert service.pilot_report(u["admin"], today + timedelta(days=1)).projects == []

    anonymous = service.pilot_report(u["admin"], anonymous=True)
    text = to_csv(anonymous)
    assert text.startswith("﻿프로젝트 ID,") and pid in text and "+09:00" in text
    assert "진행 중" not in text and "진행 중" in to_csv(report)
    payload = to_json(report)
    assert payload["summary"]["usage"]["removed"] == 1
    assert json.dumps(payload, ensure_ascii=False)
    assert any(e.action == "pilot.report" for e in service.audit.events)

    # 명령줄도 같은 숫자
    monkeypatch.setenv("TVE_DATABASE_URL", service.settings.database_url)
    monkeypatch.setenv("TVE_BLOB_DIR", service.settings.blob_dir)
    out = tmp_path / "pilot.csv"
    assert admin.main(["pilot-report", "--format", "csv", "--out", str(out)]) == 0
    assert out.read_bytes().decode("utf-8") == to_csv(
        PilotReport.model_validate(
            service.pilot_report(u["admin"]).model_dump() | {"generated_at": report.generated_at}
        )
    )
    capsys.readouterr()
    assert admin.main(["pilot-report", "--since", today.isoformat()]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["summary"]["projects"] == 2 and printed["summary"]["saving"] == 0.5


# ------------------------------------------------------------------ H4 운영 준비 점검


def test_readiness_shows_missing_setup(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    with pytest.raises(AuthorizationError):
        service.readiness(u["kim"])

    def status() -> dict[str, str]:
        return {i.label: i.status for i in service.readiness(u["admin"])}

    before = status()
    assert before["기관명"] == "missing" and before["평가자 자격·경력"] == "missing"
    assert before["평가자 계정"] == "ok" and before["기관 품질관리 점검표"] == "optional"
    assert before["감사 로그 체인"] == "ok"
    service.set_institution(
        u["admin"],
        InstitutionProfile(
            name="가상평가원", head="홍길동", qualifications=[Qualification.INVENTION_ACT]
        ),
    )
    for name in ("kim", "choi", "dual"):
        service.set_qualification(u[name], f"{name} 기술사")
    after = status()
    assert after["기관명"] == after["기술평가기관장"] == after["평가기관 자격"] == "ok"
    assert after["평가자 자격·경력"] == "ok"


# ------------------------------------------------------------------ 화면


def test_pilot_screens(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    service.create_user("kang", "감사자", PASSWORD, [Role.AUDITOR], by=u["admin"])
    pid = _ready(service, u["kim"])
    _inject(service, pid)
    client = TestClient(create_app(service), follow_redirects=False)

    token = _login(client, "kim")
    page = client.get(f"/projects/{pid}").text
    assert 'id="time"' in page and "기존 방식이었다면" in page
    today = datetime.now(KST).date().isoformat()
    r = client.post(
        f"/projects/{pid}/time",
        data={
            "csrf": token,
            "day": today,
            "kind": "report",
            "hours": "1.5",
            "minutes": "0",
            "note": "초안 검토",
        },
    )
    assert r.status_code == 303
    r = client.post(f"/projects/{pid}/time/baseline", data={"csrf": token, "hours": "3"})
    assert r.status_code == 303
    page = client.get(f"/projects/{pid}").text
    assert "1시간 30분" in page and "절감 <strong>50%" in page
    r = client.post(
        f"/projects/{pid}/time", data={"csrf": token, "day": today, "kind": "x", "hours": "1"}
    )
    assert r.status_code == 400 and "작업 종류" in r.text
    assert "이 문장 지우기" in client.get(f"/projects/{pid}/report").text
    r = client.post(f"/projects/{pid}/report/sentences/ai0/remove", data={"csrf": token})
    assert r.status_code == 303
    report_page = client.get(f"/projects/{pid}/report").text
    assert 'id="removed"' in report_page and AI_TEXT[0] in report_page.split('id="removed"')[1]
    assert client.get("/admin/pilot").status_code == 403

    _login(client, "kang")
    page = client.get("/admin/pilot").text
    assert (
        "파일럿 지표" in page
        and pid in page
        and ">50%<" in page.replace("<strong>", "").replace("</strong>", "")
    )
    csv_r = client.get(f"/admin/pilot.csv?since={today}&anonymous=1")
    assert csv_r.status_code == 200 and csv_r.headers["content-type"].startswith("text/csv")
    assert "attachment" in csv_r.headers["content-disposition"]
    assert client.get("/admin/pilot?since=2027-13-01").status_code == 400
    assert client.get("/admin/readiness").status_code == 403

    _login(client, "admin")
    page = client.get("/admin/readiness").text
    assert "운영 준비 점검" in page and "부족" in page and "/admin/institution" in page
    assert "파일럿 지표" in client.get("/").text and "준비 점검" in client.get("/").text
