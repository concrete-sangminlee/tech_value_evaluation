"""보고서 초안·QA, 평가 기본사항, 문장 편집, 검토·승인·반려."""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import Mapping
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from tve_engine import ValuationInput
from tve_engine.models import ValuationResult

from ..approval import ApprovalLine, ApprovalPolicy, SignOff, check_line
from ..auth import AuthorizationError, Role, User, require
from ..engagement import Assessor, Engagement
from ..evidence.models import Evidence
from ..graph import GraphLockedError, NodeStatus
from ..quality import ItemResult, QualityReview, parse_checklist, problems_for_pass
from ..reports import (
    ReportDraft,
    ReportSpec,
    Sentence,
    build_report,
    check_report,
)
from ..reports.builder import apply_engagement, refresh_evidence_table
from ..reports.models import RemovedSentence, strip_control
from ..reports.qa import QaReport, Severity
from ..storage import (
    ProjectRow,
    ReportRow,
    UserRow,
    ValuationRow,
    now,
)
from ._common import (
    AUTHOR_ACTIONS,
    GATE_NODES,
    MAX_SENTENCE_HISTORY,
    REPORT_SPECS,
    NotFoundError,
    StateError,
    _carry_over,
    _clean_text,
    _must,
    _report_sha,
    _utc,
    log,
)
from ._report_drafts import (
    Base,
    DraftChangedError,
    ReportView,
    _check_evidence_table,
    _load_draft,
    _qa_note,
    _retry,
    _stored_qa,
)
from .valuation import ValuationLayer


class ApprovalView(BaseModel):
    """프로젝트 화면의 결재선 칸 (M4)."""

    line: ApprovalLine
    policy: ApprovalPolicy
    signoffs: list[SignOff]
    needed: int
    complete: bool
    can_edit: bool
    may_review: bool
    may_approve: bool
    signed: bool
    reviewer_options: list[tuple[str, str]]
    approver_options: list[tuple[str, str]]


MAX_RETURN_COMMENT = 2000  # 점검표 보완 의견은 따로 붙는다 (자르지 않는다)


class ReportsLayer(ValuationLayer):
    def _spec(self, purpose: str) -> ReportSpec:
        return ReportSpec.builtin(REPORT_SPECS.get(purpose, "ip_collateral"))

    def build_report(self, user: User, pid: str) -> tuple[ReportDraft, QaReport]:
        require(user, Role.EVALUATOR)
        latest = self.latest_valuation(user, pid)
        with self.db.session() as s:
            row = self._row(s, user, pid, write=True)
            graph = self._graph(row)
            purpose = row.purpose
        if graph.locked:
            raise StateError("발행된 보고서는 바꿀 수 없습니다")
        if latest is None or graph.status("valuation") != NodeStatus.DONE:
            raise StateError("가치 산정을 먼저 실행하세요")
        vid, inp, result = latest
        spec = self._spec(purpose)
        # 모델이 문장을 쓰는 몇 분 동안 DB를 잡지 않는다. 그사이 바뀐 것은 저장할 때 다시 본다
        fresh = build_report(
            spec,
            inp,
            result,
            findings=self.findings(user, pid),
            evidence=self.evidence(user, pid).values(),
            gateway=self.gateway,
            project_id=pid,
            report_id=f"rpt_{secrets.token_hex(4)}",
        )
        for _ in range(5):
            saved = self._save_new_report(user, pid, vid, inp, result, spec, fresh)
            if saved is not None:
                return saved
        raise StateError("다른 평가자가 보고서를 고치고 있어 저장하지 못했습니다. 다시 만드세요")

    def _save_new_report(
        self,
        user: User,
        pid: str,
        vid: int,
        inp: ValuationInput,
        result: ValuationResult,
        spec: ReportSpec,
        fresh: ReportDraft,
    ) -> tuple[ReportDraft, QaReport] | None:
        """지금 초안의 평가자 문장을 이어 붙여 새 초안으로 저장한다.

        이어 붙이는 사이 누가 초안을 고쳤으면 None (다시 이어 붙인다).
        """
        with self.db.session() as s:
            prev = self._report_row(s, pid)
            before = (prev.id, prev.draft) if prev is not None else None
            same_valuation = prev is not None and prev.valuation_id == vid
        draft = fresh.model_copy(deep=True)
        if before is not None:
            draft = _carry_over(_load_draft(before[1]), draft, keep_approvals=same_valuation)
        self._sync_evidence(pid, draft)
        self._apply_engagement(draft, pid, spec, inp, result)
        qa = self._check(draft, pid, spec, inp, result)
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid, write=True)
            s.refresh(row, with_for_update=True)
            newest = s.scalars(
                select(ValuationRow.id)
                .where(ValuationRow.project_id == pid)
                .order_by(ValuationRow.id.desc())
            ).first()
            if newest != vid or self._graph(row).status("valuation") != NodeStatus.DONE:
                raise StateError(
                    "초안을 만드는 동안 평가 입력이나 산정 결과가 바뀌었습니다. 가치 산정을 "
                    "확인한 뒤 초안을 다시 만드세요"
                )
            prev = self._report_row(s, pid)
            if ((prev.id, prev.draft) if prev is not None else None) != before:
                return None
            self._graph_update(s, row, "report", NodeStatus.DONE, user)
            self._mark_qa(s, row, user, qa)
            s.add(
                ReportRow(
                    project_id=pid,
                    valuation_id=vid,
                    draft=draft.model_dump(mode="json"),
                    qa=qa.model_dump(mode="json"),
                )
            )
        return draft, qa

    def _mark_qa(self, s: Any, row: ProjectRow, user: User, qa: QaReport) -> None:
        self._graph_update(
            s,
            row,
            "qa",
            NodeStatus.DONE if qa.passed else NodeStatus.FAILED,
            user,
            _qa_note(qa),
        )

    @staticmethod
    def _report_row(s: Any, pid: str) -> ReportRow | None:
        row: ReportRow | None = s.scalars(
            select(ReportRow).where(ReportRow.project_id == pid).order_by(ReportRow.id.desc())
        ).first()
        return row

    def _sync_evidence(self, pid: str, draft: ReportDraft) -> bool:
        """본문이 인용한 근거를 빠짐없이 싣고 근거 목록 표를 본문과 맞춘다. 바뀌었는지 돌려준다.

        초안에 없는 근거는 자료함 기록에서, 거기서도 지워졌으면 이전 초안에서 찾는다.
        """
        missing = {e for _, x in draft.sentences() for e in x.evidence_ids} - set(draft.evidence)
        found: dict[str, Evidence] = {}
        if missing:
            with self.db.session() as s:
                older = s.scalars(
                    select(ReportRow.draft)
                    .where(ReportRow.project_id == pid)
                    .order_by(ReportRow.id)
                )
                stored = {k: v for d in older for k, v in (d.get("evidence") or {}).items()}
                stored |= {d["id"]: d for d in self._records(s, pid, "evidence")}
            found = {e: Evidence.model_validate(stored[e]) for e in missing if e in stored}
            draft.evidence.update(found)
        return refresh_evidence_table(draft) or bool(found)

    def latest_report(self, user: User, pid: str) -> tuple[int, ReportDraft, QaReport] | None:
        with self.db.session() as s:
            self._row(s, user, pid)
            r = self._report_row(s, pid)
            if r is None:
                return None
            draft = _load_draft(r.draft)
            return r.id, draft, _stored_qa(draft, r.qa)

    def report_view(self, user: User, pid: str) -> ReportView:
        """최신 보고서와 그 보고서를 만든 산정. 화면과 파일은 이 산정으로 숫자를 채운다."""
        with self.db.session() as s:
            row = self._row(s, user, pid)
            r = self._report_row(s, pid)
            if r is None:
                raise StateError("보고서 초안이 없습니다")
            v = _must(s.get(ValuationRow, r.valuation_id), "가치 산정")
            newest = s.scalars(
                select(ValuationRow.id)
                .where(ValuationRow.project_id == pid)
                .order_by(ValuationRow.id.desc())
            ).first()
            graph = self._graph(row)
            draft = _load_draft(r.draft)
            view = ReportView(
                draft=draft,
                qa=_stored_qa(draft, r.qa),
                inp=ValuationInput.model_validate(v.input),
                result=ValuationResult.model_validate(v.result),
                valued_at=_utc(v.created_at),
                outdated=not graph.locked
                and (newest != v.id or graph.status("report") == NodeStatus.STALE),
            )
        if view.outdated:
            # 저장된 QA는 바뀌기 전 산정으로 한 검사다: 지금 산정으로 다시 본다
            latest = self.latest_valuation(user, pid)
            assert latest is not None
            _, inp, result = latest
            view.qa = self._check(view.draft, pid, self._spec(inp.meta.purpose.value), inp, result)
        return view

    def engagement(self, user: User, pid: str) -> Engagement:
        with self.db.session() as s:
            row = self._row(s, user, pid)
            return Engagement.load(row.engagement, row.purpose, self.engagement_defaults())

    def _engagement_of(self, pid: str) -> Engagement:
        with self.db.session() as s:
            row = _must(s.get(ProjectRow, pid), "프로젝트")
            return Engagement.load(row.engagement, row.purpose, self.engagement_defaults())

    def assessors(self, pid: str) -> list[Assessor]:
        """보고서 '평가자의 적격성': 작성자와 참여 평가자 (자격·경력은 각자 계정에 적는다)."""
        with self.db.session() as s:
            row = _must(s.get(ProjectRow, pid), "프로젝트")
            names = [row.created_by] + [m for m in (row.members or []) if m != row.created_by]
            out = []
            for username in names:
                u = s.scalars(select(UserRow).where(UserRow.username == username)).first()
                out.append(
                    Assessor(
                        role="평가자",
                        name=u.display_name if u is not None else username,
                        qualification=(u.qualification or "") if u is not None else "",
                    )
                )
            return out

    def _institution_line(self, on: date) -> str:
        inst = self.institution()
        if not inst.name:
            return ""
        quals = ", ".join(q.label for q in inst.active(on))
        return f"평가기관: {inst.name}" + (f" ({quals})" if quals else "")

    def _apply_engagement(
        self,
        draft: ReportDraft,
        pid: str,
        spec: ReportSpec,
        inp: ValuationInput,
        result: ValuationResult,
    ) -> bool:
        return apply_engagement(
            draft,
            spec,
            inp,
            result,
            self._engagement_of(pid),
            self.assessors(pid),
            self._institution_line(inp.meta.valuation_date),
        )

    def _check(
        self,
        draft: ReportDraft,
        pid: str,
        spec: ReportSpec,
        inp: ValuationInput,
        result: ValuationResult,
        *,
        for_issue: bool = False,
    ) -> QaReport:
        qa = check_report(
            draft,
            spec,
            inp,
            result,
            for_issue=for_issue,
            extra_meta=self.report_meta(inp),
            engagement=self._engagement_of(pid),
            assessors=self.assessors(pid),
        )
        _check_evidence_table(draft, qa)
        return qa

    # ---- 평가자 적격성 표: 참여자·자격이 바뀌면 발행 전 초안에 바로 반영한다 ----

    def set_member(self, user: User, pid: str, username: str, add: bool) -> list[str]:
        return self.change_member(user, pid, username, add)[0]

    def change_member(
        self, user: User, pid: str, username: str, add: bool
    ) -> tuple[list[str], bool]:
        """참여자를 넣거나 뺀다. (참여자, 보고서 초안도 바뀌었는지)를 돌려준다."""
        members = self._set_member(user, pid, username, add)
        return members, self._refresh_assessors(user, pid)

    def set_qualification(self, user: User, text: str, username: str | None = None) -> int:
        """자격·경력을 저장하고, 함께 바뀐 발행 전 보고서 초안의 수를 돌려준다."""
        self._set_qualification(user, text, username)
        changed = 0
        target = username or user.username
        with self.db.session() as s:
            rows = s.execute(select(ProjectRow.id, ProjectRow.created_by, ProjectRow.members))
            pids = [pid for pid, author, members in rows if target in (author, *(members or []))]
        for pid in pids:
            try:
                changed += self._refresh_assessors(user, pid)
            except (StateError, GraphLockedError):
                # 그사이 발행됐거나 다른 사람이 계속 고치고 있다: 발행할 때 다시 확인한다
                log.info("assessor table not refreshed", extra={"project": pid})
        return changed

    def _refresh_assessors(self, user: User, pid: str) -> bool:
        """초안의 적격성 표를 지금 참여자·자격으로 바꾼다. 바뀌면 검토·승인을 다시 받는다."""
        return _retry(lambda: self._refresh_assessors_once(user, pid))

    def _refresh_assessors_once(self, user: User, pid: str) -> bool:
        with self.db.session() as s:
            row = _must(s.get(ProjectRow, pid), "프로젝트")
            rep = self._report_row(s, pid)
            if rep is None or self._graph(row).locked:
                return False
            valuation = _must(s.get(ValuationRow, rep.valuation_id), "가치 산정")
            base, draft = (rep.id, rep.draft), _load_draft(rep.draft)
        inp = ValuationInput.model_validate(valuation.input)
        result = ValuationResult.model_validate(valuation.result)
        if not self._apply_engagement(draft, pid, self._spec(inp.meta.purpose.value), inp, result):
            return False
        # 자격을 적은 본인이나 관리자를 보고서 작성자로 세지 않게 단계 기록에 이름을 넣지 않는다
        self._save_report(user, pid, base, draft, as_author=False)
        self.audit.append(user.actor, "report.assessors", pid, {"report_id": draft.id})
        return True

    def save_engagement(self, user: User, pid: str, data: dict[str, Any]) -> Engagement:
        """평가 기본사항을 저장한다. 보고서 초안이 있으면 일반사항 표·제한조건에 바로 반영하고,
        검토·승인은 다시 받는다 (보고서 내용이 바뀌므로)."""
        require(user, Role.EVALUATOR)
        try:
            engagement = Engagement.model_validate(data)
        except ValidationError as exc:
            raise ValueError(
                "평가 기본사항: "
                + "; ".join(str(e["msg"]).removeprefix("Value error, ") for e in exc.errors())
            ) from None
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid, write=True)
            if self._graph(row).locked:
                raise StateError("발행된 평가는 바꿀 수 없습니다")
            before = Engagement.load(row.engagement, row.purpose, self.engagement_defaults())
            changed = [
                k for k in Engagement.model_fields if getattr(before, k) != getattr(engagement, k)
            ]
            row.engagement = engagement.model_dump(mode="json")
        if not changed:
            return engagement
        # 의뢰자명 등은 기밀일 수 있어 감사 기록에는 바뀐 항목 이름만 남긴다
        self.audit.append(user.actor, "project.engagement", pid, {"changed": changed})
        _retry(lambda: self._refresh_engagement(user, pid))
        return engagement

    def _refresh_engagement(self, user: User, pid: str) -> None:
        latest = self.latest_valuation(user, pid)
        if latest is None or self.latest_report(user, pid) is None:
            return
        base, draft, _ = self._open_draft(user, pid)
        _, inp, result = latest
        if self._apply_engagement(draft, pid, self._spec(inp.meta.purpose.value), inp, result):
            self._save_report(user, pid, base, draft)

    def _save_report(
        self,
        user: User,
        pid: str,
        base: Base,
        draft: ReportDraft,
        *,
        as_author: bool = True,
    ) -> QaReport:
        """고친 초안을 저장한다. 읽은 뒤 저장된 초안이 달라졌으면 덮어쓰지 않고 거절한다."""
        self._sync_evidence(pid, draft)
        latest = self.latest_valuation(user, pid)
        assert latest is not None
        _, inp, result = latest
        with self.db.session() as s:
            purpose = self._row(s, user, pid, write=as_author).purpose
        qa = self._check(draft, pid, self._spec(purpose), inp, result)
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid, write=as_author)
            s.refresh(row, with_for_update=True)
            rep = self._report_row(s, pid)
            if rep is None or rep.id != base[0]:
                raise DraftChangedError(
                    "그사이 보고서 초안이 새로 만들어졌습니다. 보고서 화면을 다시 열어 고치세요"
                )
            if rep.draft != base[1]:
                raise DraftChangedError(
                    "그사이 다른 사람이 이 보고서를 고쳐 저장하지 않았습니다. 보고서 화면을 다시 "
                    "열어 확인하고 고치세요"
                )
            graph = self._graph(row)
            if graph.locked:
                raise GraphLockedError("발행된 보고서는 바꿀 수 없습니다")
            # 산정이 바뀌어 초안을 다시 만들어야 하면 QA 단계는 '다시 실행 필요'로 둔다
            if graph.ready("qa"):
                if as_author:
                    self._mark_qa(s, row, user, qa)
                else:
                    status = NodeStatus.DONE if qa.passed else NodeStatus.FAILED
                    graph.mark("qa", status, note=_qa_note(qa))
                    if status == NodeStatus.FAILED:
                        graph.invalidate_downstream("qa")
                    row.graph = graph.dump()
            rep.draft = draft.model_dump(mode="json")
            rep.qa = qa.model_dump(mode="json")
        return qa

    def edit_sentence(
        self,
        user: User,
        pid: str,
        sentence_id: str,
        text: str,
        evidence_ids: list[str] | None = None,
    ) -> QaReport:
        """문장을 고친다. evidence_ids를 주면 근거도 그 목록으로 바꾼다 (None이면 그대로)."""
        require(user, Role.EVALUATOR)
        text = _clean_text(text)
        base, draft, qa = self._open_draft(user, pid)
        stored = self.evidence(user, pid) if evidence_ids is not None else {}
        repaired = self._sync_evidence(pid, draft)
        for section, sentence in draft.sentences():
            if sentence.id == sentence_id:
                self._check_section(user, pid, section.id, section.title)
                now_cited = sentence.evidence_ids
                # 자료를 지워 목록에 없는 근거도 이 문장이 이미 인용했다면 그대로 둘 수 있다
                kept = {e: draft.evidence[e] for e in now_cited if e in draft.evidence}
                known = {**kept, **stored}
                cited = now_cited
                if evidence_ids is not None:
                    # 고르지 않은 것만 빼고 순서는 유지한다 (순서만 바뀌면 수정이 아니다)
                    chosen = [e for e in evidence_ids if e in known]
                    cited = [e for e in now_cited if e in chosen]
                    cited += [e for e in dict.fromkeys(chosen) if e not in cited]
                if (
                    sentence.origin == "evaluator"
                    and text == sentence.text
                    and cited == now_cited
                    and not sentence.clause
                ):
                    # 바뀐 것이 없으면 섹션 승인을 풀지 않는다
                    return self._save_report(user, pid, base, draft) if repaired else qa
                if evidence_ids is not None and not sentence.clause:
                    for e in cited:
                        draft.evidence[e] = known[e]
                    if cited != sentence.evidence_ids:
                        sentence.evidence_ids = cited
                        section.approved = False
                if sentence.clause:
                    raise StateError("필수 문구는 수정할 수 없습니다")
                before = sentence.text
                if before != text:
                    sentence.previous = [*sentence.previous, before][-MAX_SENTENCE_HISTORY:]
                if sentence.first_origin is None:
                    sentence.first_origin = sentence.source
                sentence.text = text
                sentence.origin = "evaluator"
                sentence.by = user.username
                section.approved = False
                break
        else:
            raise NotFoundError(f"문장을 찾을 수 없습니다: {sentence_id}")
        qa = self._save_report(user, pid, base, draft)
        self.audit.append(
            user.actor,
            "report.edit",
            pid,
            {
                "sentence_id": sentence_id,
                "before_sha256": hashlib.sha256(before.encode()).hexdigest(),
                "after_sha256": hashlib.sha256(text.encode()).hexdigest(),
            },
        )
        return qa

    def add_sentence(
        self,
        user: User,
        pid: str,
        section_id: str,
        text: str,
        evidence_ids: list[str] | None = None,
    ) -> QaReport:
        require(user, Role.EVALUATOR)
        text = _clean_text(text)
        base, draft, _ = self._open_draft(user, pid)
        section = draft.section(section_id)
        self._check_section(user, pid, section.id, section.title)
        known = self.evidence(user, pid)
        cited = [e for e in (evidence_ids or []) if e in known]
        for e in cited:
            draft.evidence[e] = known[e]
        section.sentences.append(
            Sentence(
                id=f"e{secrets.token_hex(3)}",
                text=text,
                evidence_ids=cited,
                origin="evaluator",
                by=user.username,
            )
        )
        section.approved = False
        qa = self._save_report(user, pid, base, draft)
        self.audit.append(user.actor, "report.add_sentence", pid, {"section": section_id})
        return qa

    def remove_sentence(self, user: User, pid: str, sentence_id: str) -> QaReport:
        """초안 문장을 지운다. 보고서에는 빠지고 지운 기록(``draft.removed``)에 남는다."""
        require(user, Role.EVALUATOR)
        base, draft, _ = self._open_draft(user, pid)
        for section in draft.sections:
            for sentence in section.sentences:
                if sentence.id != sentence_id:
                    continue
                if sentence.clause or sentence.origin == "template":
                    raise StateError("필수 문구·양식 문구는 지울 수 없습니다")
                self._check_section(user, pid, section.id, section.title)
                section.sentences.remove(sentence)
                section.approved = False
                draft.removed.append(
                    RemovedSentence(
                        id=sentence.id,
                        section_id=section.id,
                        text=sentence.text,
                        source=sentence.source,
                        edited=bool(sentence.previous),
                        by=user.username,
                        at=now(),
                    )
                )
                qa = self._save_report(user, pid, base, draft)
                self.audit.append(
                    user.actor,
                    "report.remove_sentence",
                    pid,
                    {
                        "sentence_id": sentence_id,
                        "section": section.id,
                        "source": sentence.source,
                        "text_sha256": hashlib.sha256(sentence.text.encode()).hexdigest(),
                    },
                )
                return qa
        raise NotFoundError(f"문장을 찾을 수 없습니다: {sentence_id}")

    def approve_section(self, user: User, pid: str, section_id: str) -> QaReport:
        require(user, Role.EVALUATOR)
        base, draft, _ = self._open_draft(user, pid)
        section = draft.section(section_id)
        self._check_section(user, pid, section.id, section.title)
        section.approved = True
        qa = self._save_report(user, pid, base, draft)
        self.audit.append(user.actor, "report.approve_section", pid, {"section": section_id})
        return qa

    # ---- L1 섹션 담당 ----

    def section_owners(self, user: User, pid: str) -> dict[str, str]:
        with self.db.session() as s:
            return dict(self._row(s, user, pid).section_owners or {})

    def report_sections(self, purpose: str) -> list[tuple[str, str]]:
        """보고서 양식의 섹션 (id, 제목). 초안이 없어도 담당을 미리 정할 수 있게."""
        return [(sec.id, sec.title) for sec in self._spec(purpose).sections]

    def assign_section(self, user: User, pid: str, section_id: str, owner: str | None) -> None:
        """보고서 섹션 담당 평가자를 정한다 (책임 평가자=작성자 또는 관리자). None이면 해제."""
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid)
            if user.username != row.created_by and not user.has(Role.ADMIN):
                raise AuthorizationError(
                    "책임 평가자(작성자)나 관리자만 섹션 담당을 정할 수 있습니다"
                )
            if self._graph(row).locked:
                raise StateError("발행된 평가는 바꿀 수 없습니다")
            titles = dict(self.report_sections(row.purpose))
            if section_id not in titles:
                raise NotFoundError(f"보고서 섹션을 찾을 수 없습니다: {section_id}")
            if owner is not None and owner not in (row.members or []):
                raise ValueError("참여 평가자에게만 섹션을 맡길 수 있습니다")
            owners = dict(row.section_owners or {})
            before = owners.get(section_id)
            if owner is None:
                owners.pop(section_id, None)
            else:
                owners[section_id] = owner
            row.section_owners = owners
        if before != owner:
            self.audit.append(
                user.actor, "report.assign", pid, {"section": section_id, "owner": owner}
            )

    def _check_section(self, user: User, pid: str, section_id: str, title: str) -> None:
        """담당이 정해진 섹션은 담당자와 책임 평가자(작성자)만 고친다. 감사 기록보다 먼저."""
        with self.db.session() as s:
            row = self._row(s, user, pid, write=True)
            owner = (row.section_owners or {}).get(section_id)
            if owner and user.username not in (owner, row.created_by):
                raise AuthorizationError(f"'{title}' 섹션은 {owner} 평가자 담당입니다")

    # ---- M1 결재선 ----

    def _line(self, row: ProjectRow) -> ApprovalLine:
        return ApprovalLine.model_validate(row.approval_line or {})

    def approval_line(self, user: User, pid: str) -> ApprovalLine:
        with self.db.session() as s:
            return self._line(self._row(s, user, pid))

    def approval_view(self, user: User, pid: str) -> ApprovalView:
        """프로젝트 화면의 결재선 칸: 지정, 지금 보고서에 대한 검토 서명, 이 사용자의 권한."""
        policy = self.approval_policy()
        rep = self.latest_report(user, pid)
        sha = _report_sha(rep[1]) if rep else None
        with self.db.session() as s:
            row = self._row(s, user, pid)
            line, graph = self._line(row), self._graph(row)
            can_edit = (user.username == row.created_by or user.has(Role.ADMIN)) and not (
                graph.locked
            )
        return ApprovalView(
            line=line,
            policy=policy,
            signoffs=line.valid_signoffs(sha),
            needed=policy.reviews_required,
            complete=bool(line.reviewers and line.approver),
            can_edit=can_edit,
            may_review=user.has(Role.REVIEWER) and line.may_review(user.username),
            may_approve=user.has(Role.APPROVER) and line.may_approve(user.username),
            signed=line.signed(user.username, sha),
            reviewer_options=self.users_with_role(Role.REVIEWER),
            approver_options=self.users_with_role(Role.APPROVER),
        )

    def set_approval_line(
        self, user: User, pid: str, reviewers: list[str], approver: str | None
    ) -> ApprovalLine:
        """결재선을 정한다 (책임 평가자=작성자 또는 관리자). 둘 다 비우면 지정을 푼다.

        검토가 끝난 뒤에는 승인자만, 최종 승인 뒤에는 아무것도 바꿀 수 없다 (반려 후 바꾼다).
        """
        reviewers = [r.strip() for r in reviewers if r and r.strip()]
        approver = (approver or "").strip() or None
        policy = self.approval_policy()
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid)
            if user.username != row.created_by and not user.has(Role.ADMIN):
                raise AuthorizationError("책임 평가자(작성자)나 관리자만 결재선을 정할 수 있습니다")
            graph = self._graph(row)
            if graph.locked:
                raise StateError("발행된 평가는 바꿀 수 없습니다")
            line = self._line(row)
            if graph.status("approval") == NodeStatus.CONFIRMED:
                raise StateError("최종 승인 뒤에는 결재선을 바꿀 수 없습니다. 반려 후 바꾸세요")
            if graph.status("review") == NodeStatus.CONFIRMED and reviewers != line.reviewers:
                raise StateError("검토가 끝난 뒤에는 검토자를 바꿀 수 없습니다. 반려 후 바꾸세요")
            users = {u.username: u for u in s.scalars(select(UserRow))}
            for name, role in [*((r, Role.REVIEWER) for r in reviewers), (approver, Role.APPROVER)]:
                if name is None:
                    continue
                target = users.get(name)
                if target is None or not target.active:
                    raise NotFoundError(f"사용자를 찾을 수 없습니다: {name}")
                if role.value not in (target.roles or []):
                    raise ValueError(f"{name}: {role.label} 역할이 없습니다")
            problems = check_line(policy, reviewers, approver, authors=self._authors(row))
            if problems:
                raise ValueError("; ".join(problems))
            changed = (reviewers, approver) != (line.reviewers, line.approver)
            line.reviewers, line.approver = reviewers, approver
            if changed:
                line.set_by, line.set_at = user.username, now()
            row.approval_line = line.model_dump(mode="json")
        if changed:
            self.audit.append(
                user.actor, "approval.line", pid, {"reviewers": reviewers, "approver": approver}
            )
        return line

    def _check_line(self, row: ProjectRow, user: User, step: str) -> None:
        """결재선이 지정됐으면 지정된 사람만 결재한다. 기관 정책이 지정을 요구하면 먼저 지정."""
        line = self._line(row)
        policy = self.approval_policy()
        if policy.line_required and not (line.reviewers and line.approver):
            raise StateError("기관 결재 정책상 결재선(검토자·승인자)을 먼저 지정해야 합니다")
        if step == "review":
            if not line.may_review(user.username):
                raise AuthorizationError(
                    "결재선에 지정된 검토자가 아닙니다 (지정: " + ", ".join(line.reviewers) + ")"
                )
            if line.reviewers and len(line.reviewers) < policy.reviews_required:
                raise StateError(
                    f"결재선 검토자가 기관 결재 정책({policy.reviews_required}명)보다 적습니다. "
                    "결재선을 다시 지정하세요"
                )
        elif not line.may_approve(user.username):
            raise AuthorizationError(f"결재선에 지정된 승인자가 아닙니다 (지정: {line.approver})")

    def _require_report(self, user: User, pid: str) -> tuple[int, ReportDraft, QaReport]:
        rep = self.latest_report(user, pid)
        if rep is None:
            raise StateError("보고서 초안이 없습니다")
        with self.db.session() as s:
            if self._graph(self._row(s, user, pid)).locked:
                raise StateError("발행된 보고서는 바꿀 수 없습니다")
        return rep

    def _open_draft(self, user: User, pid: str) -> tuple[Base, ReportDraft, QaReport]:
        """고칠 초안. 편집 권한(참여자)을 먼저 확인하고, 저장할 때 견줄 원래 내용도 돌려준다."""
        with self.db.session() as s:
            row = self._row(s, user, pid, write=True)
            rep = self._report_row(s, pid)
            if rep is None:
                raise StateError("보고서 초안이 없습니다")
            if self._graph(row).locked:
                raise StateError("발행된 보고서는 바꿀 수 없습니다")
            draft = _load_draft(rep.draft)
            return (rep.id, rep.draft), draft, _stored_qa(draft, rep.qa)

    def _authors(self, row: ProjectRow) -> set[str]:
        """이 평가를 작성·수정한 사람: 작성자, 참여자, 평가자 단계를 진행했거나 자료·입력·
        보고서를 고친 기록이 있는 사람 (나중에 참여자에서 빠진 사람 포함)."""
        names = {row.created_by, *(row.members or [])}
        graph = self._graph(row)
        for spec in graph.specs.values():
            st = graph.state.get(spec.id)
            if st is not None and st.by and not spec.gate and spec.id != "issued":
                names.add(st.by)
        for e in self.audit.query(row.id):
            if not e.actor.startswith("user:"):
                continue
            node = e.data.get("node") if isinstance(e.data, dict) else None
            edit = e.action in AUTHOR_ACTIONS or (
                e.action == "graph.update" and node not in GATE_NODES
            )
            if edit:
                names.add(e.actor.removeprefix("user:"))
        return names

    def _check_duties(self, row: ProjectRow, user: User, step: str) -> None:
        """직무 분리: 작성·수정한 사람은 검토·승인·발행할 수 없고, 검토한 사람은 승인할 수
        없다. 발행은 승인자 본인 또는 작성·검토에 관여하지 않은 다른 승인자가 한다."""
        if user.username in self._authors(row):
            raise AuthorizationError(
                "이 평가를 작성·수정한 사람은 검토·승인·발행할 수 없습니다 (직무 분리)"
            )
        graph = self._graph(row)
        review = graph.state.get("review")
        # 반려로 PENDING이 된 기록의 by는 반려한 사람이다: 통과한 검토만 본다
        passed = review is not None and review.status == NodeStatus.CONFIRMED
        reviewers = {so.by for so in self._line(row).signoffs}
        if passed and review is not None and review.by:
            reviewers.add(review.by)
        if step in ("approval", "issued") and user.username in reviewers:
            raise AuthorizationError("검토한 사람은 승인·발행할 수 없습니다 (직무 분리)")

    def pass_gate(
        self,
        user: User,
        pid: str,
        gate: Literal["review", "approval"],
        checklist: Mapping[str, Any] | None = None,
    ) -> tuple[int, int]:
        """검토·최종 승인. 검토는 내부 품질관리 점검표(실무가이드 <표 8>)를 모두 적합 또는
        해당 없음으로 채워야 통과한다. 승인은 검토한 그 보고서 내용일 때만 된다.

        기관 결재 정책이 검토자 여러 명을 요구하면(M3) 검토 승인은 서명으로 쌓이고, 같은 보고서
        내용에 정책 인원만큼 서명이 모여야 검토 단계가 통과된다. (서명 수, 필요 수)를 돌려준다.
        """
        role = Role.REVIEWER if gate == "review" else Role.APPROVER
        require(user, role)
        rep = self._require_report(user, pid)
        _, draft, _ = rep
        latest = self.latest_valuation(user, pid)
        assert latest is not None
        with self.db.session() as s:
            row = self._row(s, user, pid)
            self._check_duties(row, user, gate)
            self._check_line(row, user, gate)
            purpose = row.purpose
            stored = row.quality_review
        items: dict[str, ItemResult] = {}
        current = self.quality_checklist()
        if gate == "review":
            if checklist is None:
                raise StateError("내부 품질관리 점검표를 작성해야 검토를 통과시킬 수 있습니다")
            items = parse_checklist(checklist, current)
            problems = problems_for_pass(items, current)
            if problems:
                raise StateError("품질관리 점검표: " + "; ".join(problems))
        else:
            review = QualityReview.model_validate(stored) if stored else None
            if review is None or review.outcome != "passed":
                raise StateError("검토자의 품질관리 점검표가 없습니다. 검토를 먼저 받으세요")
            if review.report_sha256 != _report_sha(draft):
                raise StateError("검토 뒤 보고서가 바뀌었습니다. 다시 검토를 받으세요")
        qa = self._check(
            draft, pid, self._spec(purpose), latest[1], latest[2], for_issue=gate == "approval"
        )
        if not qa.passed:
            raise StateError(
                f"QA 오류 {len(qa.errors)}건이 남아 있습니다: "
                + "; ".join(i.message for i in qa.errors[:5])
            )
        sha = _report_sha(draft)
        needed = self.approval_policy().reviews_required if gate == "review" else 1
        signed = 1
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid)
            graph = self._graph(row)
            if gate == "review" and graph.status("approval") == NodeStatus.CONFIRMED:
                # 다시 검토하면 최종 승인이 조용히 풀리므로 막는다: 반려 후 다시 진행한다
                raise StateError("이미 최종 승인된 보고서입니다. 바꿀 것이 있으면 반려하세요")
            if gate == "review":
                # 같은 사람이 다시 검토하면 점검표를 고쳐 적는 것이다 (서명은 사람마다 하나로 센다)
                line = self._line(row)
                line.signoffs = [so for so in line.signoffs if so.by != user.username]
                review = QualityReview(
                    items=items,
                    by=user.username,
                    at=now(),
                    report_sha256=sha,
                    outcome="passed",
                    checklist=current,
                )
                row.quality_review = review.model_dump(mode="json")
                signoff = SignOff(
                    by=user.username, at=review.at, report_sha256=sha, counts=review.counts()
                )
                line.signoffs.append(signoff)
                row.approval_line = line.model_dump(mode="json")
                signed = len(line.valid_signoffs(sha))
            if signed >= needed:
                note = f"검토 {signed}/{needed}" if gate == "review" and needed > 1 else None
                self._graph_update(s, row, gate, NodeStatus.CONFIRMED, user, note)
        if gate == "review" and review is not None:
            self.audit.append(
                user.actor,
                "quality.review",
                pid,
                {"outcome": "passed", "counts": review.counts(), "report_id": draft.id},
            )
            if needed > 1:
                self.audit.append(
                    user.actor, "review.signoff", pid, {"signed": signed, "needed": needed}
                )
        return signed, needed

    def quality_review(self, user: User, pid: str) -> QualityReview | None:
        with self.db.session() as s:
            stored = self._row(s, user, pid).quality_review
        return QualityReview.model_validate(stored) if stored else None

    def return_to_evaluator(
        self,
        user: User,
        pid: str,
        comment: str,
        checklist: Mapping[str, Any] | None = None,
    ) -> None:
        """검토자·승인자가 의견과 함께 평가자에게 되돌린다. 검토·승인 단계는 다시 해야 한다.

        검토자가 점검표를 함께 보내면(일부만 적어도 된다) 보완 항목과 의견을 반려 사유에 붙인다.
        """
        if not (user.has(Role.REVIEWER) or user.has(Role.APPROVER)):
            raise AuthorizationError("검토자·승인자만 반려할 수 있습니다")
        text = strip_control(comment).strip()
        if len(text) > MAX_RETURN_COMMENT:
            raise ValueError(f"반려 사유는 {MAX_RETURN_COMMENT}자 이하로 적으세요")
        review: QualityReview | None = None
        if checklist is not None:
            current = self.quality_checklist()
            items = parse_checklist(checklist, current)
            rep = self._require_report(user, pid)
            review = QualityReview(
                items=items,
                by=user.username,
                at=now(),
                report_sha256=_report_sha(rep[1]),
                outcome="returned",
                checklist=current,
            )
            blank = [i.id for i, note in review.fixes() if not note]
            if blank:
                raise ValueError(f"보완 항목에는 의견을 적으세요: {', '.join(blank)}")
            fixes = "; ".join(f"[{i.id}] {note}" for i, note in review.fixes())
            if fixes:
                text = f"{text} (품질관리 보완: {fixes})" if text else f"품질관리 보완: {fixes}"
        if not text:
            raise ValueError("반려 사유를 적으세요")
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid)
            graph = self._graph(row)
            if graph.locked:
                raise GraphLockedError("발행된 평가는 반려할 수 없습니다. 개정판을 만드세요")
            line = self._line(row)
            if line.designated and user.username not in line.people():
                raise AuthorizationError("결재선에 지정된 검토자·승인자만 반려할 수 있습니다")
            if line.signoffs:
                line.signoffs = []  # 반려하면 검토 서명을 처음부터 다시 받는다
                row.approval_line = line.model_dump(mode="json")
            for node in ("approval", "review"):
                if graph.status(node) != NodeStatus.PENDING:
                    graph.mark(node, NodeStatus.PENDING, by=user.username, note="반려")
            row.graph = graph.dump()
            if review is not None:
                row.quality_review = review.model_dump(mode="json")
            role = "승인자" if user.has(Role.APPROVER) and not user.has(Role.REVIEWER) else "검토자"
            row.review_comments = [
                *(row.review_comments or []),
                {
                    "at": now().isoformat(),
                    "by": user.username,
                    "role": role,
                    "kind": "return",
                    "text": text,
                },
            ]
        self.audit.append(
            user.actor,
            "gate.return",
            pid,
            {"comment_sha256": hashlib.sha256(text.encode()).hexdigest()},
        )
        if review is not None:
            self.audit.append(
                user.actor,
                "quality.review",
                pid,
                {"outcome": "returned", "counts": review.counts()},
            )

    def review_comments(self, user: User, pid: str) -> list[dict[str, Any]]:
        with self.db.session() as s:
            row = self._row(s, user, pid)
            return list(row.review_comments or [])

    def qa_blockers(self, qa: QaReport) -> list[str]:
        return [i.code for i in qa.issues if i.severity == Severity.ERROR]
