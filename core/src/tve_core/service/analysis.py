"""분석 에이전트 실행과 제안·발견 저장 (작업 큐가 부른다)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from ..agents.context import AgentContext
from ..agents.proposals import Finding, Proposal
from ..agents.registry import run_analysis
from ..auth import User
from ..confidential import ConfidentialTerms
from ..graph import NodeStatus
from ..storage import RecordRow, now
from ._common import AGENT_NODES, NotFoundError, StateError
from .documents import DocumentsLayer


class AnalysisLayer(DocumentsLayer):
    def proposals(self, user: User, pid: str) -> list[Proposal]:
        with self.db.session() as s:
            self._row(s, user, pid)
            return [Proposal.model_validate(d) for d in self._records(s, pid, "proposal")]

    def findings(self, user: User, pid: str) -> list[Finding]:
        with self.db.session() as s:
            self._row(s, user, pid)
            return [Finding.model_validate(d) for d in self._records(s, pid, "finding")]

    def _context(self, user: User, pid: str) -> AgentContext:
        docs = self.documents(user, pid)
        with self.db.session() as s:
            row = self._row(s, user, pid)
            terms = ConfidentialTerms(row.confidential_terms)
        ctx = AgentContext.create(
            pid,
            docs,
            policy=self.settings.egress_policy(),
            terms=terms,
            audit=self.audit,
            transport=self.transport,
        )
        ctx.evidence = self.evidence(user, pid)
        ctx.proposals = self.proposals(user, pid)
        ctx.findings = self.findings(user, pid)
        return ctx

    def _do_analysis(self, user: User, pid: str, agents: list[str]) -> dict[str, Any]:
        if self.gateway is None:
            raise StateError("LLM 게이트웨이가 설정되지 않았습니다 (TVE_LLM_CONFIG)")
        ctx = self._context(user, pid)
        before = {
            "evidence": set(ctx.evidence),
            "proposal": {p.id for p in ctx.proposals},
            "finding": {f.id for f in ctx.findings},
        }
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid, write=True)
            for a in agents:
                self._graph_update(s, row, AGENT_NODES[a], NodeStatus.RUNNING, user)
        runs = run_analysis(self.gateway, ctx, agents)
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid, write=True)
            for e in ctx.evidence.values():
                if e.id not in before["evidence"]:
                    s.add(
                        RecordRow(
                            project_id=pid,
                            kind="evidence",
                            record_id=e.id,
                            data=e.model_dump(mode="json"),
                        )
                    )
            for p in ctx.proposals:
                if p.id not in before["proposal"]:
                    s.add(
                        RecordRow(
                            project_id=pid,
                            kind="proposal",
                            record_id=p.id,
                            data=p.model_dump(mode="json"),
                        )
                    )
                else:
                    self._save_record(
                        s, pid, "proposal", p.id, p.model_dump(mode="json")
                    )  # superseded 등
            for f in ctx.findings:
                if f.id not in before["finding"]:
                    s.add(
                        RecordRow(
                            project_id=pid,
                            kind="finding",
                            record_id=f.id,
                            data=f.model_dump(mode="json"),
                        )
                    )
            for run in runs:
                status = (
                    NodeStatus.DONE
                    if run.stop_reason in ("end_turn", "max_turns")
                    else NodeStatus.FAILED
                )
                self._graph_update(
                    s, row, AGENT_NODES[run.agent], status, user, f"제안 {len(run.proposal_ids)}건"
                )
        return {"runs": [r.model_dump(mode="json") for r in runs]}

    def _save_record(
        self, s: Any, pid: str, kind: str, record_id: str, data: dict[str, Any]
    ) -> None:
        row = s.scalars(
            select(RecordRow).where(
                RecordRow.project_id == pid,
                RecordRow.kind == kind,
                RecordRow.record_id == record_id,
            )
        ).first()
        if row is None:
            raise NotFoundError(f"{kind} {record_id}")
        row.data = data
        row.updated_at = now()
