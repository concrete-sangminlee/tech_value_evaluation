"""파일럿 측정: 작업 시간 기록(H2), 파일럿 지표(H3), 운영 준비 점검(H4), 과거 보고서 대조(I1),
할 일 목록(I2)."""

from __future__ import annotations

import secrets
from collections import defaultdict
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel
from sqlalchemy import func, select
from tve_engine.models import ValuationResult

from ..audit import AuditEvent
from ..auth import AuthorizationError, Role, User, require
from ..benchmark import Benchmark, Comparison, compare
from ..clock import KST
from ..evidence.models import Evidence
from ..graph import NodeStatus, ValuationGraph
from ..pilot import SECURITY_ACTIONS, PilotReport, project_metrics
from ..quality import DEFAULT_CHECKLIST
from ..reportno import DEFAULT_FORMAT as DEFAULT_REPORT_NO
from ..reportno import example as report_no_example
from ..reports import ReportDraft
from ..reports.models import strip_control
from ..storage import ProjectRow, RecordRow, ReportRow, UserRow, ValuationRow, now
from ..timelog import (
    KINDS,
    MAX_BASELINE_HOURS,
    MAX_ENTRIES,
    MAX_MINUTES,
    MAX_NOTE,
    TimeEntry,
    TimeLog,
)
from ..worklist import ProjectTodo, Step, WorkItem, last_return, steps
from ._common import NotFoundError, StateError, _report_sha, _utc
from ._report_drafts import _load_draft, _stored_qa
from .exports import ExportsLayer


class ReadinessItem(BaseModel):
    group: str
    label: str
    status: Literal["ok", "missing", "optional"]
    detail: str = ""
    link: str = ""


class MetricsLayer(ExportsLayer):
    # ---- H2 작업 시간 기록 ----

    def time_log(self, user: User, pid: str) -> TimeLog:
        with self.db.session() as s:
            row = self._row(s, user, pid)
            return TimeLog.model_validate(row.time_log or {})

    def _time_writer(self, row: ProjectRow, user: User) -> None:
        """참여자, 또는 검토·승인 역할이 작업 시간을 적는다 (감사·관리 역할만으로는 안 된다)."""
        member = user.username in (row.members or [])
        if not (member or user.has(Role.REVIEWER) or user.has(Role.APPROVER)):
            raise AuthorizationError("참여자·검토자·승인자만 작업 시간을 적을 수 있습니다")

    def add_time(
        self, user: User, pid: str, day: date, minutes: int, kind: str, note: str = ""
    ) -> TimeEntry:
        if day > now().astimezone(KST).date():
            raise ValueError("앞으로의 날짜에는 작업 시간을 적을 수 없습니다")
        if kind not in KINDS:
            raise ValueError(f"작업 종류를 고르세요: {', '.join(KINDS.values())}")
        if not 1 <= minutes <= MAX_MINUTES:
            raise ValueError("작업 시간은 1분에서 24시간 사이로 적으세요")
        note = strip_control(note).strip()
        if len(note) > MAX_NOTE:
            raise ValueError(f"메모는 {MAX_NOTE}자까지 적을 수 있습니다")
        entry = TimeEntry(
            id=f"t{secrets.token_hex(4)}",
            day=day,
            minutes=minutes,
            kind=kind,
            note=note,
            by=user.username,
            logged_at=now(),
        )
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid)
            self._time_writer(row, user)
            log = TimeLog.model_validate(row.time_log or {})
            if len(log.entries) >= MAX_ENTRIES:
                raise StateError(f"작업 시간 기록은 {MAX_ENTRIES}개까지 적을 수 있습니다")
            log.entries.append(entry)
            row.time_log = log.model_dump(mode="json")
        self.audit.append(
            user.actor,
            "time.log",
            pid,
            {"entry_id": entry.id, "minutes": minutes, "kind": kind, "day": day.isoformat()},
        )
        return entry

    def remove_time(self, user: User, pid: str, entry_id: str) -> None:
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid)
            log = TimeLog.model_validate(row.time_log or {})
            entry = next((e for e in log.entries if e.id == entry_id), None)
            if entry is None:
                raise NotFoundError(f"작업 시간 기록을 찾을 수 없습니다: {entry_id}")
            if entry.by != user.username:
                raise AuthorizationError("자기가 적은 작업 시간만 지울 수 있습니다")
            log.entries.remove(entry)
            row.time_log = log.model_dump(mode="json")
        self.audit.append(
            user.actor, "time.remove", pid, {"entry_id": entry_id, "minutes": entry.minutes}
        )

    def set_time_baseline(self, user: User, pid: str, hours: float | None) -> None:
        """기존 방식이었다면 걸렸을 시간 (참여 평가자, 시간 단위). None이면 지운다."""
        require(user, Role.EVALUATOR)
        if hours is not None and not 0 < hours <= MAX_BASELINE_HOURS:
            raise ValueError(
                f"기존 방식 예상 시간은 0보다 크고 {MAX_BASELINE_HOURS}시간 이하로 적으세요"
            )
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid, write=True)
            log = TimeLog.model_validate(row.time_log or {})
            log.baseline_minutes = round(hours * 60) if hours is not None else None
            log.baseline_by = user.username if hours is not None else None
            log.baseline_at = now() if hours is not None else None
            row.time_log = log.model_dump(mode="json")
        self.audit.append(user.actor, "time.baseline", pid, {"minutes": log.baseline_minutes})

    # ---- H3 파일럿 지표 보고서 ----

    def pilot_report(
        self,
        user: User,
        since: date | None = None,
        until: date | None = None,
        *,
        anonymous: bool = False,
        audit_format: str = "html",
    ) -> PilotReport:
        """기간 안의 프로젝트 지표와 기관 전체 보안 기록 (관리자·감사자).

        기간은 프로젝트 생성일(한국 시각)로 고른다. 보안 기록은 그 기간에 생긴 것.
        """
        if not (user.has(Role.ADMIN) or user.has(Role.AUDITOR)):
            raise AuthorizationError("관리자·감사자만 파일럿 지표를 볼 수 있습니다")
        if since and until and since > until:
            raise ValueError("시작일이 종료일보다 늦습니다")

        def in_period(at: datetime) -> bool:
            d = at.astimezone(KST).date()
            return (since is None or d >= since) and (until is None or d <= until)

        events = self.audit.query()
        by_subject: dict[str, list[AuditEvent]] = defaultdict(list)
        security = {label: 0 for label in SECURITY_ACTIONS.values()}
        for e in events:
            if e.subject:
                by_subject[e.subject].append(e)
            if e.action in SECURITY_ACTIONS and in_period(e.at):
                security[SECURITY_ACTIONS[e.action]] += 1
        projects = []
        with self.db.session() as s:
            rows = list(s.scalars(select(ProjectRow).order_by(ProjectRow.created_at)))
            runs = dict(
                s.execute(
                    select(ValuationRow.project_id, func.count()).group_by(ValuationRow.project_id)
                ).all()
            )
            for row in rows:
                if not in_period(_utc(row.created_at)):
                    continue
                rep = s.scalars(
                    select(ReportRow)
                    .where(ReportRow.project_id == row.id)
                    .order_by(ReportRow.id.desc())
                ).first()
                latest = s.scalars(
                    select(ValuationRow)
                    .where(ValuationRow.project_id == row.id)
                    .order_by(ValuationRow.id.desc())
                ).first()
                comparison = (
                    compare(
                        Benchmark.model_validate(row.benchmark),
                        ValuationResult.model_validate(latest.result) if latest else None,
                    )
                    if row.benchmark
                    else None
                )
                evidence = [
                    Evidence.model_validate(r.data)
                    for r in s.scalars(
                        select(RecordRow).where(
                            RecordRow.project_id == row.id, RecordRow.kind == "evidence"
                        )
                    )
                ]
                projects.append(
                    project_metrics(
                        project={
                            "id": row.id,
                            "name": row.name,
                            "purpose": row.purpose,
                            "revision": row.revision,
                            "created_by": row.created_by,
                            "quality_review": row.quality_review,
                        },
                        events=by_subject.get(row.id, []),
                        draft=ReportDraft.model_validate(rep.draft) if rep else None,
                        qa=rep.qa if rep else None,
                        evidence=evidence,
                        valuation_runs=int(runs.get(row.id, 0)),
                        time=TimeLog.model_validate(row.time_log or {}),
                        benchmark=comparison,
                    )
                )
        self.audit.append(
            user.actor,
            "pilot.report",
            None,
            {
                "since": since.isoformat() if since else None,
                "until": until.isoformat() if until else None,
                "format": audit_format,
                "projects": len(projects),
                "anonymous": anonymous,
            },
        )
        return PilotReport(
            since=since,
            until=until,
            generated_at=now(),
            anonymous=anonymous,
            projects=projects,
            security=security,
        )

    # ---- I1 과거 보고서 대조 ----

    def benchmark(self, user: User, pid: str) -> Benchmark | None:
        with self.db.session() as s:
            row = self._row(s, user, pid)
            return Benchmark.model_validate(row.benchmark) if row.benchmark else None

    def benchmark_comparison(self, user: User, pid: str) -> Comparison:
        """과거 보고서 수치와 최신 산정 결과의 항목별 비교."""
        latest = self.latest_valuation(user, pid)
        return compare(self.benchmark(user, pid), latest[2] if latest else None)

    def set_benchmark(
        self,
        user: User,
        pid: str,
        values: dict[str, float],
        *,
        report_no: str = "",
        issued_on: date | None = None,
        note: str = "",
    ) -> Benchmark:
        """과거 발행 보고서의 핵심 수치 (참여 평가자). 발행 뒤에도 적을 수 있다."""
        require(user, Role.EVALUATOR)
        if not values:
            raise ValueError("대조할 수치를 하나 이상 적으세요")
        bench = Benchmark(
            report_no=report_no,
            issued_on=issued_on,
            note=note,
            values=values,
            by=user.username,
            at=now(),
        )
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid, write=True)
            row.benchmark = bench.model_dump(mode="json")
        self.audit.append(
            user.actor,
            "benchmark.update",
            pid,
            {"report_no": bench.report_no, "items": sorted(values)},
        )
        return bench

    def clear_benchmark(self, user: User, pid: str) -> None:
        require(user, Role.EVALUATOR)
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid, write=True)
            row.benchmark = None
        self.audit.append(user.actor, "benchmark.clear", pid, {})

    # ---- I2 할 일 목록 ----

    def worklist(self, user: User, only: str | None = None) -> list[WorkItem]:
        """이 사용자가 지금 할 일. 직무 분리 규칙과 결재선(M1)에 걸리는 단계는 넣지 않는다."""
        items: list[WorkItem] = []
        policy = self.approval_policy()
        with self.db.session() as s:
            query = select(ProjectRow).order_by(ProjectRow.created_at.desc())
            if only is not None:
                query = query.where(ProjectRow.id == only)
            for row in list(s.scalars(query)):
                try:
                    self._row(s, user, row.id)
                except AuthorizationError:
                    continue
                graph = self._todo_graph(s, row)
                comments = list(row.review_comments or [])
                member = user.username in (row.members or [])
                line = self._line(row)
                missing_line = policy.line_required and not (line.reviewers and line.approver)
                authors: set[str] | None = None
                for step in steps(graph, comments):
                    if step.role == "evaluator":
                        if not (member and user.has(Role.EVALUATOR)):
                            continue
                    elif step.role in ("reviewer", "approver"):
                        if not user.has(Role(step.role)) or missing_line:
                            continue
                        authors = authors if authors is not None else self._authors(row)
                        if user.username in authors:
                            continue
                        if step.role == "reviewer":
                            sha = self._latest_sha(s, row.id)
                            if not line.may_review(user.username) or line.signed(
                                user.username, sha
                            ):
                                continue
                            done = len(line.valid_signoffs(sha))
                            if policy.reviews_required > 1:
                                label = f"{step.label} ({done}/{policy.reviews_required})"
                                step = step.model_copy(update={"label": label})
                        else:
                            if not line.may_approve(user.username):
                                continue
                            review = graph.state.get("review")
                            reviewed = {so.by for so in line.signoffs}
                            if review is not None and review.status == NodeStatus.CONFIRMED:
                                reviewed.add(review.by or "")
                            if user.username in reviewed:
                                continue
                    else:
                        continue
                    ret = last_return(comments)
                    note = ""
                    if step.key == "returned" and ret is not None:
                        note = str(ret.get("text") or "").splitlines()[0][:120]
                    items.append(self._work_item(row, graph, step, note))
                if member and user.has(Role.EVALUATOR):
                    pending = self._my_sections(s, row, graph, user.username)
                    if pending:
                        step = Step(
                            key="sections",
                            label=f"담당 섹션 승인 ({len(pending)})",
                            role="evaluator",
                        )
                        items.append(self._work_item(row, graph, step, ", ".join(pending)[:120]))
                if (
                    missing_line
                    and user.username == row.created_by
                    and not graph.locked
                    and graph.status("qa") in (NodeStatus.DONE, NodeStatus.CONFIRMED)
                ):
                    step = Step(key="line", label="결재선 지정", role="evaluator")
                    items.append(self._work_item(row, graph, step, "기관 정책상 검토 전에 필요"))
        return items

    def project_todo(self, user: User, pid: str) -> ProjectTodo:
        """이 프로젝트에서 이 사용자가 지금 할 일. 없으면 누구 차례인지 (N1)."""
        items = self.worklist(user, only=pid)
        policy = self.approval_policy()
        with self.db.session() as s:
            row = self._row(s, user, pid)
            graph, line = self._todo_graph(s, row), self._line(row)
            comments = list(row.review_comments or [])
            sha = self._latest_sha(s, pid)
        waiting: list[str] = []
        for step in steps(graph, comments):
            if step.role == "evaluator":
                who = "참여 평가자 " + ", ".join(row.members or [row.created_by])
            elif step.role == "reviewer":
                done = len(line.valid_signoffs(sha))
                who = "검토자 " + (", ".join(line.reviewers) or "(지정 안 함)")
                if policy.reviews_required > 1:
                    who += f" · 검토 승인 {done}/{policy.reviews_required}"
            elif step.role == "approver":
                who = "승인자 " + (line.approver or "(지정 안 함)")
            else:
                continue
            waiting.append(f"{step.label} ({who})")
        return ProjectTodo(items=items, waiting=waiting, locked=graph.locked)

    def _todo_graph(self, s: Any, row: ProjectRow) -> ValuationGraph:
        """할 일을 정할 단계 상태. 보고서 화면에 보이는 QA 오류가 있으면 QA 실패로 본다."""
        graph = self._graph(row)
        if not graph.locked and graph.status("qa") in (NodeStatus.DONE, NodeStatus.CONFIRMED):
            rep = self._report_row(s, row.id)
            if rep is not None and _stored_qa(_load_draft(rep.draft), rep.qa).errors:
                graph.state["qa"].status = NodeStatus.FAILED  # 사본이라 저장되지 않는다
        return graph

    def _latest_sha(self, s: Any, pid: str) -> str | None:
        rep = s.scalars(
            select(ReportRow).where(ReportRow.project_id == pid).order_by(ReportRow.id.desc())
        ).first()
        return _report_sha(_load_draft(rep.draft)) if rep is not None else None

    def _work_item(self, row: ProjectRow, graph: ValuationGraph, step: Step, note: str) -> WorkItem:
        times = [st.updated_at for st in graph.state.values() if st.updated_at]
        return WorkItem(
            project_id=row.id,
            project_name=row.name,
            purpose=row.purpose,
            step=step,
            since=max(times) if times else _utc(row.created_at),
            note=note,
        )

    def _my_sections(
        self, s: Any, row: ProjectRow, graph: ValuationGraph, username: str
    ) -> list[str]:
        """맡았는데 아직 평가자 승인하지 않은 보고서 섹션 (L1). 검토 승인 뒤에는 없다."""
        mine = {sid for sid, owner in (row.section_owners or {}).items() if owner == username}
        if not mine or graph.locked or graph.status("review") == NodeStatus.CONFIRMED:
            return []
        rep = s.scalars(
            select(ReportRow).where(ReportRow.project_id == row.id).order_by(ReportRow.id.desc())
        ).first()
        if rep is None:
            return []
        draft = ReportDraft.model_validate(rep.draft)
        return [
            sec.title
            for sec in draft.sections
            if sec.id in mine and sec.requires_evaluator and not sec.approved
        ]

    def next_steps(self, user: User) -> dict[str, str]:
        """프로젝트 목록의 "다음 단계" 칸 (이 사용자가 볼 수 있는 프로젝트)."""
        out: dict[str, str] = {}
        with self.db.session() as s:
            for row in s.scalars(select(ProjectRow)):
                graph = self._todo_graph(s, row)
                labels = [st.label for st in steps(graph, list(row.review_comments or []))]
                out[row.id] = " / ".join(labels)
        return out

    # ---- H4 운영 준비 점검 ----

    def readiness(self, user: User) -> list[ReadinessItem]:
        """파일럿을 시작할 만큼 기관 설정이 갖춰졌는지 (관리자)."""
        require(user, Role.ADMIN)
        items: list[ReadinessItem] = []

        def add(
            group: str,
            label: str,
            ok: bool,
            detail: str = "",
            link: str = "",
            *,
            optional: bool = False,
        ) -> None:
            status: Literal["ok", "missing", "optional"] = (
                "ok" if ok else ("optional" if optional else "missing")
            )
            items.append(
                ReadinessItem(group=group, label=label, status=status, detail=detail, link=link)
            )

        inst = self.institution()
        add(
            "기관",
            "기관명",
            bool(inst.name),
            inst.name or "보고서 표지·서명란에 들어갑니다",
            "/admin/institution",
        )
        add(
            "기관",
            "기술평가기관장",
            bool(inst.head),
            inst.head or "서명란에 들어갑니다",
            "/admin/institution",
        )
        add(
            "기관",
            "평가기관 자격",
            bool(inst.qualifications),
            ", ".join(q.label for q in inst.qualifications) or "현물출자 평가에 필요합니다",
            "/admin/institution",
        )
        with self.db.session() as s:
            users = list(s.scalars(select(UserRow).where(UserRow.active.is_(True))))
        for role in (Role.EVALUATOR, Role.REVIEWER, Role.APPROVER):
            names = [u.username for u in users if role.value in (u.roles or [])]
            add(
                "사람",
                f"{role.label} 계정",
                bool(names),
                ", ".join(names) or "1명 이상 필요합니다",
                "/admin/users",
            )
        evaluators = [u for u in users if Role.EVALUATOR.value in (u.roles or [])]
        missing_q = [u.username for u in evaluators if not u.qualification]
        add(
            "사람",
            "평가자 자격·경력",
            bool(evaluators) and not missing_q,
            ("미등록: " + ", ".join(missing_q))
            if missing_q
            else "보고서 자격·경력 섹션에 들어갑니다",
            "/account#qualification",
        )
        roles_mfa = set(self.settings.mfa_required_roles)
        need_mfa = [
            u.username
            for u in users
            if roles_mfa & set(u.roles or []) and not u.mfa_enabled and not u.sso_subject
        ]
        add(
            "사람",
            "2단계 인증",
            not need_mfa,
            ("아직 등록하지 않음: " + ", ".join(need_mfa)) if need_mfa else "필수 역할 모두 등록",
            "/admin/users",
        )
        template = self.report_template_info()
        add(
            "보고서",
            "기관 보고서 양식",
            bool(template.get("blob_key")),
            template.get("filename", "") or "없으면 내장 양식",
            "/admin/institution",
            optional=True,
        )
        defaults = self.engagement_defaults()
        add(
            "보고서",
            "기관 기본 문구",
            bool(defaults.changed_fields(type(defaults)())),
            "없으면 내장 문구",
            "/admin/institution#defaults",
            optional=True,
        )
        custom_no = inst.report_no_format != DEFAULT_REPORT_NO
        add(
            "보고서",
            "보고서 번호 형식",
            custom_no,
            f"{inst.report_no_format} (예: {report_no_example(inst.report_no_format)})"
            if custom_no
            else "없으면 기본 형식 (TVE-연도-프로젝트-판)",
            "/admin/institution#report-no",
            optional=True,
        )
        policy = self.approval_policy()
        add(
            "보고서",
            "결재 정책",
            policy != type(policy)(),
            f"검토자 {policy.reviews_required}명 · 결재선 지정 "
            + ("필수" if policy.line_required else "선택"),
            "/admin/institution#approval",
            optional=True,
        )
        checklist = self.quality_checklist()
        add(
            "보고서",
            "기관 품질관리 점검표",
            checklist.sha256() != DEFAULT_CHECKLIST.sha256(),
            checklist.title,
            "/admin/institution#checklist",
            optional=True,
        )
        tables = self.reference_tables()
        # 확인 필요·예시값은 산정에 쓰면 안 된다. 2차 자료 확인은 쓸 수 있지만 원문 대조를 권한다
        unverified = [t["id"] for t in tables if t["status"] in ("unverified", "example")]
        secondary = [t["id"] for t in tables if t["status"] == "secondary"]
        if unverified:
            detail = "확인 필요·예시값: " + ", ".join(unverified)
        elif secondary:
            detail = f"2차 자료로 확인 {len(secondary)}개 (원문 대조 권장): " + ", ".join(secondary)
        else:
            detail = f"{len(tables)}개 모두 원문 확인"
        add("기준 데이터", "기준표 검증 상태", not unverified, detail, "/admin/references")
        warnings = self.settings.production_warnings()
        add(
            "운영",
            "운영 설정",
            not warnings,
            "; ".join(warnings) or "tve-admin check 기준 통과",
            "",
        )
        result = self.audit.verify()
        add(
            "운영",
            "감사 로그 체인",
            result.ok,
            f"{result.checked}건 확인" if result.ok else f"seq {result.broken_at}: {result.reason}",
            "/audit",
        )
        add(
            "운영",
            "LLM 연결",
            self.gateway is not None,
            "LLM 없이도 산정·보고서는 동작합니다",
            "",
            optional=True,
        )
        return items
