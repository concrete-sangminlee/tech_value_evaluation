"""분석 요청, 제안 결정, 평가 입력, 가치 산정."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from tve_engine import ValuationInput, evaluate_full
from tve_engine.models import ValuationResult

from ..agents.proposals import Proposal, apply_proposals
from ..agents.registry import ANALYSIS_ORDER
from ..auth import Role, User, require
from ..graph import NodeStatus
from ..storage import ProjectRow, ValuationRow
from ._common import (
    AGENT_NODES,
    NotFoundError,
    StateError,
    _flatten,
    _utc,
    jsonable,
    validation_errors,
)
from .jobs import JobsLayer


class ValuationLayer(JobsLayer):
    def run_analysis(self, user: User, pid: str, agents: list[str] | None = None) -> int:
        require(user, Role.EVALUATOR)
        agents = agents or list(ANALYSIS_ORDER)
        unknown = [a for a in agents if a not in AGENT_NODES]
        if unknown:
            raise ValueError(f"알 수 없는 에이전트: {unknown}")
        return self.enqueue(user, pid, "analysis", {"agents": agents})

    def decide(
        self, user: User, pid: str, proposal_id: str, accept: bool, note: str | None = None
    ) -> Proposal:
        require(user, Role.EVALUATOR)
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid, write=True)
            if self._graph(row).locked:
                raise StateError("발행된 평가는 바꿀 수 없습니다")
            data = next(
                (d for d in self._records(s, pid, "proposal") if d["id"] == proposal_id), None
            )
            if data is None:
                raise NotFoundError(f"제안을 찾을 수 없습니다: {proposal_id}")
            proposal = Proposal.model_validate(data)
            if (
                accept
                and proposal.key.startswith("royalty.")
                and not isinstance((row.input_draft or {}).get("royalty"), dict)
            ):
                raise StateError(
                    "로열티공제법 입력이 없는 평가입니다. 입력 화면에서 로열티공제법을 먼저 켜세요"
                )
            if proposal.status not in ("proposed", "accepted", "rejected"):
                raise StateError(f"'{proposal.status}' 상태의 제안은 결정할 수 없습니다")
            proposal.status = "accepted" if accept else "rejected"
            self._save_record(s, pid, "proposal", proposal_id, proposal.model_dump(mode="json"))
            if accept:
                row.input_draft = apply_proposals(row.input_draft, [proposal])
                self._unconfirm(s, row, user, "제안 수용")
        self.audit.append(
            user.actor,
            "proposal.accept" if accept else "proposal.reject",
            pid,
            {"proposal_id": proposal_id, "key": proposal.key, "note": note},
        )
        return proposal

    def _unconfirm(self, s: Any, row: ProjectRow, user: User, reason: str) -> None:
        graph = self._graph(row)
        if graph.status("parameters") == NodeStatus.CONFIRMED:
            graph.state["parameters"].status = NodeStatus.STALE
            graph.state["parameters"].note = reason
            graph.invalidate_downstream("parameters")
            row.graph = graph.dump()
            row.confirmed_input = None
            self.audit.append(
                user.actor,
                "graph.update",
                row.id,
                {"node": "parameters", "status": "stale", "reason": reason},
            )

    def input_draft(self, user: User, pid: str) -> tuple[dict[str, Any], list[str]]:
        with self.db.session() as s:
            row = self._row(s, user, pid)
            draft = dict(row.input_draft)
        _, errors = validation_errors(draft)
        return draft, errors

    def set_input(self, user: User, pid: str, data: dict[str, Any]) -> list[str]:
        require(user, Role.EVALUATOR)
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid, write=True)
            if self._graph(row).locked:
                raise StateError("발행된 평가는 바꿀 수 없습니다")
            data = jsonable(data)
            if data != row.input_draft:
                row.input_draft = data
                self._unconfirm(s, row, user, "입력 수정")
        _, errors = validation_errors(data)
        self.audit.append(user.actor, "input.update", pid, {"valid": not errors})
        return errors

    def valuation_history(self, user: User, pid: str) -> list[dict[str, Any]]:
        """가치 산정 실행 이력과 직전 실행 대비 입력 변경."""
        with self.db.session() as s:
            project = self._row(s, user, pid)
            rows = list(
                s.scalars(
                    select(ValuationRow)
                    .where(ValuationRow.project_id == pid)
                    .order_by(ValuationRow.id)
                )
            )
            items = [(r.id, r.created_at, r.created_by, r.input, r.result) for r in rows]
            parent = None
            if project.revision_of:
                # 개정판의 첫 실행은 이전 판의 마지막 산정과 비교한다
                parent = s.scalars(
                    select(ValuationRow)
                    .where(ValuationRow.project_id == project.revision_of)
                    .order_by(ValuationRow.id.desc())
                ).first()
            parent_input = parent.input if parent is not None else None
        history: list[dict[str, Any]] = []
        previous: dict[str, Any] | None = _flatten(parent_input) if parent_input else None
        for vid, at, by, inp, result in items:
            baseline = "이전 판" if not history and parent_input else "직전 실행"
            flat = _flatten(inp)
            changes = (
                [
                    {"path": k, "before": previous.get(k), "after": flat.get(k)}
                    for k in sorted(set(previous) | set(flat))
                    if previous.get(k) != flat.get(k)
                ]
                if previous is not None
                else []
            )
            conclusion = (result.get("conclusion") or {}).get("value")
            history.append(
                {
                    "id": vid,
                    "at": _utc(at),
                    "by": by,
                    "tech_value": result.get("tech_value"),
                    "concluded_value": conclusion
                    if conclusion is not None
                    else result.get("tech_value"),
                    "changes": changes,
                    "baseline": baseline,
                    "first": previous is None,
                }
            )
            previous = flat
        return list(reversed(history))

    def input_notes(self, user: User, pid: str) -> dict[str, Any]:
        with self.db.session() as s:
            return dict(self._row(s, user, pid).input_notes or {})

    def save_input_section(
        self, user: User, pid: str, draft: dict[str, Any], notes: dict[str, Any], section: str
    ) -> list[str]:
        """입력 화면 한 섹션을 저장한다 (초안 + 근거 메모)."""
        require(user, Role.EVALUATOR)
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid, write=True)
            if self._graph(row).locked:
                raise StateError("발행된 평가는 바꿀 수 없습니다")
            draft = jsonable(draft)
            notes = jsonable(notes)
            # 근거 메모도 평가 기록의 일부다: 바뀌면 확정·검토·승인을 다시 받는다
            changed = draft != row.input_draft or notes != (row.input_notes or {})
            row.input_draft = draft
            row.input_notes = notes
            if changed:
                self._unconfirm(s, row, user, f"입력 수정: {section}")
        _, errors = validation_errors(draft)
        self.audit.append(
            user.actor, "input.update", pid, {"section": section, "valid": not errors}
        )
        return errors

    def preview(self, user: User, pid: str) -> ValuationResult | None:
        """입력 초안이 완성되어 있으면 저장 없이 미리 계산한다."""
        draft, errors = self.input_draft(user, pid)
        if errors:
            return None
        try:
            return evaluate_full(
                ValuationInput.model_validate(draft), self.reference_store()
            ).result
        except ValueError:
            return None

    def confirm_parameters(self, user: User, pid: str) -> ValuationInput:
        require(user, Role.EVALUATOR)
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid, write=True)
            inp, errors = validation_errors(row.input_draft)
            if inp is None:
                raise StateError("입력이 완성되지 않았습니다: " + "; ".join(errors[:5]))
            row.confirmed_input = inp.model_dump(mode="json")
            self._graph_update(s, row, "parameters", NodeStatus.CONFIRMED, user)
        return inp

    def run_valuation(self, user: User, pid: str) -> ValuationResult:
        require(user, Role.EVALUATOR)
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid, write=True)
            if (
                row.confirmed_input is None
                or self._graph(row).status("parameters") != NodeStatus.CONFIRMED
            ):
                raise StateError("파라미터를 먼저 확정하세요")
            inp = ValuationInput.model_validate(row.confirmed_input)
            evaluation = evaluate_full(inp, self.reference_store())
            s.add(
                ValuationRow(
                    project_id=pid,
                    input=row.confirmed_input,
                    result=evaluation.result.model_dump(mode="json"),
                    created_by=user.username,
                )
            )
            self._graph_update(
                s,
                row,
                "valuation",
                NodeStatus.DONE,
                user,
                f"기술가치 {evaluation.result.tech_value:,.1f}",
            )
        return evaluation.result

    def latest_valuation(
        self, user: User, pid: str
    ) -> tuple[int, ValuationInput, ValuationResult] | None:
        with self.db.session() as s:
            self._row(s, user, pid)
            v = s.scalars(
                select(ValuationRow)
                .where(ValuationRow.project_id == pid)
                .order_by(ValuationRow.id.desc())
            ).first()
            if v is None:
                return None
            return (
                v.id,
                ValuationInput.model_validate(v.input),
                ValuationResult.model_validate(v.result),
            )
