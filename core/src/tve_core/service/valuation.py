"""분석 요청, 제안 결정, 평가 입력, 가치 산정."""

from __future__ import annotations

from contextlib import suppress
from datetime import date
from typing import Any

from sqlalchemy import select
from tve_engine import ValuationInput, evaluate_full
from tve_engine.models import ValuationResult
from tve_engine.money import format_money

from ..agents.proposals import Proposal
from ..agents.registry import ANALYSIS_ORDER
from ..auth import Role, User, require
from ..graph import NodeStatus
from ..storage import ProjectRow, ValuationRow
from . import _proposal_rules as rules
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
from .projects import edition_name


class Decision(Proposal):
    """수용·거절한 제안과, 평가자에게 알릴 말 (없으면 빈 문자열)."""

    notice: str = ""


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
    ) -> Decision:
        """제안을 수용하거나 거절한다. 수용했던 제안을 거절하면 입력도 수용 전 값으로 되돌린다."""
        require(user, Role.EVALUATOR)
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid, write=True)
            if self._graph(row).locked:
                raise StateError("발행된 평가는 바꿀 수 없습니다")
            records = self._records(s, pid, "proposal")
            data = next((d for d in records if d["id"] == proposal_id), None)
            if data is None:
                raise NotFoundError(f"제안을 찾을 수 없습니다: {proposal_id}")
            proposal = Proposal.model_validate(data)
            if proposal.status not in ("proposed", "accepted", "rejected"):
                raise StateError(f"'{proposal.status}' 상태의 제안은 결정할 수 없습니다")
            draft, undo = dict(row.input_draft or {}), data.get("undo")
            changed: list[dict[str, Any]] = []
            notices: list[str] = []
            if accept:
                draft, undo, changed, notices = self._accept(draft, proposal, undo, records)
            else:
                if proposal.status == "accepted":
                    draft, changed, notices = self._withdraw(draft, proposal, records)
                undo = None
            if draft != row.input_draft:
                row.input_draft = draft
                self._unconfirm(s, row, user, "제안 수용" if accept else "제안 거절")
            proposal.status = "accepted" if accept else "rejected"
            # 여기부터 DB에 쓴다: 감사 기록(다른 연결)은 앞에서 남겼거나 거래가 끝난 뒤 남긴다
            for d in [{**proposal.model_dump(mode="json"), "undo": undo}, *changed]:
                self._save_record(s, pid, "proposal", d["id"], d)
        self.audit.append(
            user.actor,
            "proposal.accept" if accept else "proposal.reject",
            pid,
            {"proposal_id": proposal_id, "key": proposal.key, "note": note},
        )
        return Decision(**proposal.model_dump(), notice=". ".join(notices))

    def _accept(
        self,
        draft: dict[str, Any],
        p: Proposal,
        undo: dict[str, Any] | None,
        records: list[dict[str, Any]],
    ) -> tuple[dict[str, Any], dict[str, Any] | None, list[dict[str, Any]], list[str]]:
        """제안 값을 넣은 입력, 수용 전 상태, 함께 고칠 다른 제안 기록, 안내.

        넣을 수 없으면 StateError.
        """
        if p.key.startswith("royalty.") and not isinstance(draft.get("royalty"), dict):
            raise StateError(
                "로열티공제법 입력이 없는 평가입니다. 입력 화면에서 로열티공제법을 먼저 켜세요"
            )
        problem = rules.unit_problem(draft, p)
        if problem:
            raise StateError(
                f"{p.label}: {problem}. 그대로 넣으면 자릿수가 틀릴 수 있어 반영하지 않았습니다. "
                "환산한 값을 입력 화면에 직접 적으세요"
            )
        new, before = rules.put(draft, p.key, p.value)
        old_errors = validation_errors(draft)[1]
        section = p.key.split(".", 1)[0]
        broken = [
            e
            for e in validation_errors(new)[1]
            if e not in old_errors and e.startswith((section + ".", section + ":"))
        ]
        need = rules.unmet(draft, p.key)
        if need is not None and (need.strict or broken):
            why = f" (지금 넣으면 입력 오류: {broken[0]})" if broken else ""
            raise StateError(
                f"{p.label}: 지금 산정 방식에서는 받을 수 없는 값이라 반영하지 않았습니다{why}. "
                f"쓰려면 입력 화면에서 {need.label}(으)로 바꾼 뒤 수용하세요"
            )
        notices = []
        if need is not None:
            notices.append(
                "값은 저장했지만 지금 산정 방식에서는 계산에 쓰이지 않습니다. "
                f"쓰려면 입력 화면에서 {need.label}(으)로 고르세요"
            )
        if before["cleared"]:
            emptied = ", ".join(f"{k} = {v}" for k, v in before["cleared"].items())
            notices.append(
                f"함께 쓸 수 없는 다른 방식의 값을 비웠습니다 ({emptied}). 거절하면 되돌립니다"
            )
        model_1 = rules.get(new, "economic_life.method") == "tct_model1"
        if before.get("filled"):
            weights = ", ".join(f"{w:g}" for w in rules.get(new, rules.LIFE_WEIGHTS))
            notices.append(
                f"영향요인 가중치가 비어 있어 실무가이드 표 17의 가중치({weights})를 함께 "
                "넣었습니다. 거절하면 되돌립니다"
                + (" (지금 고른 TCT 모델 Ⅰ은 가중치를 쓰지 않습니다)" if model_1 else "")
            )
        elif (
            p.key == rules.LIFE_SCORES
            and not model_1
            and len(set(rules.get(new, rules.LIFE_WEIGHTS) or [])) <= 1
        ):
            notices.append(
                "저장된 가중치대로 모든 항목을 같은 비중으로 계산합니다. 표 17의 가중치로 "
                "계산하려면 입력 화면에서 가중치를 적으세요"
            )
        if p.key in rules.MONEY_KEYS and not rules.unit_of(p):
            unit = rules.get(draft, "meta.currency_unit")
            notices.append(f"제안에 금액 단위가 없습니다. {unit} 기준 값이 맞는지 확인하세요")
        if not old_errors and broken:
            notices.append(f"입력 오류가 생겼습니다: {broken[0]}")
        holder = rules.applied(draft, p.key, records)
        if holder == p.id:
            # 이미 반영된 제안을 다시 수용하면 처음 수용 전 상태를 그대로 둔다
            return new, undo, [], notices
        # 앞서 수용했던 제안이면 그 자리에서 빼고 맨 뒤에 다시 잇는다
        changed = rules.relink(records, p.id, undo) if p.status == "accepted" else []
        before |= {"after": holder, "order": rules.next_order(p.key, records)}
        return new, before, changed, notices

    def _withdraw(
        self, draft: dict[str, Any], p: Proposal, records: list[dict[str, Any]]
    ) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
        """수용했던 제안을 거절할 때: 되돌린 입력, 함께 고칠 다른 제안 기록, 안내."""
        own = next(r for r in records if r["id"] == p.id)
        undo = own.get("undo")
        others = [
            r
            for r in records
            if r["id"] != p.id and r["key"] == p.key and r["status"] == "accepted"
        ]
        relinked = rules.relink(records, p.id, undo)
        current = rules.get(draft, p.key)
        holder = rules.applied(draft, p.key, records)
        if not rules.same(current, p.value) or (undo and holder is None):
            now_text = "비어 있습니다" if current is None else f"{current}입니다"
            return (
                draft,
                relinked,
                [f"입력 값은 수용한 뒤 바뀌어 그대로 두었습니다. 지금 {now_text}"],
            )
        shared = any(rules.same(r["value"], current) for r in others)
        same_value = "같은 값의 다른 제안이 수용되어 있어 입력 값은 그대로입니다"
        if shared and (holder != p.id or not undo):
            return draft, relinked, [same_value]
        if not undo:
            return (
                draft,
                relinked,
                [f"수용 전 값을 알 수 없어 입력에 {current}이(가) 남아 있습니다. 직접 고치세요"],
            )
        new = rules.take_back(draft, p.key, undo)
        back = "빈 값" if undo["before"] in (None, []) else undo["before"]
        notices = [f"입력 값을 수용 전 상태({back})로 되돌렸습니다"]
        if shared and rules.same(undo["before"], current):
            notices = [same_value]
        old_errors = validation_errors(draft)[1]
        broken = [e for e in validation_errors(new)[1] if e not in old_errors]
        if not old_errors and broken:
            notices.append(f"다시 채울 항목: {broken[0]}")
        return new, relinked, notices

    def proposal_notes(self, user: User, pid: str) -> dict[str, list[str]]:
        """제안 id → 목록에 함께 보일 안내 (지금 방식에서 쓰이지 않음, 단위 다름)."""
        with self.db.session() as s:
            draft = self._row(s, user, pid).input_draft or {}
            items = [Proposal.model_validate(d) for d in self._records(s, pid, "proposal")]
        return {p.id: notes for p in items if (notes := rules.notes(draft, p))}

    def _sync_meta(self, row: ProjectRow) -> None:
        """입력의 평가명·평가기준일을 프로젝트에도 반영한다 (목록·검색·화면 머리말)."""
        meta = (row.input_draft or {}).get("meta")
        if not isinstance(meta, dict):
            return
        name = meta.get("name")
        if isinstance(name, str) and name.strip():
            row.name = edition_name(name, row.revision or 1)
        with suppress(ValueError):  # 형식 오류는 입력 검증이 알린다
            row.valuation_date = date.fromisoformat(str(meta.get("valuation_date")))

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
            self._sync_meta(row)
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
                    "unit": (result.get("meta") or {}).get("currency_unit") or "",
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
            self._sync_meta(row)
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
            self._sync_meta(row)  # 예전에 입력만 고친 평가도 이때 맞춘다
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
                "기술가치 " + format_money(evaluation.result.tech_value, inp.meta.currency_unit),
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
