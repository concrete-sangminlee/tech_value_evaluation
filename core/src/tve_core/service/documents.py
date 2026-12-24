"""자료 올림·열람·삭제, 기밀어 사전, 근거 등록."""

from __future__ import annotations

import secrets
from typing import Any, cast

from sqlalchemy import select

from ..auth import Role, User, require
from ..confidential import ConfidentialTerms
from ..documents import Document, ingest
from ..evidence.models import CitationCheck, CitationStatus, Evidence, Reliability, SourceType
from ..graph import NodeStatus
from ..reports.models import strip_control
from ..scanning import find_injection
from ..security import DataClass
from ..storage import DocumentRow, RecordRow, ReportRow
from ._common import NotFoundError, StateError
from .projects import ProjectsLayer


class DocumentsLayer(ProjectsLayer):
    def upload(
        self, user: User, pid: str, filename: str, data: bytes, data_class: DataClass = DataClass.C3
    ) -> Document:
        require(user, Role.EVALUATOR)
        with self.db.session() as s:
            self._row(s, user, pid, write=True)  # 권한 확인 뒤에 검사·저장
        self._scan(user, pid, filename, data)
        doc = ingest(data, filename, data_class=data_class)
        doc = self._pii(doc)
        injections = find_injection(doc.text())
        if injections:
            doc = doc.model_copy(
                update={
                    "warnings": [
                        *doc.warnings,
                        "AI 지시처럼 보이는 문구가 있습니다 (분석 시 데이터로만 다룸): "
                        + ", ".join(injections[:3]),
                    ]
                }
            )
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid, write=True)
            if self._graph(row).locked:
                raise StateError("발행된 평가에는 문서를 추가할 수 없습니다")
            same = s.scalars(
                select(DocumentRow.filename).where(
                    DocumentRow.project_id == pid, DocumentRow.doc_id == doc.id
                )
            ).first()
            if same is not None:
                raise StateError(f"같은 내용의 자료를 이미 올렸습니다: {same}")
            # 해석하는 동안 프로젝트가 지워졌으면 위에서 멈춘다 (지운 프로젝트에 파일을 남기지 않음)
            key = self.blobs.put(data, namespace=pid)
            s.add(
                DocumentRow(
                    project_id=pid,
                    doc_id=doc.id,
                    filename=filename,
                    blob_key=key,
                    parsed=doc.model_dump(mode="json"),
                    uploaded_by=user.username,
                )
            )
            terms = ConfidentialTerms(row.confidential_terms)
            terms.add(*ConfidentialTerms.from_documents([doc]).terms)
            row.confidential_terms = terms.terms
            self._graph_update(s, row, "documents", NodeStatus.DONE, user, filename)
        self.audit.append(
            user.actor,
            "document.upload",
            pid,
            {
                "document_id": doc.id,
                "sha256": doc.sha256,
                "type": doc.doc_type.value,
                "data_class": doc.data_class.value,
                "warnings": len(doc.warnings),
                "injection_suspected": bool(injections),
            },
        )
        return doc

    def documents(self, user: User, pid: str) -> list[Document]:
        with self.db.session() as s:
            self._row(s, user, pid)
            rows = s.scalars(
                select(DocumentRow).where(DocumentRow.project_id == pid).order_by(DocumentRow.id)
            )
            return [Document.model_validate(r.parsed) for r in rows]

    def terms(self, user: User, pid: str) -> list[str]:
        with self.db.session() as s:
            return list(self._row(s, user, pid).confidential_terms)

    def set_terms(self, user: User, pid: str, terms: list[str]) -> list[str]:
        require(user, Role.EVALUATOR)
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid, write=True)
            if self._graph(row).locked:
                raise StateError("발행된 평가는 바꿀 수 없습니다")
            row.confidential_terms = ConfidentialTerms(terms).terms
            result = row.confidential_terms
        self.audit.append(user.actor, "terms.update", pid, {"count": len(result)})
        return result

    def _records(self, s: Any, pid: str, kind: str) -> list[dict[str, Any]]:
        rows = s.scalars(
            select(RecordRow)
            .where(RecordRow.project_id == pid, RecordRow.kind == kind)
            .order_by(RecordRow.id)
        )
        return [r.data for r in rows]

    def evidence(self, user: User, pid: str) -> dict[str, Evidence]:
        with self.db.session() as s:
            self._row(s, user, pid)
            items = [Evidence.model_validate(d) for d in self._records(s, pid, "evidence")]
        return {e.id: e for e in items}

    def add_document_evidence(
        self,
        user: User,
        pid: str,
        doc_id: str,
        block_index: int,
        reliability: Reliability = Reliability.C,
        note: str = "",
    ) -> Evidence:
        """평가자가 올린 자료의 한 구절을 근거로 등록한다 (AI 분석 없이도 문장에 근거를 단다).

        인용문은 자료의 블록 원문 그대로이므로 원문 대조는 '일치'로 기록한다.
        """
        require(user, Role.EVALUATOR)
        doc = self.document(user, pid, doc_id)
        block = next((b for b in doc.blocks if b.index == block_index), None)
        if block is None:
            raise NotFoundError(f"자료에서 그 위치를 찾을 수 없습니다: {block_index}")
        quote = (" | ".join(block.cells) if block.cells else block.text).strip()
        if not quote:
            raise ValueError("빈 구절은 근거로 등록할 수 없습니다")
        evidence = Evidence(
            id=f"ev_{secrets.token_hex(5)}",
            source_type=SourceType.DOCUMENT,
            reliability=reliability,
            quote=quote[:2000],
            document_id=doc.id,
            anchor=block.anchor,
            title=doc.filename,
            note=strip_control(note).strip()[:500] or None,
            check=CitationCheck(
                status=CitationStatus.EXACT,
                score=1.0,
                matched_text=quote[:2000],
                anchor=block.anchor,
                anchor_matches=True,
                note="평가자가 자료에서 직접 선택",
            ),
        )
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid, write=True)
            if self._graph(row).locked:
                raise StateError("발행된 평가에는 근거를 추가할 수 없습니다")
            s.add(
                RecordRow(
                    project_id=pid,
                    kind="evidence",
                    record_id=evidence.id,
                    data=evidence.model_dump(mode="json"),
                )
            )
        self.audit.append(
            user.actor,
            "evidence.add",
            pid,
            {"evidence_id": evidence.id, "doc_id": doc.id, "locator": block.anchor.locator},
        )
        return evidence

    def document(self, user: User, pid: str, doc_id: str) -> Document:
        """근거 원문 보기. 열람 기록을 남긴다."""
        with self.db.session() as s:
            self._row(s, user, pid)
            row = s.scalars(
                select(DocumentRow).where(
                    DocumentRow.project_id == pid, DocumentRow.doc_id == doc_id
                )
            ).first()
            if row is None:
                raise NotFoundError(f"문서를 찾을 수 없습니다: {doc_id}")
            doc = Document.model_validate(row.parsed)
        self.audit.append(user.actor, "document.view", pid, {"doc_id": doc_id})
        return doc

    def document_file(self, user: User, pid: str, doc_id: str) -> tuple[str, bytes]:
        """올린 원본 파일 (내려받기). 기밀 자료이므로 열람 기록을 남긴다."""
        with self.db.session() as s:
            self._row(s, user, pid)
            row = self._document_row(s, pid, doc_id)
            filename, key = row.filename, row.blob_key
        data = self.blobs.get(key)
        self.audit.append(user.actor, "document.download", pid, {"doc_id": doc_id})
        return filename, data

    def delete_document(self, user: User, pid: str, doc_id: str) -> None:
        """잘못 올린 자료를 지운다. 그 자료를 인용한 근거도 지우고 AI 분석은 다시 해야 한다.

        검토·승인된 보고서가 인용한 자료는 지울 수 없다 (승인한 근거의 원문이 사라진다).
        """
        require(user, Role.EVALUATOR)
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid, write=True)
            if self._graph(row).locked:
                raise StateError("발행된 평가의 자료는 지울 수 없습니다")
            doc = self._document_row(s, pid, doc_id)
            signed = any(
                self._graph(row).status(gate) == NodeStatus.CONFIRMED
                for gate in ("review", "approval")
            )
            if signed and self._report_cites(s, pid, doc_id):
                raise StateError(
                    "검토·승인된 보고서가 인용한 자료라 지울 수 없습니다. 꼭 지워야 하면 "
                    "검토자나 승인자에게 반려를 받은 뒤 지우세요"
                )
            key, filename, row_id = doc.blob_key, doc.filename, doc.id
            s.delete(doc)
            cited = [
                r
                for r in s.scalars(
                    select(RecordRow).where(
                        RecordRow.project_id == pid, RecordRow.kind == "evidence"
                    )
                )
                if (r.data or {}).get("document_id") == doc_id
            ]
            for r in cited:
                s.delete(r)
            shared = s.scalars(
                # 개정판은 같은 doc_id·저장 객체를 이어받는다: 행 번호로 다른 참조를 찾는다
                select(DocumentRow.id).where(DocumentRow.blob_key == key, DocumentRow.id != row_id)
            ).first()
            graph = self._graph(row)
            for node in ("extraction", "tech_analysis", "market_research", "business_analysis"):
                if graph.status(node) in (NodeStatus.DONE, NodeStatus.CONFIRMED):
                    graph.mark(
                        node, NodeStatus.STALE, by=user.username, note=f"자료 삭제: {filename}"
                    )
            row.graph = graph.dump()
        if shared is None:
            self.blobs.delete(key)
        self.audit.append(
            user.actor,
            "document.delete",
            pid,
            {"doc_id": doc_id, "evidence_removed": len(cited)},
        )

    @staticmethod
    def _report_cites(s: Any, pid: str, doc_id: str) -> bool:
        """가장 최근 보고서의 본문이 이 자료를 인용하는가."""
        draft = s.scalars(
            select(ReportRow.draft).where(ReportRow.project_id == pid).order_by(ReportRow.id.desc())
        ).first()
        if draft is None:
            return False
        cited = {
            e
            for sec in draft.get("sections", [])
            for x in sec.get("sentences", [])
            for e in x.get("evidence_ids", [])
        }
        return any(
            eid in cited and ev.get("document_id") == doc_id
            for eid, ev in (draft.get("evidence") or {}).items()
        )

    @staticmethod
    def _document_row(s: Any, pid: str, doc_id: str) -> DocumentRow:
        row = s.scalars(
            select(DocumentRow).where(DocumentRow.project_id == pid, DocumentRow.doc_id == doc_id)
        ).first()
        if row is None:
            raise NotFoundError(f"문서를 찾을 수 없습니다: {doc_id}")
        return cast(DocumentRow, row)
