"""내보내기(DOCX·HWPX·엑셀), 감사 기록 열람, 사용량."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import select
from tve_engine import evaluate_full
from tve_engine.xlsx import export_xlsx

from ..audit import AuditEvent
from ..auth import Role, User, require
from ..reports import render_docx
from ..storage import JobRow
from ._common import StateError, _utc
from .reports import ReportsLayer


class ExportsLayer(ReportsLayer):
    def report_docx(self, user: User, pid: str) -> bytes:
        rep = self.latest_report(user, pid)
        latest = self.latest_valuation(user, pid)
        if rep is None or latest is None:
            raise StateError("보고서 초안이 없습니다")
        _, draft, _ = rep
        _, inp, result = latest
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            path = render_docx(
                draft,
                self._spec(inp.meta.purpose.value),
                inp,
                result,
                Path(tmp) / "r.docx",
                self.report_meta(inp),
                template=self.report_template(),
            )
            data = path.read_bytes()
        self.audit.append(
            user.actor, "export.report", pid, {"report_id": draft.id, "status": draft.status}
        )
        return data

    def report_hwpx(self, user: User, pid: str) -> bytes:
        """HWPX (시험용, 구조 검증만). 한글에서 열리는지는 기관 환경에서 확인한다."""
        from ..reports.hwpx import render_hwpx

        rep = self.latest_report(user, pid)
        latest = self.latest_valuation(user, pid)
        if rep is None or latest is None:
            raise StateError("보고서 초안이 없습니다")
        _, draft, _ = rep
        _, inp, result = latest
        data = render_hwpx(
            draft, self._spec(inp.meta.purpose.value), inp, result, self.report_meta(inp)
        )
        self.audit.append(
            user.actor,
            "export.report",
            pid,
            {"report_id": draft.id, "status": draft.status, "format": "hwpx"},
        )
        return data

    def model_xlsx(self, user: User, pid: str) -> bytes:
        latest = self.latest_valuation(user, pid)
        if latest is None:
            raise StateError("가치 산정 결과가 없습니다")
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            path = export_xlsx(
                evaluate_full(latest[1], self.reference_store()), Path(tmp) / "m.xlsx"
            )
            data = path.read_bytes()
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
