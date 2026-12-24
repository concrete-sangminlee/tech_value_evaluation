"""분석 에이전트 실행과 제안·발견 저장 (작업 큐가 부른다).

에이전트 하나가 끝날 때마다 결과를 저장한다. 뒤의 에이전트가 실패해도 앞의 결과가 남고, 워커가
죽어 작업을 다시 돌려도 끝난 에이전트는 다시 부르지 않는다 (같은 분석에 비용을 두 번 쓰지 않음).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel
from sqlalchemy import select

from ..agents.context import AgentContext
from ..agents.proposals import Finding, Proposal
from ..agents.registry import run_analysis
from ..agents.runtime import AgentRun
from ..archive import METHOD_LABELS
from ..auth import User
from ..confidential import ConfidentialTerms
from ..evidence.models import Evidence
from ..graph import NodeStatus
from ..storage import JobRow, ProjectRow, RecordRow, now
from ._common import AGENT_NODES, PURPOSES, NotFoundError, StateError, _must, log
from ._proposal_rules import get as value_at
from .documents import DocumentsLayer

# 에이전트가 스스로 끝내지 못한 이유 (단계 비고와 분석 카드에 보인다)
STOP_NOTES = {
    "max_turns": "중간에 멈춤 (횟수 한도)",
    "max_tokens": "중간에 멈춤 (출력 길이 한도)",
    "refusal": "모델이 답변을 거부함",
}

# 어떤 값을 제안해야 쓰이는지 에이전트가 알도록 알려 주는 산정 방식
_FACT_METHODS = (
    ("revenue.method", "매출 추정 방식"),
    ("economic_life.method", "경제적 수명 방식"),
    ("discount_rate.method", "할인율 방식"),
    ("royalty.model", "로열티공제법 모델"),
)


def stop_note(reason: str) -> str:
    if reason == "end_turn":
        return ""
    return STOP_NOTES.get(reason, f"중간에 멈춤 ({reason})")


def project_facts(row: ProjectRow) -> tuple[str, str | None]:
    """에이전트에게 알릴 평가의 사실과 금액 단위. 평가명·의뢰자 등 기밀일 수 있는 것은 뺀다."""
    draft = row.input_draft or {}
    unit = value_at(draft, "meta.currency_unit")
    methods = [METHOD_LABELS["income"]] + [
        label for key, label in METHOD_LABELS.items() if isinstance(draft.get(key), dict)
    ]
    facts = [
        f"평가 금액 단위: {unit}" if unit else "",
        f"평가기준일: {value_at(draft, 'meta.valuation_date') or row.valuation_date}",
        f"평가 목적: {PURPOSES.get(row.purpose, row.purpose)}",
        f"적용하는 평가방법: {', '.join(methods)}",
    ]
    for path, label in _FACT_METHODS:
        value = value_at(draft, path)
        if value:
            facts.append(f"{label}: {value}")
    return "\n".join(f for f in facts if f), unit


def finished_agents(job: JobRow) -> set[str]:
    """이 작업에서 이미 끝나 결과를 저장한 에이전트."""
    return {str(r.get("agent")) for r in (job.result or {}).get("runs", [])}


class AgentReport(BaseModel):
    """에이전트의 마지막 실행 (분석 카드에 보인다)."""

    agent: str
    at: datetime | None
    text: str
    stopped: str = ""
    proposals: int = 0
    findings: int = 0
    rejected: int = 0  # 거부되거나 실패한 도구 호출


class _Saved:
    """이미 저장한 근거·분석의 id와 제안의 상태. 새로 생기거나 바뀐 것만 쓰기 위해 둔다."""

    def __init__(self, ctx: AgentContext) -> None:
        self.update(ctx)

    def update(self, ctx: AgentContext) -> None:
        self.ids = {*ctx.evidence, *(f.id for f in ctx.findings)}
        self.status = {p.id: p.status for p in ctx.proposals}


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
            facts, unit = project_facts(row)
        ctx = AgentContext.create(
            pid,
            docs,
            policy=self.settings.egress_policy(),
            terms=terms,
            audit=self.audit,
            transport=self.transport,
        )
        ctx.project_facts, ctx.currency_unit = facts, unit
        ctx.evidence = self.evidence(user, pid)
        ctx.proposals = self.proposals(user, pid)
        ctx.findings = self.findings(user, pid)
        return ctx

    def agent_reports(self, user: User, pid: str) -> list[AgentReport]:
        """에이전트마다 가장 최근 실행의 마지막 요약 (부족한 자료 등)과 거부된 도구 호출 수."""
        latest: dict[str, AgentReport] = {}
        with self.db.session() as s:
            self._row(s, user, pid)
            for job in s.scalars(
                select(JobRow).where(JobRow.project_id == pid).order_by(JobRow.id.desc())
            ):
                for data in (job.result or {}).get("runs", []):
                    run = AgentRun.model_validate(data)
                    latest.setdefault(
                        run.agent,
                        AgentReport(
                            agent=run.agent,
                            at=job.finished_at or job.started_at,
                            text=run.final_text.strip(),
                            stopped=stop_note(run.stop_reason),
                            proposals=len(run.proposal_ids),
                            findings=len(run.finding_ids),
                            rejected=sum(not c.ok for c in run.tool_calls),
                        ),
                    )
        return [latest[a] for a in AGENT_NODES if a in latest]

    def _do_analysis(self, user: User, pid: str, agents: list[str], job_id: int) -> None:
        if self.gateway is None:
            raise StateError("LLM 게이트웨이가 설정되지 않았습니다 (TVE_LLM_CONFIG)")
        with self.db.session() as s:
            done = finished_agents(_must(s.get(JobRow, job_id), "작업"))
        todo = [a for a in agents if a not in done]
        if not todo:
            return
        ctx = self._context(user, pid)
        saved = _Saved(ctx)
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid, write=True)
            event = self._graph_mark(row, AGENT_NODES[todo[0]], NodeStatus.RUNNING, user)
        self.audit.append(user.actor, "graph.update", pid, event)
        for agent, following in zip(todo, [*todo[1:], None], strict=True):
            try:
                run = run_analysis(self.gateway, ctx, [agent])[0]
            except Exception:
                # 실패하기 전에 근거와 함께 만든 제안은 남긴다. 단계 표시는 process()가 한다
                try:
                    self._save_agent(user, pid, job_id, ctx, saved)
                except Exception:  # 프로젝트 삭제 등: 처음 오류를 알리는 것이 먼저다
                    log.warning("partial analysis not saved", extra={"job_id": job_id})
                raise
            self._save_agent(user, pid, job_id, ctx, saved, run, following)

    def _save_agent(
        self,
        user: User,
        pid: str,
        job_id: int,
        ctx: AgentContext,
        saved: _Saved,
        run: AgentRun | None = None,
        following: str | None = None,
    ) -> None:
        """새 근거·제안·분석과 단계 상태를 한 거래로 저장한다.

        다음 에이전트의 '실행 중' 표시도 같은 거래에서 한다: 사이에 파라미터가 확정되지 않게.
        """
        events: list[dict[str, Any]] = []
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid, write=True)
            if self._graph(row).locked:
                raise StateError("발행된 평가에는 분석 결과를 넣을 수 없습니다")
            fresh: list[tuple[str, Evidence | Proposal | Finding]] = [
                *(("evidence", e) for e in ctx.evidence.values() if e.id not in saved.ids),
                *(("proposal", p) for p in ctx.proposals if p.id not in saved.status),
                *(("finding", f) for f in ctx.findings if f.id not in saved.ids),
            ]
            for kind, item in fresh:
                s.add(
                    RecordRow(
                        project_id=pid,
                        kind=kind,
                        record_id=item.id,
                        data=item.model_dump(mode="json"),
                    )
                )
            for p in ctx.proposals:
                if p.status == "superseded" and saved.status.get(p.id, p.status) != p.status:
                    self._supersede(s, pid, p.id)
            if run is not None:
                status = (
                    NodeStatus.DONE
                    if run.stop_reason in ("end_turn", "max_turns")
                    else NodeStatus.FAILED
                )
                note = " · ".join(
                    x for x in (f"제안 {len(run.proposal_ids)}건", stop_note(run.stop_reason)) if x
                )
                events.append(self._graph_mark(row, AGENT_NODES[run.agent], status, user, note))
                if following is not None:
                    node = AGENT_NODES[following]
                    events.append(self._graph_mark(row, node, NodeStatus.RUNNING, user))
                job = _must(s.get(JobRow, job_id), "작업")
                runs = (job.result or {}).get("runs", [])
                job.result = {"runs": [*runs, run.model_dump(mode="json")]}
        saved.update(ctx)
        for event in events:  # 다른 연결로 쓰므로 거래가 끝난 뒤에 남긴다 (SQLite 잠금)
            self.audit.append(user.actor, "graph.update", pid, event)

    def _supersede(self, s: Any, pid: str, proposal_id: str) -> None:
        """새 제안으로 바뀐 옛 제안. 분석하는 동안 평가자가 결정한 제안은 그대로 둔다."""
        row = s.scalars(
            select(RecordRow).where(
                RecordRow.project_id == pid,
                RecordRow.kind == "proposal",
                RecordRow.record_id == proposal_id,
            )
        ).first()
        if row is not None and row.data.get("status") == "proposed":
            row.data = {**row.data, "status": "superseded"}
            row.updated_at = now()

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
