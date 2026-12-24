"""프로젝트 생성·열람·삭제, 평가 그래프 갱신, 보존 기간, 참여자, 개정판."""

from __future__ import annotations

import re
import secrets
from datetime import date, timedelta
from typing import Any

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import SessionTransactionOrigin

from ..archive import (
    ArchiveEntry,
    ArchiveHit,
    ArchiveQuery,
    AssumptionRange,
    Candidate,
    SimilarCase,
)
from ..archive import candidates as archive_candidates
from ..archive import entry_from as archive_entry
from ..archive import ranges as assumption_ranges
from ..archive import search as archive_search
from ..archive import similar as similar_cases
from ..auth import AuthorizationError, Role, User, require
from ..clock import today
from ..engagement import Engagement
from ..graph import NodeStatus, ValuationGraph
from ..storage import DocumentRow, JobRow, ProjectRow, RecordRow, ReportRow, UserRow, ValuationRow
from ._common import PURPOSES, NotFoundError, ProjectView, StateError, _must, input_template
from .organization import OrganizationLayer

# 프로젝트 행 잠금 (PostgreSQL): 고치는 거래끼리만 기다리고, 자료·제안을 넣는 거래는 막지 않는다
ROW_LOCK = {"key_share": True}


def edition_name(name: str, revision: int) -> str:
    """개정판 이름: 원래 평가명 뒤에 지금 판 표시 하나만 붙인다 (열 길이 256자 안에서)."""
    suffix = f" (개정 {revision})" if revision > 1 else ""
    base = re.sub(r"( \(개정 \d+\))+$", "", name.strip()) if suffix else name.strip()
    return base[: 256 - len(suffix)] + suffix


class SimilarView(BaseModel):
    target: ArchiveEntry
    cases: list[SimilarCase]
    ranges: list[AssumptionRange]
    market_candidates: list[Candidate] = []
    peer_candidates: list[Candidate] = []


class ProjectsLayer(OrganizationLayer):
    def create_project(
        self,
        user: User,
        name: str,
        valuation_date: date,
        purpose: str = "ip_collateral",
        currency_unit: str = "백만원",
    ) -> str:
        require(user, Role.EVALUATOR)
        if purpose not in PURPOSES:
            raise ValueError(f"지원하지 않는 평가 목적입니다: {purpose}")
        pid = "prj_" + secrets.token_hex(6)
        graph = ValuationGraph.for_purpose(purpose)
        with self.db.session() as s, s.begin():
            s.add(
                ProjectRow(
                    id=pid,
                    name=name,
                    purpose=purpose,
                    valuation_date=valuation_date,
                    created_by=user.username,
                    graph=graph.dump(),
                    input_draft=self.calc_defaults().fill(
                        input_template(name, valuation_date, purpose, currency_unit)
                    ),
                    members=[user.username],
                    # 기관 기본 문구를 복사한다: 나중에 기관 문구를 바꿔도 이 평가는 바뀌지 않는다
                    engagement=Engagement.for_purpose(
                        purpose, self.engagement_defaults()
                    ).model_dump(mode="json"),
                    retain_until=(
                        today() + timedelta(days=self.settings.retention_days)
                        if self.settings.retention_days
                        else None
                    ),
                )
            )
        self.audit.append(user.actor, "project.create", pid, {"purpose": purpose})
        return pid

    def _row(self, s: Any, user: User, pid: str, *, write: bool = False) -> ProjectRow:
        """프로젝트 행과 접근 권한.

        읽기: 참여자, 또는 검토·승인·감사·관리자 역할 (전체 열람).
        쓰기(평가자 작업: 자료·입력·산정·보고서 편집): 참여자만. 다른 역할을 함께 가진
        사용자라도 참여하지 않은 프로젝트는 고칠 수 없다.

        고치는 거래(``s.begin()``으로 연 것)에서는 행을 잠그고 최신 값을 읽는다. 단계 상태가 한
        열에 모여 있어, 잠그지 않으면 웹과 워커가 서로의 단계 변경을 옛 값으로 덮어쓴다.
        """
        tx = s.get_transaction()
        lock = tx is not None and tx.origin is SessionTransactionOrigin.BEGIN
        row = s.get(
            ProjectRow, pid, with_for_update=ROW_LOCK if lock else None, populate_existing=lock
        )
        if row is None:
            raise NotFoundError(f"프로젝트를 찾을 수 없습니다: {pid}")
        member = user.username in (row.members or [])
        if write and not member:
            raise AuthorizationError("프로젝트 참여 평가자만 바꿀 수 있습니다")
        reviewers = {Role.REVIEWER, Role.APPROVER, Role.AUDITOR, Role.ADMIN}
        if not member and not reviewers & set(user.roles):
            raise AuthorizationError("이 프로젝트에 접근할 권한이 없습니다")
        return row  # type: ignore[no-any-return]

    def list_projects(self, user: User) -> list[ProjectView]:
        with self.db.session() as s:
            rows = list(s.scalars(select(ProjectRow).order_by(ProjectRow.created_at.desc())))
        views = []
        for row in rows:
            try:
                views.append(self.project(user, row.id))
            except AuthorizationError:
                continue
        return views

    def _archive_entries(
        self, user: User
    ) -> tuple[list[ArchiveEntry], dict[str, str], dict[str, int]]:
        """이 사용자가 볼 수 있는 프로젝트의 색인 항목, 프로젝트 → 개정 계보 첫 판 id와 판 번호."""
        reviewers = {Role.REVIEWER, Role.APPROVER, Role.AUDITOR, Role.ADMIN}
        sees_all = bool(reviewers & set(user.roles))
        entries = []
        parents: dict[str, str | None] = {}
        revisions: dict[str, int] = {}
        with self.db.session() as s:
            for row in s.scalars(select(ProjectRow)):
                parents[row.id] = row.revision_of
                revisions[row.id] = row.revision or 1
                if not sees_all and user.username not in row.members:
                    continue
                v = s.scalars(
                    select(ValuationRow)
                    .where(ValuationRow.project_id == row.id)
                    .order_by(ValuationRow.id.desc())
                ).first()
                rep = s.scalars(
                    select(ReportRow)
                    .where(ReportRow.project_id == row.id)
                    .order_by(ReportRow.id.desc())
                ).first()
                draft = row.confirmed_input or row.input_draft or {}
                entries.append(
                    archive_entry(row, draft, v.result if v else None, rep.draft if rep else None)
                )

        def root(pid: str) -> str:
            seen = set()
            while (up := parents.get(pid)) and up not in seen:
                seen.add(pid)
                pid = up
            return pid

        return entries, {pid: root(pid) for pid in parents}, revisions

    def search_archive(self, user: User, query: ArchiveQuery) -> list[ArchiveHit]:
        """기관 안의 과거 평가 검색. 이 사용자가 볼 수 있는 프로젝트만 대상이다."""
        entries, _, _ = self._archive_entries(user)
        hits = archive_search(entries, query)
        # 검색어는 의뢰기업명 등 기밀일 수 있어 감사 기록에는 길이만 남긴다
        self.audit.append(
            user.actor,
            "archive.search",
            None,
            {
                "query_chars": len(query.text),
                "filters": query.model_dump(
                    mode="json", exclude={"text", "limit"}, exclude_none=True
                ),
                "hits": len(hits),
            },
        )
        return hits

    def similar_cases(self, user: User, pid: str) -> SimilarView:
        """유사 과거 평가와 가정 범위 비교 (J2). 같은 개정 계보(이전·다음 판)는 빼고 고른다.

        다른 평가도 개정판은 입력을 물려받으므로, 산정 결과가 있는 가장 나중 판 하나만 센다.
        """
        with self.db.session() as s:
            self._row(s, user, pid)
        entries, roots, revisions = self._archive_entries(user)
        target = next((e for e in entries if e.project_id == pid), None)
        if target is None:  # 볼 수 있는 프로젝트인데 색인에 없을 수는 없다
            raise NotFoundError(pid)
        lineage = {p for p, r in roots.items() if r == roots.get(pid)}
        latest: dict[str, ArchiveEntry] = {}
        for e in entries:
            if e.tech_value is None:
                continue
            kept = latest.get(roots[e.project_id])
            if kept is None or revisions[e.project_id] > revisions[kept.project_id]:
                latest[roots[e.project_id]] = e
        cases = similar_cases(target, list(latest.values()), exclude=lineage)
        self.audit.append(
            user.actor, "archive.similar", pid, {"cases": [c.entry.project_id for c in cases]}
        )
        market, peers = archive_candidates(cases)
        return SimilarView(
            target=target,
            cases=cases,
            ranges=assumption_ranges(target, cases),
            market_candidates=market,
            peer_candidates=peers,
        )

    def project(self, user: User, pid: str) -> ProjectView:
        with self.db.session() as s:
            row = self._row(s, user, pid)
            counts = {
                kind: len(
                    list(
                        s.scalars(
                            select(RecordRow.id).where(
                                RecordRow.project_id == pid, RecordRow.kind == kind
                            )
                        )
                    )
                )
                for kind in ("proposal", "finding")
            }
            docs = len(list(s.scalars(select(DocumentRow.id).where(DocumentRow.project_id == pid))))
            graph = ValuationGraph.for_purpose(row.purpose, row.graph)
            return ProjectView(
                id=row.id,
                name=row.name,
                purpose=row.purpose,
                valuation_date=row.valuation_date,
                created_by=row.created_by,
                graph=graph.summary(),
                locked=graph.locked,
                progress=graph.progress(),
                documents=docs,
                proposals=counts["proposal"],
                findings=counts["finding"],
                retain_until=row.retain_until,
                revision_of=row.revision_of,
                revision=row.revision or 1,
            )

    def _graph_update(
        self,
        s: Any,
        row: ProjectRow,
        node: str,
        status: NodeStatus,
        user: User,
        note: str | None = None,
    ) -> None:
        """단계 상태를 바꾸고 감사 기록을 남긴다.

        감사 기록은 다른 연결로 쓴다. 이 거래에서 이미 DB에 쓴 것이 있으면 SQLite에서 잠기므로,
        그때는 ``_graph_mark``로 바꾸고 거래가 끝난 뒤 기록한다.
        """
        event = self._graph_mark(row, node, status, user, note)
        self.audit.append(user.actor, "graph.update", row.id, event)

    def _graph_mark(
        self, row: ProjectRow, node: str, status: NodeStatus, user: User, note: str | None = None
    ) -> dict[str, Any]:
        """단계 상태만 바꾼다. 남길 감사 기록 내용을 돌려준다."""
        graph = self._graph(row)
        stale = graph.mark(node, status, by=user.username, note=note)
        row.graph = graph.dump()
        return {"node": node, "status": status.value, "stale": stale}

    def _graph(self, row: ProjectRow) -> ValuationGraph:
        return ValuationGraph.for_purpose(row.purpose, row.graph)

    def revision_family(self, pid: str) -> list[str]:
        """같은 평가의 판 묶음 (원본과 모든 개정판). 개정판에는 원문·입력 사본이 있다."""
        with self.db.session() as s:
            rows = {r.id: r.revision_of for r in s.scalars(select(ProjectRow))}
        if pid not in rows:
            raise NotFoundError(f"프로젝트를 찾을 수 없습니다: {pid}")
        root = pid
        seen: set[str] = set()
        while rows.get(root) and rows[root] in rows and root not in seen:
            seen.add(root)
            root = rows[root]  # type: ignore[assignment]
        family, frontier = [root], [root]
        while frontier:
            nxt = [c for c, parent in rows.items() if parent in frontier and c not in family]
            family.extend(nxt)
            frontier = nxt
        return family

    def delete_project(
        self, user: User, pid: str, reason: str, *, include_revisions: bool = False
    ) -> dict[str, int]:
        """데이터 삭제 요청 처리 (관리자). 업무 데이터와 원본 파일을 지우고, 감사 로그에는
        삭제 사실만 남긴다 (원문 없음).

        개정판에는 원문·입력 사본이 들어 있어, 한 판만 지우면 사본이 남는다. 그래서 판이
        여럿이면 include_revisions로 묶음 전체를 지울 때만 삭제한다.
        """
        require(user, Role.ADMIN)
        if not reason.strip():
            raise ValueError("삭제 사유가 필요합니다")
        family = self.revision_family(pid)
        if len(family) > 1:
            if not include_revisions:
                raise ValueError(
                    f"이 평가에는 판이 {len(family)}개 있습니다 (개정판에 원문 사본 포함). "
                    "판 묶음 전체를 함께 삭제하세요"
                )
            total: dict[str, int] = {}
            for member in reversed(family):  # 개정판부터
                for k, v in self._delete_one(user, member, reason).items():
                    total[k] = total.get(k, 0) + v
            return total
        return self._delete_one(user, pid, reason)

    def _delete_one(self, user: User, pid: str, reason: str) -> dict[str, int]:
        counts: dict[str, int] = {}
        with self.db.session() as s, s.begin():
            # 워커와 같은 순서(프로젝트 → 작업)로 잠근다
            row = s.get(ProjectRow, pid, with_for_update=ROW_LOCK)
            if row is None:
                raise NotFoundError(f"프로젝트를 찾을 수 없습니다: {pid}")
            tables: list[tuple[Any, str]] = [
                (DocumentRow, "documents"),
                (RecordRow, "records"),
                (ReportRow, "reports"),
                (ValuationRow, "valuations"),
                (JobRow, "jobs"),
            ]
            for model, name in tables:
                rows = list(s.scalars(select(model).where(model.project_id == pid)))
                counts[name] = len(rows)
                for r in rows:
                    s.delete(r)
            s.flush()
            s.delete(row)
        counts["blobs"] = self.blobs.delete_namespace(pid)
        self.audit.append(user.actor, "project.delete", pid, {"reason": reason, **counts})
        return counts

    def set_retention(self, user: User, pid: str, until: date | None) -> None:
        require(user, Role.ADMIN)
        if until is not None and until < today():
            raise ValueError(
                "보존 기한은 오늘 이후여야 합니다 (지난 날짜는 다음 만료 삭제 때 바로 지워짐)"
            )
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid)
            row.retain_until = until
        self.audit.append(
            user.actor, "project.retention", pid, {"until": until.isoformat() if until else None}
        )

    def expired_projects(self, on: date | None = None) -> list[dict[str, Any]]:
        on = on or today()
        with self.db.session() as s:
            rows = s.scalars(
                select(ProjectRow).where(
                    ProjectRow.retain_until.is_not(None), ProjectRow.retain_until < on
                )
            ).all()
            return [{"id": r.id, "name": r.name, "retain_until": r.retain_until} for r in rows]

    def purge_expired(self, user: User, on: date | None = None) -> list[str]:
        """보존 기한이 지난 프로젝트를 삭제한다 (관리자, crypto-shredding)."""
        require(user, Role.ADMIN)
        purged: list[str] = []
        expired = {p["id"]: p for p in self.expired_projects(on)}
        for pid, p in expired.items():
            if pid in purged:
                continue
            family = self.revision_family(pid)
            if any(m not in expired for m in family):
                # 보존 기한이 남은 판이 있으면 묶음 전체를 남긴다 (사본만 지우면 의미가 없다)
                self.audit.append(
                    user.actor, "project.purge_skipped", pid, {"reason": "revision_retained"}
                )
                continue
            self.delete_project(
                user,
                pid,
                f"보존 기간 만료 ({p['retain_until']})",
                include_revisions=len(family) > 1,
            )
            purged.extend(family)
        return purged

    def members(self, user: User, pid: str) -> list[str]:
        with self.db.session() as s:
            return list(self._row(s, user, pid).members or [])

    def _set_member(self, user: User, pid: str, username: str, add: bool) -> list[str]:
        """프로젝트 참여 평가자 추가·제거 (작성자 또는 관리자). 작성자는 뺄 수 없다."""
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid)
            if user.username != row.created_by and not user.has(Role.ADMIN):
                raise AuthorizationError("작성자나 관리자만 참여자를 바꿀 수 있습니다")
            target = s.scalars(select(UserRow).where(UserRow.username == username)).first()
            if target is None or not target.active:
                raise NotFoundError(f"사용자를 찾을 수 없습니다: {username}")
            members = list(row.members or [])
            if add:
                if Role.EVALUATOR.value not in target.roles:
                    raise ValueError("평가자 역할이 있는 사용자만 참여자로 넣을 수 있습니다")
                line = row.approval_line or {}
                if username in (*line.get("reviewers", []), line.get("approver")):
                    raise ValueError(
                        "결재선에 지정된 사람은 참여자로 넣을 수 없습니다 (직무 분리). "
                        "결재선에서 먼저 빼세요"
                    )
                if username not in members:
                    members.append(username)
            else:
                if username == row.created_by:
                    raise ValueError("작성자는 참여자에서 뺄 수 없습니다")
                members = [m for m in members if m != username]
                # 빠진 사람이 맡던 보고서 섹션은 담당 없음으로 돌린다
                owners = dict(row.section_owners or {})
                if username in owners.values():
                    row.section_owners = {k: v for k, v in owners.items() if v != username}
            row.members = members
        self.audit.append(
            user.actor,
            "project.member_add" if add else "project.member_remove",
            pid,
            {"user": username},
        )
        return members

    def _revision_retention(self, inherited: date | None) -> date | None:
        """개정판의 보존 기한. 새 평가가 받는 기간보다 짧지 않게 한다.

        원본에 기한이 없으면 개정판도 없다. 원본의 기한이 지났고 기본 기간도 없으면 비워 둔다
        (작업 중인 개정판이 원본과 함께 만료 삭제되지 않게).
        """
        if inherited is None:
            return None
        if self.settings.retention_days:
            return max(inherited, today() + timedelta(days=self.settings.retention_days))
        return inherited if inherited >= today() else None

    def create_revision(self, user: User, pid: str, reason: str) -> str:
        """발행된 평가의 개정판을 만든다.

        문서·입력·근거 메모·평가 기본사항·기밀어를 옮기고, 평가 단계는 처음부터 다시 진행한다.
        """
        require(user, Role.EVALUATOR)
        if not reason.strip():
            raise ValueError("개정 사유가 필요합니다")
        with self.db.session() as s:
            row = self._row(s, user, pid, write=True)
            if not self._graph(row).locked:
                raise StateError("발행된 평가만 개정판을 만들 수 있습니다")
            source: dict[str, Any] = {
                "name": row.name,
                "purpose": row.purpose,
                "valuation_date": row.valuation_date,
                "input": row.confirmed_input or row.input_draft,
                "notes": dict(row.input_notes or {}),
                "engagement": dict(row.engagement or {}),
                "terms": list(row.confidential_terms or []),
                "revision": (row.revision or 1) + 1,
                "retain_until": row.retain_until,
            }
            docs = [
                (d.doc_id, d.filename, d.blob_key, d.parsed)
                for d in s.scalars(
                    select(DocumentRow)
                    .where(DocumentRow.project_id == pid)
                    .order_by(DocumentRow.id)
                )
            ]
        new_pid = "prj_" + secrets.token_hex(6)
        graph = ValuationGraph.for_purpose(source["purpose"])
        with self.db.session() as s, s.begin():
            self._row(s, user, pid, write=True)  # 두 사람이 함께 눌러도 하나만 만든다
            existing = s.scalars(select(ProjectRow.id).where(ProjectRow.revision_of == pid)).first()
            if existing is not None:
                # 같은 판에서 개정판이 갈라지면 어느 쪽이 최신인지 알 수 없다
                raise StateError(
                    f"이 판의 개정판({existing})이 이미 있습니다. 개정판에서 이어서 작업하세요"
                )
            s.add(
                ProjectRow(
                    id=new_pid,
                    name=edition_name(source["name"], source["revision"]),
                    purpose=source["purpose"],
                    valuation_date=source["valuation_date"],
                    created_by=user.username,
                    graph=graph.dump(),
                    input_draft=source["input"],
                    input_notes=source["notes"],
                    engagement=source["engagement"],
                    confidential_terms=source["terms"],
                    members=[user.username],
                    retain_until=self._revision_retention(source["retain_until"]),
                    revision_of=pid,
                    revision=source["revision"],
                )
            )
            s.flush()  # 프로젝트를 먼저 넣어야 문서의 외래 키가 맞는다
            for doc_id, filename, blob_key, parsed in docs:
                key = self.blobs.put(self.blobs.get(blob_key), namespace=new_pid)
                s.add(
                    DocumentRow(
                        project_id=new_pid,
                        doc_id=doc_id,
                        filename=filename,
                        blob_key=key,
                        parsed=parsed,
                        uploaded_by=user.username,
                    )
                )
        if docs:
            with self.db.session() as s, s.begin():
                row = _must(s.get(ProjectRow, new_pid), "프로젝트")
                self._graph_update(s, row, "documents", NodeStatus.DONE, user, "이전 판에서 복사")
        self.audit.append(
            user.actor,
            "project.revision",
            new_pid,
            {"revision_of": pid, "reason": reason, "documents": len(docs)},
        )
        return new_pid
