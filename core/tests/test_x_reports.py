"""Phase X: 보고서 초안·발행·발행본 보관. 모든 자료와 사람은 가상이다."""

from __future__ import annotations

import io
import json
import re
import threading
import zipfile
import zlib
from collections.abc import Callable
from datetime import date
from typing import Any

import docx
import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import select
from tve_engine.io import read_document
from tve_engine.reference import ReferenceStore

from tve_core.agents.proposals import Finding
from tve_core.auth import User
from tve_core.evidence.models import Evidence
from tve_core.graph import GraphOrderError, NodeStatus
from tve_core.institution import InstitutionProfile
from tve_core.llm import LlmRequest, LlmResponse
from tve_core.llm.backends import BackendUnavailableError
from tve_core.quality import all_ok
from tve_core.reports import ReportDraft
from tve_core.service import ProjectService, StateError
from tve_core.service._common import _report_sha
from tve_core.storage import ProjectRow, RecordRow, ReferenceRow, ReportRow, ValuationRow
from tve_core.web.app import create_app

from .conftest_engine import EXAMPLE
from .html_util import browser_forms
from .test_e1_security import _ready, _report, _users
from .test_workbench import _csrf, _login, service  # noqa: F401

QUOTES = [
    "대상 특허는 등록 상태이다.",
    "국내 시장 규모는 1,250억원이다.",
    "연평균 성장률은 12%이다.",
]


def _valued(svc: ProjectService, author: User, quotes: list[str] | None = None) -> str:
    """산정까지 끝낸 평가. quotes를 주면 그 줄이 든 자료를 올린다."""
    pid = svc.create_project(author, "가상 고체전해질", date(2026, 12, 31))
    if quotes:
        svc.upload(author, pid, "가상자료.txt", "\n".join(quotes).encode())
    assert svc.set_input(author, pid, read_document(EXAMPLE)) == []
    svc.confirm_parameters(author, pid)
    svc.run_valuation(author, pid)
    return pid


def _evidence(svc: ProjectService, author: User, pid: str) -> dict[str, Evidence]:
    """올린 자료의 줄마다 근거를 등록한다: 인용문 → 근거."""
    (doc,) = svc.documents(author, pid)
    return {
        b.text: svc.add_document_evidence(author, pid, doc.id, b.index)
        for b in doc.blocks
        if b.text in QUOTES
    }


def _add_finding(svc: ProjectService, pid: str, topic: str, text: str, ev: Evidence) -> None:
    fid = f"fnd_{zlib.crc32(f'{topic}{text}'.encode())}"
    finding = Finding(id=fid, topic=topic, text=text, evidence=[ev], agent="market")
    with svc.db.session() as s, s.begin():
        s.add(
            RecordRow(
                project_id=pid,
                kind="finding",
                record_id=fid,
                data=finding.model_dump(mode="json"),
            )
        )


def _draft(svc: ProjectService, user: User, pid: str) -> ReportDraft:
    rep = svc.latest_report(user, pid)
    assert rep is not None
    return rep[1]


def _status(svc: ProjectService, user: User, pid: str) -> dict[str, str]:
    return {n["id"]: n["status"] for n in svc.project(user, pid).graph}


def _table(draft: ReportDraft, table_id: str) -> list[list[str]]:
    return next(t.rows for s in draft.sections for t in s.tables if t.id == table_id)


def _texts(data: bytes) -> list[str]:
    d = docx.Document(io.BytesIO(data))
    cells = [c.text for t in d.tables for r in t.rows for c in r.cells]
    header = [p.text for p in d.sections[0].header.paragraphs]
    return [*header, *(p.text for p in d.paragraphs), *cells]


def _approve(svc: ProjectService, u: dict[str, User], pid: str) -> None:
    svc.pass_gate(u["lee"], pid, "review", all_ok())
    svc.pass_gate(u["park"], pid, "approval")


def _store_draft(svc: ProjectService, pid: str, change: Callable[[dict[str, Any]], None]) -> None:
    """예전 버전이 남긴 초안을 흉내 낸다: 저장된 JSON을 직접 바꾼다."""
    with svc.db.session() as s, s.begin():
        row = s.scalars(
            select(ReportRow).where(ReportRow.project_id == pid).order_by(ReportRow.id.desc())
        ).first()
        assert row is not None
        data = json.loads(json.dumps(row.draft))
        change(data)
        row.draft = data


# ---- gap-1 근거 목록 ----


def _expect_numbers(draft: ReportDraft) -> None:
    rows = _table(draft, "evidence")
    order = list(dict.fromkeys(e for _, x in draft.sentences() for e in x.evidence_ids))
    assert [r[0] for r in rows] == [f"[{i}]" for i in range(1, len(order) + 1)]
    assert [r[-1] for r in rows] == [draft.evidence[e].quote for e in order]


def test_evidence_table_follows_citations(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    kim = u["kim"]
    service.gateway = None  # 분석 문장을 그대로 쓴다
    pid = _valued(service, kim, QUOTES)
    ev = _evidence(service, kim, pid)
    _add_finding(service, pid, "market.competition", QUOTES[1], ev[QUOTES[1]])
    service.build_report(kim, pid)
    _expect_numbers(_draft(service, kim, pid))
    # 앞 섹션에 근거를 단 문장을 넣으면 뒤 번호가 밀린다
    service.add_sentence(kim, pid, "rights", QUOTES[0], [ev[QUOTES[0]].id])
    service.add_sentence(kim, pid, "market", QUOTES[2], [ev[QUOTES[2]].id])
    draft = _draft(service, kim, pid)
    _expect_numbers(draft)
    assert [r[-1] for r in _table(draft, "evidence")] == QUOTES
    # 지워도 따라간다
    first = draft.section("rights").sentences[0]
    service.remove_sentence(kim, pid, first.id)
    _expect_numbers(_draft(service, kim, pid))
    # 다시 만들어도 이어받은 문장의 번호와 맞는다
    service.build_report(kim, pid)
    _expect_numbers(_draft(service, kim, pid))


def test_old_mismatched_evidence_table_is_reported_and_repaired(
    service: ProjectService,  # noqa: F811
) -> None:
    u = _users(service)
    kim = u["kim"]
    pid = _valued(service, kim, QUOTES)
    _report(service, kim, pid)
    ev = _evidence(service, kim, pid)
    service.add_sentence(kim, pid, "rights", QUOTES[0], [ev[QUOTES[0]].id])

    def forget(data: dict[str, Any]) -> None:
        for sec in data["sections"]:
            for t in sec["tables"]:
                if t["id"] == "evidence":
                    t["rows"] = []

    _store_draft(service, pid, forget)
    with pytest.raises(StateError, match="근거 목록이 본문의 근거 번호와 다릅니다"):
        service.pass_gate(u["lee"], pid, "review", all_ok())
    service.approve_section(kim, pid, "opinion")  # 어떤 저장이든 표를 맞춘다
    _expect_numbers(_draft(service, kim, pid))
    service.pass_gate(u["lee"], pid, "review", all_ok())


# ---- gap-2 다시 만들 때 근거 ----


def test_rebuild_keeps_evidence_of_evaluator_sentences(
    service: ProjectService,  # noqa: F811
) -> None:
    kim = _users(service)["kim"]
    pid = _valued(service, kim, QUOTES)
    ev = _evidence(service, kim, pid)[QUOTES[0]]
    _report(service, kim, pid)
    service.add_sentence(kim, pid, "rights", QUOTES[0], [ev.id])
    _, qa = service.build_report(kim, pid)
    assert "UNKNOWN_EVIDENCE" not in qa.codes()
    # 자료를 지운 뒤 다시 만들어도 인용문은 남는다
    (doc,) = service.documents(kim, pid)
    service.delete_document(kim, pid, doc.id)
    draft, qa = service.build_report(kim, pid)
    assert draft.evidence[ev.id].quote == QUOTES[0]
    assert "UNKNOWN_EVIDENCE" not in qa.codes()
    _expect_numbers(draft)


def test_broken_draft_gets_evidence_back(service: ProjectService) -> None:  # noqa: F811
    kim = _users(service)["kim"]
    pid = _valued(service, kim, QUOTES)
    ev = _evidence(service, kim, pid)[QUOTES[0]]
    service.build_report(kim, pid)
    service.add_sentence(kim, pid, "rights", QUOTES[0], [ev.id])
    sentence = _draft(service, kim, pid).section("rights").sentences[0]
    _store_draft(service, pid, lambda data: data.update(evidence={}))
    # 고치지 않고 그대로 저장해도 근거를 되찾는다
    qa = service.edit_sentence(kim, pid, sentence.id, sentence.text, [ev.id])
    assert "UNKNOWN_EVIDENCE" not in qa.codes()
    assert ev.id in _draft(service, kim, pid).evidence
    # 자료함에서도 지워졌으면 이전 초안에서 찾는다
    service.build_report(kim, pid)
    _store_draft(service, pid, lambda data: data.update(evidence={}))
    (doc,) = service.documents(kim, pid)
    service.delete_document(kim, pid, doc.id)
    draft, qa = service.build_report(kim, pid)
    assert ev.id in draft.evidence and "UNKNOWN_EVIDENCE" not in qa.codes()


# ---- gap-3 문장 id ----


def test_rebuild_never_shares_sentence_ids(service: ProjectService) -> None:  # noqa: F811
    kim = _users(service)["kim"]
    service.gateway = None  # 분석 문장을 그대로 쓴다
    pid = _valued(service, kim, QUOTES)
    ev = _evidence(service, kim, pid)
    _add_finding(service, pid, "market.competition", QUOTES[1], ev[QUOTES[1]])
    service.build_report(kim, pid)
    market = _draft(service, kim, pid).section("market").sentences[0]
    service.edit_sentence(kim, pid, market.id, "시장 규모를 평가자가 고쳤다.")
    for i, topic in enumerate(["tech.overview", "patent.rights", "patent.collateral"]):
        _add_finding(service, pid, topic, f"새 분석 문장 {i + 1}이다.", ev[QUOTES[0]])
    service.build_report(kim, pid)
    draft = _draft(service, kim, pid)
    ids = [x.id for _, x in draft.sentences()]
    assert len(ids) == len(set(ids))
    # 이전 화면에 보인 주소는 같은 문장을 가리킨다
    service.remove_sentence(kim, pid, market.id)
    after = _draft(service, kim, pid)
    assert after.section("market").sentences == []
    assert after.section("rights").sentences == draft.section("rights").sentences


def test_stored_duplicate_ids_are_separated(service: ProjectService) -> None:  # noqa: F811
    kim = _users(service)["kim"]
    pid = _valued(service, kim)
    service.build_report(kim, pid)
    service.add_sentence(kim, pid, "rights", "권리 문장이다.")
    service.add_sentence(kim, pid, "market", "시장 문장이다.")

    def collide(data: dict[str, Any]) -> None:
        for sec in data["sections"]:
            if sec["id"] in ("rights", "market"):
                sec["sentences"][0]["id"] = "s8"

    _store_draft(service, pid, collide)
    draft = _draft(service, kim, pid)
    assert draft.section("rights").sentences[0].id == "s8"
    shown = draft.section("market").sentences[0].id
    assert shown != "s8"
    service.edit_sentence(kim, pid, shown, "시장 문장을 고쳤다.")
    draft = _draft(service, kim, pid)
    assert draft.section("rights").sentences[0].text == "권리 문장이다."
    assert draft.section("market").sentences[0].text == "시장 문장을 고쳤다."
    service.remove_sentence(kim, pid, shown)
    draft = _draft(service, kim, pid)
    assert draft.section("rights").sentences and not draft.section("market").sentences


# ---- gap-4 산정이 바뀐 초안 ----


def _revalue(svc: ProjectService, author: User, pid: str) -> None:
    data = svc.input_draft(author, pid)[0]
    data["operating"]["cogs_ratio"] = 0.5
    assert svc.set_input(author, pid, data) == []
    svc.confirm_parameters(author, pid)
    svc.run_valuation(author, pid)


def test_outdated_draft_keeps_one_set_of_numbers_and_says_so(
    service: ProjectService,  # noqa: F811
) -> None:
    kim = _users(service)["kim"]
    pid = _ready(service, kim)
    old = f"{service.latest_valuation(kim, pid)[2].tech_value:,.1f}"  # type: ignore[index]
    web = TestClient(create_app(service), follow_redirects=False)
    _login(web, "kim")
    assert "바뀌었습니다" not in web.get(f"/projects/{pid}/report").text
    _revalue(service, kim, pid)
    new = f"{service.latest_valuation(kim, pid)[2].tech_value:,.1f}"  # type: ignore[index]
    assert old != new
    texts = _texts(service.report_docx(kim, pid))
    assert any(old in t for t in texts) and not any(new in t for t in texts)
    assert "초안을 다시 만드세요" in texts[0]
    hwpx = service.report_hwpx(kim, pid)
    section = zipfile.ZipFile(io.BytesIO(hwpx)).read("Contents/section0.xml").decode()
    assert old in section and new not in section and "초안을 다시 만드세요" in section
    html = web.get(f"/projects/{pid}/report").text
    assert "입력이나 산정 결과가 바뀌었습니다" in html and new not in html
    assert "QA 결과: 오류 0" not in html
    # 이 상태에서 문장을 고쳐도 저장되고, 다시 만들면 알림이 사라진다
    service.add_sentence(kim, pid, "rights", "평가자가 더한 문장이다.")
    service.build_report(kim, pid)
    assert "입력이나 산정 결과가 바뀌었습니다" not in web.get(f"/projects/{pid}/report").text
    assert "다시 만드세요" not in _texts(service.report_docx(kim, pid))[0]


def test_unconfirmed_input_marks_draft_outdated(service: ProjectService) -> None:  # noqa: F811
    kim = _users(service)["kim"]
    pid = _ready(service, kim)
    data = service.input_draft(kim, pid)[0]
    data["operating"]["cogs_ratio"] = 0.5
    service.set_input(kim, pid, data)
    assert "다시 만드세요" in _texts(service.report_docx(kim, pid))[0]
    # 적격성 표 갱신은 이 상태에서도 오류 없이 되고 QA를 통과로 돌리지 않는다
    service.set_qualification(kim, "가상 자격")
    assert _status(service, kim, pid)["qa"] == "stale"


# ---- ops-01 발행 전 확인 ----


def test_issue_refused_when_report_changed_after_approval(
    service: ProjectService,  # noqa: F811
) -> None:
    u = _users(service)
    pid = _ready(service, u["kim"])
    _approve(service, u, pid)
    sentence = _draft(service, u["kim"], pid).section("rights").sentences[-1]
    qa = service.remove_sentence(u["kim"], pid, sentence.id)
    assert not qa.passed
    with pytest.raises((StateError, GraphOrderError)):
        service.issue(u["park"], pid)
    assert not service.project(u["kim"], pid).locked


def test_issue_checks_reviewed_content_and_qa(service: ProjectService) -> None:  # noqa: F811
    """승인 단계가 '승인'으로 남아 있어도 내용이 다르거나 QA가 실패하면 발행하지 않는다."""
    u = _users(service)
    pid = _ready(service, u["kim"])
    _approve(service, u, pid)

    def edit(data: dict[str, Any]) -> None:
        sec = next(x for x in data["sections"] if x["id"] == "rights")
        sec["sentences"][-1]["text"] = "검토받지 않은 문장이다."

    _store_draft(service, pid, edit)
    with pytest.raises(StateError, match=r"검토·승인 뒤 보고서가 바뀌어.*반려"):
        service.issue(u["park"], pid)

    # 내용은 검토한 그대로인데 QA가 실패하는 경우
    def clear(data: dict[str, Any]) -> None:
        next(x for x in data["sections"] if x["id"] == "rights")["sentences"] = []

    _store_draft(service, pid, clear)
    with service.db.session() as s, s.begin():
        row = s.get(ProjectRow, pid)
        assert row is not None and row.quality_review is not None
        sha = _report_sha(_draft(service, u["kim"], pid))
        row.quality_review = {**row.quality_review, "report_sha256": sha}
    with pytest.raises(StateError, match=r"QA 오류 1건.*반려"):
        service.issue(u["park"], pid)
    # 안내대로 반려하면 고쳐서 다시 발행할 수 있다
    service.return_to_evaluator(u["park"], pid, "내용 확인")
    service.add_sentence(u["kim"], pid, "rights", "평가자가 다시 쓴 문장이다.")
    _approve(service, u, pid)
    assert service.issue(u["park"], pid).status == "issued"


# ---- ops-04 발행본 보관 ----


def _downloads(svc: ProjectService, user: User, pid: str) -> list[bytes]:
    return [f(user, pid) for f in (svc.report_docx, svc.report_hwpx, svc.model_xlsx)]


def _change_tax_table(svc: ProjectService, admin: User) -> None:
    inp = svc.latest_valuation(admin, svc.list_projects(admin)[0].id)[1]  # type: ignore[index]
    table = ReferenceStore.builtin().get(inp.tax.table).model_dump(mode="json")
    text = json.dumps(table, ensure_ascii=False)
    data = json.loads(text)

    def raise_rates(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if k == "rate" and isinstance(v, int | float):
                    node[k] = round(v + 0.05, 4)
                else:
                    raise_rates(v)
        elif isinstance(node, list):
            for v in node:
                raise_rates(v)

    raise_rates(data)
    assert data != table
    svc.add_institution_table(admin, yaml.safe_dump(data, allow_unicode=True))


def test_issued_files_do_not_change(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    service.set_institution(u["admin"], InstitutionProfile(name="가상평가원", head="가상원장 갑"))
    pid = _ready(service, u["kim"])
    _approve(service, u, pid)
    draft = service.issue(u["park"], pid)
    before = _downloads(service, u["kim"], pid)
    texts = _texts(before[0])
    assert "가상원장 갑" in texts and any(str(draft.report_no) in t for t in texts)

    service.set_institution(u["admin"], InstitutionProfile(name="개명평가원", head="신임원장 을"))
    _change_tax_table(service, u["admin"])
    assert _downloads(service, u["kim"], pid) == before
    assert service.missing_issued_files(u["kim"], pid) == []
    # 원문처럼 프로젝트와 함께 지워진다
    counts = service.delete_project(u["admin"], pid, "시험 종료")
    assert counts["blobs"] >= 3


def test_workbook_uses_tables_of_the_valuation(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    pid = _ready(service, u["kim"])
    value = service.latest_valuation(u["kim"], pid)[2].tech_value  # type: ignore[index]

    def cells() -> list[Any]:
        book = load_workbook(io.BytesIO(service.model_xlsx(u["kim"], pid)))
        return [c.value for ws in book for row in ws.iter_rows() for c in row]

    before = cells()
    _change_tax_table(service, u["admin"])
    assert cells() == before
    service.run_valuation(u["kim"], pid)  # 새 산정은 새 표를 쓴다
    assert service.latest_valuation(u["kim"], pid)[2].tech_value != value  # type: ignore[index]
    assert cells() != before
    # 저장된 값과 다시 계산한 값이 다르면 (엔진이 바뀐 경우) 맨 앞 시트에 알린다
    with service.db.session() as s, s.begin():
        row = s.scalars(select(ValuationRow).order_by(ValuationRow.id.desc())).first()
        assert row is not None
        row.result = {**row.result, "tech_value": row.result["tech_value"] + 10}
    assert "저장된 산정 결과" in str(cells()[0])


def test_reports_issued_before_storage_fall_back_with_notice(
    service: ProjectService,  # noqa: F811
) -> None:
    u = _users(service)
    pid = _ready(service, u["kim"])
    _approve(service, u, pid)
    service.issue(u["park"], pid)
    with service.db.session() as s, s.begin():
        for row in s.scalars(select(RecordRow).where(RecordRow.kind == "issued_file")):
            s.delete(row)
    assert "발행 당시 파일과 다를 수 있습니다" in _texts(service.report_docx(u["kim"], pid))[0]
    assert service.report_hwpx(u["kim"], pid) and service.model_xlsx(u["kim"], pid)
    web = TestClient(create_app(service), follow_redirects=False)
    _login(web, "kim")
    html = web.get(f"/projects/{pid}/report").text
    assert "발행 때 보관한 DOCX, HWPX, 엑셀 모델 파일이 없습니다" in html


def test_hwpx_failure_does_not_block_issue(
    service: ProjectService,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    u = _users(service)
    pid = _ready(service, u["kim"])
    _approve(service, u, pid)

    def broken(*_: Any, **__: Any) -> bytes:
        raise ValueError("구조 오류")

    monkeypatch.setattr("tve_core.service.exports.render_hwpx", broken)
    web = TestClient(create_app(service), follow_redirects=False)
    token = _login(web, "park")
    assert (
        web.post(f"/projects/{pid}/issue", data={"agree": "yes", "csrf": token}).status_code == 303
    )
    assert service.project(u["kim"], pid).locked
    assert "HWPX 발행본 파일은 만들지 못했습니다" in web.get(f"/projects/{pid}").text


def test_render_failure_leaves_report_unissued(
    service: ProjectService,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    u = _users(service)
    pid = _ready(service, u["kim"])
    _approve(service, u, pid)

    def broken(*_: Any, **__: Any) -> bytes:
        raise RuntimeError("렌더링 실패")

    events = len(service.audit.events)
    with monkeypatch.context() as m:
        m.setattr("tve_core.service.exports.render_docx", broken)
        with pytest.raises(RuntimeError):
            service.issue(u["park"], pid)
    assert not service.project(u["kim"], pid).locked
    assert _draft(service, u["kim"], pid).status == "draft"
    assert len(service.audit.events) == events  # 하지 않은 발행을 감사 기록에 적지 않는다
    assert service.issue(u["park"], pid).report_no


# ---- ops-06 다른 사용자를 막지 않는다 ----


def _model(svc: ProjectService) -> Any:
    assert svc.gateway is not None
    fake = svc.gateway.backends["fake"]
    fake._script.clear()  # type: ignore[attr-defined]
    return fake


def test_drafting_does_not_block_other_requests(service: ProjectService) -> None:  # noqa: F811
    kim = _users(service)["kim"]
    pid = _valued(service, kim, QUOTES)
    ev = _evidence(service, kim, pid)
    _add_finding(service, pid, "market.competition", QUOTES[1], ev[QUOTES[1]])
    fake = _model(service)
    writing, release = threading.Event(), threading.Event()

    def slow(_: LlmRequest) -> LlmResponse:
        writing.set()
        assert release.wait(20)
        return fake.tool(  # type: ignore[no-any-return]
            "submit_section",
            {"sentences": [{"text": QUOTES[1], "evidence_ids": [ev[QUOTES[1]].id]}]},
        )

    fake.push(slow)
    with TestClient(create_app(service), follow_redirects=False) as web:
        token = _login(web, "kim")
        done: list[int] = []
        build = threading.Thread(
            target=lambda: done.append(
                web.post(f"/projects/{pid}/report", data={"csrf": token}).status_code
            )
        )
        build.start()
        answered = threading.Event()
        try:
            assert writing.wait(10)

            def ping() -> None:
                if web.get("/healthz").status_code == 200:
                    answered.set()

            threading.Thread(target=ping, daemon=True).start()
            assert answered.wait(5), "초안을 쓰는 동안 다른 요청이 멈췄다"
        finally:
            release.set()
            build.join(20)
    assert done == [303]


def test_edits_made_while_drafting_are_kept(service: ProjectService) -> None:  # noqa: F811
    kim = _users(service)["kim"]
    pid = _valued(service, kim, QUOTES)
    service.build_report(kim, pid)
    ev = _evidence(service, kim, pid)
    _add_finding(service, pid, "market.competition", QUOTES[1], ev[QUOTES[1]])
    fake = _model(service)

    def edits_meanwhile(_: LlmRequest) -> LlmResponse:
        service.add_sentence(kim, pid, "rights", "초안을 만드는 동안 쓴 문장이다.")
        return fake.tool("submit_section", {"sentences": [{"text": "시장", "evidence_ids": []}]})  # type: ignore[no-any-return]

    fake.push(edits_meanwhile)
    draft, _ = service.build_report(kim, pid)
    assert [x.text for x in draft.section("rights").sentences] == [
        "초안을 만드는 동안 쓴 문장이다."
    ]

    # 그사이 산정이 바뀌면 옛 산정의 초안을 저장하지 않는다
    def revalues_meanwhile(_: LlmRequest) -> LlmResponse:
        _revalue(service, kim, pid)
        return fake.tool("submit_section", {"sentences": [{"text": "시장", "evidence_ids": []}]})  # type: ignore[no-any-return]

    fake.push(revalues_meanwhile)
    with pytest.raises(StateError, match="산정 결과가 바뀌었습니다"):
        service.build_report(kim, pid)
    assert _draft(service, kim, pid).id == draft.id


# ---- ai-08 모델이 없어도 초안 ----


def _two_sections(svc: ProjectService, author: User) -> str:
    pid = _valued(svc, author, QUOTES)
    ev = _evidence(svc, author, pid)
    _add_finding(svc, pid, "patent.rights", QUOTES[0], ev[QUOTES[0]])
    _add_finding(svc, pid, "market.competition", QUOTES[1], ev[QUOTES[1]])
    return pid


@pytest.mark.parametrize(
    "error", [BackendUnavailableError("연결 실패"), httpx.HTTPError("401"), "budget", "policy"]
)
def test_model_failure_still_gives_a_draft(
    service: ProjectService,  # noqa: F811
    error: Exception | str,
) -> None:
    kim = _users(service)["kim"]
    pid = _two_sections(service, kim)
    fake = _model(service)
    assert service.gateway is not None
    if error == "budget":
        service.gateway.budgets.config.step_tokens["report_draft"] = 10
    elif error == "policy":
        from tve_core.security import DataClass

        fake.config.max_data_class = DataClass.C1
    else:

        def fail(_: LlmRequest) -> LlmResponse:
            assert isinstance(error, Exception)
            raise error

        fake.push(fail)
    web = TestClient(create_app(service), follow_redirects=False)
    token = _login(web, "kim")
    r = web.post(f"/projects/{pid}/report", data={"csrf": token})
    assert r.status_code == 303 and r.headers["location"].endswith("/report")
    draft = _draft(service, kim, pid)
    for sec, text in (("rights", QUOTES[0]), ("market", QUOTES[1])):
        assert [(x.text, x.origin) for x in draft.section(sec).sentences] == [(text, "finding")]
    assert len([w for w in draft.warnings if "AI 모델을 쓰지 못해" in w]) == 1
    assert len(fake.requests) <= 1  # 첫 실패 뒤에는 나머지 섹션을 부르지 않는다
    assert "AI 모델을 쓰지 못해" in web.get(f"/projects/{pid}/report").text


def test_program_errors_are_not_hidden(service: ProjectService) -> None:  # noqa: F811
    kim = _users(service)["kim"]
    pid = _two_sections(service, kim)

    def bug(_: LlmRequest) -> LlmResponse:
        raise KeyError("프로그램 오류")

    _model(service).push(bug)
    with pytest.raises(KeyError):
        service.build_report(kim, pid)


def test_unusable_model_answers_fall_back_to_findings(
    service: ProjectService,  # noqa: F811
) -> None:
    kim = _users(service)["kim"]
    pid = _two_sections(service, kim)
    fake = _model(service)

    def answer(sentences: list[Any], stop: str = "tool_use") -> LlmResponse:
        reply: LlmResponse = fake.tool("submit_section", {"sentences": sentences})
        return reply.model_copy(update={"stop_reason": stop})

    # 근거가 null이면 근거 없는 문장으로 싣는다 (QA가 알린다). 글이 null인 항목은 버린다
    fake.push(
        answer([{"text": "근거 없는 문장이다.", "evidence_ids": None}, {"text": None}]),
        answer([], "max_tokens"),
    )
    draft, qa = service.build_report(kim, pid)
    assert [(x.text, x.origin) for x in draft.section("rights").sentences] == [
        ("근거 없는 문장이다.", "ai")
    ]
    assert "MISSING_EVIDENCE" in qa.codes()
    assert [x.text for x in draft.section("market").sentences] == [QUOTES[1]]
    assert any("시장" in w and "분석 문장으로 대신" in w for w in draft.warnings)

    fake.push(answer([{"text": "끊긴 문", "evidence_ids": []}], "max_tokens"), answer([]))
    draft, _ = service.build_report(kim, pid)
    assert [x.text for x in draft.section("rights").sentences] == [QUOTES[0]]
    assert [x.text for x in draft.section("market").sentences] == [QUOTES[1]]


# ---- ops-09 승인한 내용 그대로 발행 ----


def test_member_and_qualification_changes_reach_the_draft(
    service: ProjectService,  # noqa: F811
) -> None:
    u = _users(service)
    pid = _ready(service, u["kim"])
    _approve(service, u, pid)
    service.set_member(u["kim"], pid, "choi", True)
    assert _status(service, u["kim"], pid)["review"] == "stale"
    names = [r[1] for r in _table(_draft(service, u["kim"], pid), "assessors")]
    assert names == ["kim", "choi"]

    _approve(service, u, pid)
    service.set_qualification(u["choi"], "공학박사 (가상)")
    assert _status(service, u["kim"], pid)["approval"] == "stale"
    _approve(service, u, pid)
    draft = service.issue(u["park"], pid)
    assert _table(draft, "assessors") == [
        ["평가자", "kim", "(미등록)"],
        ["평가자", "choi", "공학박사 (가상)"],
    ]
    # 발행한 뒤에는 바뀌지 않는다
    service.set_qualification(u["choi"], "다른 자격")
    assert _table(_draft(service, u["kim"], pid), "assessors")[1][2] == "공학박사 (가상)"


def test_admin_qualification_edit_is_not_authorship(service: ProjectService) -> None:  # noqa: F811
    from tve_core.auth import Role

    u = _users(service)
    boss = service.create_user(
        "boss", "boss", "demo-password-1", [Role.ADMIN, Role.APPROVER], by=u["admin"]
    )
    pid = _ready(service, u["kim"])
    service.set_qualification(boss, "기술가치평가사 (가상)", "kim")
    assert _table(_draft(service, u["kim"], pid), "assessors")[0][2] == "기술가치평가사 (가상)"
    service.pass_gate(u["lee"], pid, "review", all_ok())
    service.pass_gate(boss, pid, "approval")


def test_issue_refused_when_institution_changed_after_approval(
    service: ProjectService,  # noqa: F811
) -> None:
    u = _users(service)
    service.set_institution(u["admin"], InstitutionProfile(name="가상평가원"))
    pid = _ready(service, u["kim"])
    _approve(service, u, pid)
    service.set_institution(u["admin"], InstitutionProfile(name="개명평가원"))
    with pytest.raises(StateError, match=r"반려한 뒤.*초안을 다시 만들고"):
        service.issue(u["park"], pid)
    # 안내대로 하면 발행된다 (같은 이유로 다시 막히지 않는다)
    service.return_to_evaluator(u["park"], pid, "기관명 변경")
    _report(service, u["kim"], pid)
    _approve(service, u, pid)
    assert service.issue(u["park"], pid).status == "issued"


def test_cited_document_cannot_be_deleted_after_review(
    service: ProjectService,  # noqa: F811
) -> None:
    u = _users(service)
    kim = u["kim"]
    pid = _valued(service, kim, QUOTES)
    service.upload(kim, pid, "인용하지 않은 자료.txt", "가상 메모".encode())
    service.confirm_parameters(kim, pid)
    service.run_valuation(kim, pid)
    cited, unused = service.documents(kim, pid)
    ev = service.add_document_evidence(kim, pid, cited.id, cited.blocks[0].index)
    _report(service, kim, pid)
    service.add_sentence(kim, pid, "rights", "등록된 특허이다.", [ev.id])
    service.pass_gate(u["lee"], pid, "review", all_ok())
    with pytest.raises(StateError, match="인용한 자료라 지울 수 없습니다"):
        service.delete_document(kim, pid, cited.id)
    service.delete_document(kim, pid, unused.id)
    assert _status(service, kim, pid)["review"] == NodeStatus.CONFIRMED.value
    service.return_to_evaluator(u["lee"], pid, "자료 교체")
    service.delete_document(kim, pid, cited.id)
    assert service.documents(kim, pid) == []


# ---- ops-11 근거가 많은 보고서 화면 ----


def test_report_page_lists_evidence_once(service: ProjectService) -> None:  # noqa: F811
    kim = _users(service)["kim"]
    pid = _valued(service, kim, QUOTES)
    ev = _evidence(service, kim, pid)
    _report(service, kim, pid)
    for i in range(20):
        service.add_sentence(kim, pid, "rights", f"가상 문장이다 {i}.", [ev[QUOTES[0]].id])
    web = TestClient(create_app(service), follow_redirects=False)
    _login(web, "kim")
    url = f"/projects/{pid}/report"
    html = web.get(url).text
    unused = ev[QUOTES[1]].id
    assert html.count(f'value="{unused}"') == 1  # 채울 때 쓰는 목록에만 있다
    template = re.search(r'<template id="evidence-list">(.*?)</template>', html, re.S)
    assert template and all(e.id in template[1] for e in ev.values())
    assert '<script src="/static/report.js" defer>' in html
    assert web.get("/static/report.js").status_code == 200

    # 스크립트가 목록을 채우지 않아도 그대로 저장하면 인용이 남는다
    sentence = _draft(service, kim, pid).section("rights").sentences[-1]
    address = f"{url}/sentences/{sentence.id}"
    (body,) = [b for action, b in browser_forms(html) if action == address]
    assert body["evidence"] == [ev[QUOTES[0]].id] and body["evidence_shown"] == ["1"]
    body["text"] = ["글만 고친 문장이다."]
    assert web.post(address, data=body).status_code == 303
    saved = _draft(service, kim, pid).section("rights").sentences[-1]
    assert (saved.text, saved.evidence_ids) == ("글만 고친 문장이다.", [ev[QUOTES[0]].id])

    # 스크립트 없이도 한 문장의 전체 목록을 열 수 있다
    picked = web.get(f"{url}?pick={sentence.id}").text
    assert picked.count(f'value="{unused}"') == 2

    # 저장에 실패하면 그 폼에는 전체 목록이 있어 고른 근거를 다시 채울 수 있다
    token = _csrf(web, url)
    r = web.post(
        address,
        data={"csrf": token, "text": " ", "evidence_shown": "1", "evidence": [unused]},
        headers={"accept": "text/html"},
    )
    assert r.status_code == 400 and r.text.count(f'value="{unused}"') == 2


def test_reference_rows_survive_for_old_valuations(service: ProjectService) -> None:  # noqa: F811
    """산정 당시 기준표를 다시 쌓으려면 바뀐 표의 행이 남아 있어야 한다."""
    u = _users(service)
    _valued(service, u["kim"])
    _change_tax_table(service, u["admin"])
    _change_tax_table(service, u["admin"])
    with service.db.session() as s:
        rows = list(s.scalars(select(ReferenceRow).order_by(ReferenceRow.id)))
    assert [r.active for r in rows] == [False, True]
