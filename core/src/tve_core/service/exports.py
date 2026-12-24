"""발행과 발행본 보관, 내보내기(DOCX·HWPX·엑셀), 감사 기록 열람, 사용량."""

from __future__ import annotations

import hashlib
import tempfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from tve_engine import ValuationInput, evaluate_full
from tve_engine.models import ValuationResult
from tve_engine.reference import ReferenceStore, ReferenceTable
from tve_engine.xlsx import export_xlsx

from .. import reportno
from ..audit import AuditEvent
from ..auth import Role, User, require
from ..graph import NodeStatus
from ..quality import QualityReview
from ..reports import ReportDraft, render_docx
from ..reports.hwpx import render_hwpx
from ..reports.models import Signature
from ..reports.render import OUTDATED_NOTICE, REBUILT_NOTICE
from ..storage import (
    JobRow,
    ProjectRow,
    RecordRow,
    ReferenceRow,
    SettingRow,
    UserRow,
    ValuationRow,
    now,
)
from ._common import StateError, _must, _report_sha, _utc, log
from ._report_drafts import _load_draft
from .reports import ReportsLayer

ISSUED_FILE = "issued_file"  # RecordRow.kind: 발행본 파일의 저장소 키
ISSUED_FORMATS = {"docx": "DOCX", "hwpx": "HWPX", "xlsx": "엑셀 모델"}


def _warn_in_workbook(path: Path, *, saved: float, now_value: float) -> None:
    """다시 계산한 값이 저장된 산정과 다르면 엑셀 맨 앞 시트에 알린다."""
    from openpyxl import load_workbook

    book = load_workbook(path)
    sheet = book.create_sheet("알림", 0)
    sheet["A1"] = (
        f"이 엑셀의 기술가치({now_value:,.2f})가 저장된 산정 결과({saved:,.2f})와 다릅니다. "
        "산정한 뒤 계산 엔진이 바뀌었습니다. 보고서의 값은 저장된 산정 결과입니다."
    )
    book.save(path)


class ExportsLayer(ReportsLayer):
    def issue(self, user: User, pid: str) -> ReportDraft:
        """승인된 보고서를 발행하고 잠근다.

        검토·승인한 그 내용일 때만 발행한다. DOCX·HWPX·엑셀은 이때 만들어 보관하고, 그 뒤에는
        보관한 파일을 준다 (기관 정보나 기준표가 바뀌어도 발행본은 그대로다).
        """
        require(user, Role.APPROVER)
        again = " 프로젝트 화면에서 반려한 뒤, 평가자가 보고서를 확인하고 검토·승인을 다시 받으세요"
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid)
            s.refresh(row, with_for_update=True)  # 확인한 내용이 발행 도중 바뀌지 않게
            rep = self._report_row(s, pid)
            if rep is None:
                raise StateError("보고서 초안이 없습니다")
            if self._graph(row).locked:
                raise StateError("발행된 보고서는 바꿀 수 없습니다")
            self._check_duties(row, user, "issued")
            self._check_line(row, user, "issued")
            self._graph(row).mark("issued", NodeStatus.DONE)  # 사본으로 순서만 확인한다
            draft = _load_draft(rep.draft)
            valuation = _must(s.get(ValuationRow, rep.valuation_id), "가치 산정")
            inp = ValuationInput.model_validate(valuation.input)
            result = ValuationResult.model_validate(valuation.result)
            spec = self._spec(inp.meta.purpose.value)
            review = (
                QualityReview.model_validate(row.quality_review) if row.quality_review else None
            )
            if (
                review is None
                or review.outcome != "passed"
                or review.report_sha256 != _report_sha(draft)
            ):
                raise StateError("검토·승인 뒤 보고서가 바뀌어 발행할 수 없습니다." + again)
            qa = self._check(draft, pid, spec, inp, result, for_issue=True)
            if not qa.passed:
                raise StateError(
                    f"QA 오류 {len(qa.errors)}건이 있어 발행할 수 없습니다: "
                    + "; ".join(i.message for i in qa.errors[:5])
                    + "."
                    + again
                )
            if self._apply_engagement(draft.model_copy(deep=True), pid, spec, inp, result):
                raise StateError(
                    "승인 뒤 평가 기본사항·참여 평가자·자격·기관 정보가 바뀌어 발행할 수 없습니다. "
                    "프로젝트 화면에서 반려한 뒤, 평가자가 보고서 초안을 다시 만들고 검토·승인을 "
                    "다시 받으세요"
                )
            signed_draft = draft.model_copy(deep=True)  # 검토 서명이 가리키는 내용 (발행 표시 전)
            draft.status = "issued"
            draft.issued_at = now()
            draft.report_no, bump_seq = self._next_report_no(s, row, draft.issued_at)
            draft.signatures = self._signatures(s, row, user, draft.issued_at, signed_draft)
            # 일반사항 표의 보고일을 채운다 (내용은 승인된 그대로)
            self._apply_engagement(draft, pid, spec, inp, result)
            files = self._store_issued(pid, draft, inp, result, _utc(valuation.created_at))
            # 감사 기록은 다른 연결로 쓴다. SQLite 잠금에 걸리지 않게 이 세션의 쓰기보다 먼저 한다
            self._graph_update(s, row, "issued", NodeStatus.DONE, user, draft.id)
            rep.draft = draft.model_dump(mode="json")
            s.add_all(files)
            bump_seq()  # 마지막에 쓴다 (_next_report_no 설명)
        self.audit.append(
            user.actor,
            "report.issue",
            pid,
            {
                "report_id": draft.id,
                "tech_value": draft.tech_value,
                "files": {f.data["format"]: f.data["sha256"] for f in files},
            },
        )
        return draft

    # ---- 보고서 파일: 만들기, 발행본 보관 ----

    def _render_docx(
        self,
        draft: ReportDraft,
        inp: ValuationInput,
        result: ValuationResult,
        notice: str | None = None,
    ) -> bytes:
        with tempfile.TemporaryDirectory() as tmp:
            return render_docx(
                draft,
                self._spec(inp.meta.purpose.value),
                inp,
                result,
                Path(tmp) / "r.docx",
                self.report_meta(inp),
                template=self.report_template(),
                notice=notice,
            ).read_bytes()

    def _render_hwpx(
        self,
        draft: ReportDraft,
        inp: ValuationInput,
        result: ValuationResult,
        notice: str | None = None,
    ) -> bytes:
        spec = self._spec(inp.meta.purpose.value)
        return render_hwpx(draft, spec, inp, result, self.report_meta(inp), notice=notice)

    def _render_xlsx(
        self, inp: ValuationInput, result: ValuationResult, valued_at: datetime
    ) -> bytes:
        """엑셀 모델. 산정할 때 쓴 기준표로 만든다 (그 뒤 설치한 표는 쓰지 않는다)."""
        evaluation = evaluate_full(inp, self._reference_store_at(valued_at))
        with tempfile.TemporaryDirectory() as tmp:
            path = export_xlsx(evaluation, Path(tmp) / "m.xlsx")
            now_value = evaluation.result.tech_value
            if abs(now_value - result.tech_value) > 1e-6:
                _warn_in_workbook(path, saved=result.tech_value, now_value=now_value)
            return path.read_bytes()

    def _reference_store_at(self, at: datetime) -> ReferenceStore:
        """그 시각에 쓰던 기준표. 바뀐 표도 행은 남아 있으므로 설치 순서대로 다시 쌓는다."""
        store = ReferenceStore.builtin()
        with self.db.session() as s:
            for row in s.scalars(select(ReferenceRow).order_by(ReferenceRow.id)):
                if _utc(row.installed_at) <= at:
                    store.add(ReferenceTable.model_validate(row.table))
        return store

    def _store_issued(
        self,
        pid: str,
        draft: ReportDraft,
        inp: ValuationInput,
        result: ValuationResult,
        valued_at: datetime,
    ) -> list[RecordRow]:
        """발행본 파일을 프로젝트 저장소에 넣고, 발행과 함께 저장할 기록을 돌려준다.

        발행이 되돌려지면 파일만 남는다. 가리키는 기록이 없어 쓰이지 않고 프로젝트와 함께 지워진다.
        """
        files = {
            "docx": self._render_docx(draft, inp, result),
            "xlsx": self._render_xlsx(inp, result, valued_at),
        }
        try:
            files["hwpx"] = self._render_hwpx(draft, inp, result)
        except Exception as exc:  # 시험용 형식이라 만들지 못해도 발행은 한다
            log.warning("hwpx not stored: %s", type(exc).__name__, extra={"project": pid})
        return [
            RecordRow(
                project_id=pid,
                kind=ISSUED_FILE,
                record_id=f"{draft.id}.{fmt}",
                data={
                    "format": fmt,
                    "blob_key": self.blobs.put(data, namespace=pid),
                    "sha256": hashlib.sha256(data).hexdigest(),
                },
            )
            for fmt, data in files.items()
        ]

    def issued_file(self, user: User, pid: str, fmt: str) -> bytes | None:
        """보관한 발행본 파일. 발행 전이거나 보관하지 않은 옛 발행본이면 None."""
        with self.db.session() as s:
            self._row(s, user, pid)
            keys = [d["blob_key"] for d in self._records(s, pid, ISSUED_FILE) if d["format"] == fmt]
        if not keys:
            return None
        try:
            return self.blobs.get(keys[-1])
        except FileNotFoundError:
            log.error("issued file missing", extra={"project": pid})
            return None

    def missing_issued_files(self, user: User, pid: str) -> list[str]:
        """발행했지만 보관본이 없는 형식 (이 기능 전에 발행했거나 HWPX를 만들지 못한 경우)."""
        with self.db.session() as s:
            if not self._graph(self._row(s, user, pid)).locked:
                return []
            kept = {d["format"] for d in self._records(s, pid, ISSUED_FILE)}
        return [label for fmt, label in ISSUED_FORMATS.items() if fmt not in kept]

    def _next_report_no(
        self, s: Any, row: ProjectRow, issued_at: datetime
    ) -> tuple[str, Callable[[], None]]:
        """기관 번호 형식으로 보고서 번호를 정하고, 일련번호를 올리는 함수를 돌려준다 (K1).

        일련번호 행은 발행 트랜잭션 처음에 잠가 읽고(PostgreSQL FOR UPDATE), 올리는 쓰기는
        트랜잭션 마지막에 한다. SQLite는 먼저 쓰면 감사 기록(별도 연결)이 잠금에 걸린다.
        발행이 실패해 트랜잭션이 되돌려지면 번호도 되돌려진다.
        """
        fmt = self.institution().report_no_format
        seq, bump = 0, lambda: None
        if reportno.uses_seq(fmt):
            scope = reportno.seq_scope(fmt, issued_at)
            self._ensure_seq_row()
            counter = s.scalars(
                select(SettingRow).where(SettingRow.key == "report_seq").with_for_update()
            ).one()
            seq = int((counter.value or {}).get(scope, 0)) + 1

            def bump() -> None:
                counter.value = {**(counter.value or {}), scope: seq}
                counter.updated_at = now()

        number = reportno.render(
            fmt,
            issued_at=issued_at,
            seq=seq,
            project_id=row.id,
            revision=row.revision or 1,
            purpose=row.purpose,
        )
        return number, bump

    def _ensure_seq_row(self) -> None:
        """일련번호 행을 미리 만든다 (처음 두 건이 동시에 발행돼도 행을 하나만 만들게)."""
        try:
            with self.db.session() as s, s.begin():
                if s.get(SettingRow, "report_seq") is None:
                    s.add(SettingRow(key="report_seq", value={}, updated_by="system"))
        except IntegrityError:
            pass  # 다른 발행이 먼저 만들었다

    def _signatures(
        self,
        s: Any,
        row: ProjectRow,
        issuer: User,
        at: datetime,
        draft: ReportDraft | None = None,
    ) -> list[Signature]:
        """보고서 서명란: 작성 평가자, 검토자, 승인·발행자 (단계 기록의 수행자)."""
        graph = self._graph(row)

        def person(role: str, username: str | None, when: datetime | None) -> Signature | None:
            if not username:
                return None
            user_row = s.scalars(select(UserRow).where(UserRow.username == username)).first()
            name = user_row.display_name if user_row is not None else username
            return Signature(role=role, name=name, username=username, at=when)

        evaluators = [row.created_by] + [m for m in (row.members or []) if m != row.created_by]
        out = [person("평가자", u, graph.state["valuation"].updated_at) for u in evaluators]
        sha = _report_sha(draft) if draft is not None else None
        signoffs = self._line(row).valid_signoffs(sha) if sha else []
        if signoffs:
            out.extend(person("검토자", so.by, so.at) for so in signoffs)
        else:
            out.append(person("검토자", graph.state["review"].by, graph.state["review"].updated_at))
        out.append(person("승인자", graph.state["approval"].by, graph.state["approval"].updated_at))
        if issuer.username != graph.state["approval"].by:
            out.append(person("발행자", issuer.username, at))
        return [x for x in out if x is not None]

    def report_docx(self, user: User, pid: str) -> bytes:
        return self._report_file(user, pid, "docx", self._render_docx)

    def report_hwpx(self, user: User, pid: str) -> bytes:
        """HWPX (시험용, 구조 검증만). 한글에서 열리는지는 기관 환경에서 확인한다."""
        return self._report_file(user, pid, "hwpx", self._render_hwpx)

    def _report_file(
        self,
        user: User,
        pid: str,
        fmt: str,
        render: Callable[[ReportDraft, ValuationInput, ValuationResult, str | None], bytes],
    ) -> bytes:
        """발행본은 보관한 파일을 그대로 주고, 없으면 만든다 (다시 만든 파일에는 알림을 적는다)."""
        view = self.report_view(user, pid)
        draft = view.draft
        data = self.issued_file(user, pid, fmt) if draft.status == "issued" else None
        event = {"report_id": draft.id, "status": draft.status, "stored": data is not None}
        if fmt != "docx":
            event["format"] = fmt
        if data is None:
            notice = OUTDATED_NOTICE if view.outdated else None
            if draft.status == "issued":
                notice = REBUILT_NOTICE
            data = render(draft, view.inp, view.result, notice)
        self.audit.append(user.actor, "export.report", pid, event)
        return data

    def model_xlsx(self, user: User, pid: str) -> bytes:
        data = self.issued_file(user, pid, "xlsx")
        if data is None:
            latest = self.latest_valuation(user, pid)
            if latest is None:
                raise StateError("가치 산정 결과가 없습니다")
            vid, inp, result = latest
            with self.db.session() as s:
                valued_at = _utc(_must(s.get(ValuationRow, vid), "가치 산정").created_at)
            data = self._render_xlsx(inp, result, valued_at)
        self.audit.append(user.actor, "export.model", pid, {})
        return data

    def audit_events(self, user: User, pid: str | None = None) -> list[dict[str, Any]]:
        if pid is None:
            require(user, Role.AUDITOR)
        else:
            with self.db.session() as s:
                self._row(s, user, pid)
        return [e.model_dump(mode="json") for e in self.audit.query(pid)]

    def audit_search(
        self,
        user: User,
        *,
        pid: str | None = None,
        actor: str | None = None,
        action: str | None = None,
        limit: int = 500,
    ) -> list[AuditEvent]:
        """감사자 화면: 전체 감사 기록을 최근 것부터 거른다 (열람도 기록한다)."""
        require(user, Role.AUDITOR)
        events = self.audit.query(pid or None)
        if actor:
            events = [e for e in events if actor in e.actor]
        if action:
            events = [e for e in events if e.action.startswith(action)]
        self.audit.append(
            user.actor,
            "audit.view",
            None,
            {"project": pid or None, "actor": actor or None, "action": action or None},
        )
        return list(reversed(events))[:limit]

    def usage(self, user: User, pid: str | None = None) -> dict[str, Any]:
        """AI 사용량·비용 집계 (감사 기록 기준). 평가 1건의 원가 산정에 쓴다 (C4).

        비용은 LLM 설정의 price_per_mtok가 있을 때만 계산하고, 없는 호출 수를 따로 센다.
        """
        if pid is None:
            require(user, Role.ADMIN)
        else:
            with self.db.session() as s:
                self._row(s, user, pid)
        events = self.audit.query(pid)
        llm = [e.data for e in events if e.action == "llm.call"]
        by_step: dict[str, dict[str, Any]] = {}
        for c in llm:
            key = str(c.get("step") or "-")
            row = by_step.setdefault(
                key,
                {
                    "calls": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cost_usd": 0.0,
                    "latency_ms": 0,
                },
            )
            row["calls"] += 1
            row["input_tokens"] += int(c.get("input_tokens") or 0)
            row["output_tokens"] += int(c.get("output_tokens") or 0)
            row["cost_usd"] += float(c.get("cost_usd") or 0.0)
            row["latency_ms"] += int(c.get("latency_ms") or 0)
        models = sorted({f"{c.get('backend')}/{c.get('model')}" for c in llm})
        with self.db.session() as s:
            stmt = select(JobRow).where(JobRow.status.in_(["done", "failed"]))
            if pid is not None:
                stmt = stmt.where(JobRow.project_id == pid)
            jobs = [
                (_utc(j.finished_at) - _utc(j.started_at)).total_seconds()
                for j in s.scalars(stmt)
                if j.started_at and j.finished_at
            ]
        return {
            "project": pid,
            "llm": {
                "calls": len(llm),
                "input_tokens": sum(r["input_tokens"] for r in by_step.values()),
                "output_tokens": sum(r["output_tokens"] for r in by_step.values()),
                "cost_usd": round(sum(r["cost_usd"] for r in by_step.values()), 6),
                "calls_without_price": sum(1 for c in llm if c.get("cost_usd") is None),
                "blocked": sum(1 for e in events if e.action == "llm.blocked"),
                "models": models,
                "by_step": by_step,
            },
            "external": {
                "requests": sum(1 for e in events if e.action == "egress.request"),
                "blocked": sum(1 for e in events if e.action.startswith("egress.blocked")),
            },
            "jobs": {"count": len(jobs), "seconds": round(sum(jobs), 1)},
        }
