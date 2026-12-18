"""기관 설정: 기준표, 보고서 양식, 기관 정보·기본 문구·품질관리 점검표, 업로드 검사."""

from __future__ import annotations

import hashlib
import zipfile
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from tve_engine import ValuationInput
from tve_engine.reference import ReferenceStore, ReferenceTable

from ..approval import ApprovalPolicy
from ..auth import Role, User, require
from ..calc_defaults import CalcDefaults
from ..documents import Document
from ..documents.safety import check_size, check_zip
from ..engagement import EngagementDefaults
from ..institution import InstitutionProfile
from ..quality import DEFAULT_CHECKLIST, Checklist, parse_checklist_text
from ..refpack import parse_table, read_pack, trusted_keys
from ..scanning import describe, find_pii, mask_pii
from ..storage import ReferenceRow, SettingRow, now
from ._common import StateError, _docx_external_links, _utc, log
from .accounts import AccountsLayer


class OrganizationLayer(AccountsLayer):
    def reference_store(self) -> ReferenceStore:
        """엔진 기본 기준표 + 설치한 기준표(같은 ID는 가장 최근 설치분이 우선)."""
        store = ReferenceStore.builtin()
        with self.db.session() as s:
            rows = s.scalars(
                select(ReferenceRow).where(ReferenceRow.active.is_(True)).order_by(ReferenceRow.id)
            ).all()
            for row in rows:
                store.add(ReferenceTable.model_validate(row.table))
        return store

    def reference_tables(self) -> list[dict[str, Any]]:
        builtin = ReferenceStore.builtin()
        installed: dict[str, dict[str, Any]] = {}
        with self.db.session() as s:
            for row in s.scalars(
                select(ReferenceRow).where(ReferenceRow.active.is_(True)).order_by(ReferenceRow.id)
            ):
                installed[row.table_id] = {
                    "id": row.table_id,
                    "version": row.version,
                    "status": row.status,
                    "origin": row.origin,
                    "title": row.table.get("title", ""),
                    "source": row.table.get("source", ""),
                    "installed_at": _utc(row.installed_at),
                    "installed_by": row.installed_by,
                }
        out = []
        for tid in sorted(set(builtin.ids()) | set(installed)):
            if tid in installed:
                out.append(installed[tid])
            else:
                t = builtin.get(tid)
                out.append(
                    {
                        "id": tid,
                        "version": t.version,
                        "status": t.status.value,
                        "origin": "엔진 기본",
                        "title": t.title,
                        "source": t.source,
                        "installed_at": None,
                        "installed_by": None,
                    }
                )
        return out

    def _install_tables(self, user: User, tables: list[ReferenceTable], origin: str) -> list[str]:
        with self.db.session() as s, s.begin():
            for t in tables:
                for old in s.scalars(
                    select(ReferenceRow).where(
                        ReferenceRow.table_id == t.id, ReferenceRow.active.is_(True)
                    )
                ):
                    old.active = False
                s.add(
                    ReferenceRow(
                        table_id=t.id,
                        version=t.version,
                        origin=origin,
                        status=t.status.value,
                        table=t.model_dump(mode="json"),
                        installed_by=user.username,
                    )
                )
        return [t.id for t in tables]

    def install_reference_pack(self, user: User, data: bytes) -> dict[str, Any]:
        """서명된 기준 데이터 팩을 설치한다 (관리자)."""
        require(user, Role.ADMIN)
        manifest, tables = read_pack(data, trusted_keys(self.settings.refpack_trusted_keys))
        origin = f"pack:{manifest.id}@{manifest.version}"
        ids = self._install_tables(user, tables, origin)
        self.audit.append(
            user.actor,
            "reference.install",
            None,
            {
                "pack": manifest.id,
                "version": manifest.version,
                "publisher": manifest.publisher,
                "tables": ids,
            },
        )
        return {"pack": manifest.id, "version": manifest.version, "tables": ids}

    def add_institution_table(self, user: User, yaml_text: str) -> str:
        """기관 보유 기준표(서명 없음)를 등록한다. 출처는 '기관'으로 남는다."""
        require(user, Role.ADMIN)
        table = parse_table(yaml_text)
        if table.status.value == "verified":
            # 서명 없는 표는 '원문 확인'으로 올리지 않는다 (확인 주체가 기록되지 않음)
            table = table.model_copy(update={"status": table.status.__class__.SECONDARY})
        self._install_tables(user, [table], "institution")
        self.audit.append(
            user.actor, "reference.institution", None, {"table": table.id, "version": table.version}
        )
        return table.id

    def set_report_template(self, user: User, filename: str, data: bytes) -> None:
        """기관 보고서 양식(DOCX)을 등록한다. 스타일·머리말·꼬리말·용지 설정을 보고서에 쓴다."""
        require(user, Role.ADMIN)
        import io

        import docx

        # 업로드 문서와 같은 안전 검사 (크기·압축 폭탄·백신), 그리고 외부 연결 금지:
        # 양식은 모든 보고서에 복사되므로 원격 이미지·첨부 양식 등을 부르는 연결을 거부한다
        check_size(data)
        try:
            check_zip(data)
        except zipfile.BadZipFile as exc:
            raise ValueError("DOCX 양식을 열 수 없습니다 (ZIP 형식이 아님)") from exc
        self._scan(user, "_institution", filename, data)
        external = _docx_external_links(data)
        if external:
            raise ValueError(
                "양식에 외부 연결(원격 이미지·첨부 양식 등)이 있어 등록할 수 없습니다: "
                + ", ".join(sorted(external))[:200]
            )
        try:
            docx.Document(io.BytesIO(data))
        except Exception as exc:
            raise ValueError(f"DOCX 양식을 열 수 없습니다: {exc}") from exc
        key = self.blobs.put(data, namespace="_institution")
        value = {
            "blob_key": key,
            "filename": filename,
            "sha256": hashlib.sha256(data).hexdigest(),
            "uploaded_by": user.username,
            "uploaded_at": now().isoformat(),
        }
        self._set_setting("report_template", value, user)
        self.audit.append(
            user.actor, "report.template", None, {"filename": filename, "sha256": value["sha256"]}
        )

    def clear_report_template(self, user: User) -> None:
        require(user, Role.ADMIN)
        self._set_setting("report_template", {}, user)
        self.audit.append(user.actor, "report.template_cleared", None, {})

    def report_template_info(self) -> dict[str, Any]:
        with self.db.session() as s:
            row = s.get(SettingRow, "report_template")
            return dict(row.value) if row and row.value else {}

    def report_template(self) -> bytes | None:
        info = self.report_template_info()
        return self.blobs.get(info["blob_key"]) if info.get("blob_key") else None

    def _set_setting(self, key: str, value: dict[str, Any], user: User) -> None:
        with self.db.session() as s, s.begin():
            row = s.get(SettingRow, key)
            if row is None:
                s.add(SettingRow(key=key, value=value, updated_by=user.username))
            else:
                row.value, row.updated_by, row.updated_at = value, user.username, now()

    def institution(self) -> InstitutionProfile:
        with self.db.session() as s:
            row = s.get(SettingRow, "institution")
            return InstitutionProfile.model_validate(row.value if row else {})

    def set_institution(self, user: User, profile: InstitutionProfile) -> None:
        require(user, Role.ADMIN)
        with self.db.session() as s, s.begin():
            row = s.get(SettingRow, "institution")
            value = profile.model_dump(mode="json")
            if row is None:
                s.add(SettingRow(key="institution", value=value, updated_by=user.username))
            else:
                row.value, row.updated_by, row.updated_at = value, user.username, now()
        self.audit.append(user.actor, "institution.update", None, profile.model_dump(mode="json"))

    def approval_policy(self) -> ApprovalPolicy:
        """기관 결재 정책 (M2). 등록하지 않았으면 검토자 1명, 결재선 지정 선택."""
        with self.db.session() as s:
            row = s.get(SettingRow, "approval_policy")
            return ApprovalPolicy.model_validate(row.value if row and row.value else {})

    def set_approval_policy(self, user: User, policy: ApprovalPolicy) -> None:
        require(user, Role.ADMIN)
        value = policy.model_dump(mode="json")
        with self.db.session() as s, s.begin():
            row = s.get(SettingRow, "approval_policy")
            if row is None:
                s.add(SettingRow(key="approval_policy", value=value, updated_by=user.username))
            else:
                row.value, row.updated_by, row.updated_at = value, user.username, now()
        self.audit.append(user.actor, "approval.policy", None, value)

    def engagement_defaults(self) -> EngagementDefaults:
        """기관의 평가 기본사항 기본 문구 (G1). 등록하지 않았으면 모두 빈 칸(내장 문구)."""
        with self.db.session() as s:
            row = s.get(SettingRow, "engagement_defaults")
            return EngagementDefaults.model_validate(row.value if row and row.value else {})

    def set_engagement_defaults(self, user: User, data: dict[str, Any]) -> EngagementDefaults:
        require(user, Role.ADMIN)
        try:
            defaults = EngagementDefaults.model_validate(data)
        except ValidationError as exc:
            raise ValueError(
                "기본 문구: "
                + "; ".join(str(e["msg"]).removeprefix("Value error, ") for e in exc.errors())
            ) from None
        changed = defaults.changed_fields(self.engagement_defaults())
        if changed:
            self._set_setting("engagement_defaults", defaults.model_dump(mode="json"), user)
            self.audit.append(user.actor, "institution.defaults", None, {"changed": changed})
        return defaults

    def calc_defaults(self) -> CalcDefaults:
        """기관 계산 방식 기본값 (Q4). 등록하지 않았으면 엔진 기본 방식."""
        with self.db.session() as s:
            row = s.get(SettingRow, "calc_defaults")
            return CalcDefaults.model_validate(row.value if row and row.value else {})

    def set_calc_defaults(self, user: User, data: dict[str, Any]) -> CalcDefaults:
        require(user, Role.ADMIN)
        try:
            defaults = CalcDefaults.model_validate(data)
        except ValidationError:
            raise ValueError("계산 방식 기본값: 선택지에 없는 값입니다") from None
        changed = defaults.changed_fields(self.calc_defaults())
        if changed:
            self._set_setting("calc_defaults", defaults.model_dump(mode="json"), user)
            self.audit.append(user.actor, "institution.calc_defaults", None, {"changed": changed})
        return defaults

    def quality_checklist(self) -> Checklist:
        """검토에 쓰는 품질관리 점검표 (G2). 기관 점검표가 없으면 실무가이드 <표 8>."""
        with self.db.session() as s:
            row = s.get(SettingRow, "quality_checklist")
            if row is None or not row.value:
                return DEFAULT_CHECKLIST
            return Checklist.model_validate(row.value)

    def set_quality_checklist(self, user: User, text: str, name: str, version: str) -> Checklist:
        require(user, Role.ADMIN)
        checklist = parse_checklist_text(text, name, version)
        self._set_setting("quality_checklist", checklist.model_dump(mode="json"), user)
        self.audit.append(
            user.actor,
            "quality.checklist",
            None,
            {
                "name": checklist.name,
                "version": checklist.version,
                "items": len(checklist.items),
                "sha256": checklist.sha256(),
            },
        )
        return checklist

    def clear_quality_checklist(self, user: User) -> None:
        require(user, Role.ADMIN)
        self._set_setting("quality_checklist", {}, user)
        self.audit.append(
            user.actor,
            "quality.checklist",
            None,
            {"name": DEFAULT_CHECKLIST.name, "version": DEFAULT_CHECKLIST.version, "default": True},
        )

    def in_kind_basis(self, inp: ValuationInput) -> str | None:
        ik = inp.in_kind
        return self.institution().in_kind_basis(
            inp.meta.valuation_date,
            venture_company=bool(ik and ik.venture_company),
            holding_company=bool(ik and ik.holding_company),
        )

    def report_meta(self, inp: ValuationInput) -> dict[str, str]:
        """보고서 자리표시자 {{m:...}}에 쓰는 기관 정보."""
        inst = self.institution()
        on = inp.meta.valuation_date
        q = inst.in_kind_qualification(
            on, venture_company=bool(inp.in_kind and inp.in_kind.venture_company)
        )
        return {
            "institution_name": inst.name or "(기관명 미등록)",
            "institution_head": inst.head,
            "institution_designation": inst.designation or "",
            "qualifications": ", ".join(q.label for q in inst.active(on)) or "(등록된 자격 없음)",
            "in_kind_basis": self.in_kind_basis(inp) or "",
            # 문장용: 자격이 없으면 빈칸 대신 무엇이 빠졌는지 적는다 (QA가 발행을 막는다)
            "in_kind_basis_text": self.in_kind_basis(inp)
            or "[근거 법령 미등록: 관리자 화면에서 현물출자 평가 자격을 등록하세요]",
            "in_kind_qualification": q.label if q is not None else "자격 미등록",
        }

    def _scan(self, user: User, pid: str, filename: str, data: bytes) -> None:
        if self.scanner is None:
            return
        result = self.scanner.scan(data)
        if result.clean:
            return
        digest = hashlib.sha256(data).hexdigest()
        if result.signature:
            self.audit.append(
                user.actor,
                "upload.infected",
                pid,
                {"sha256": digest, "signature": result.signature, "filename": filename},
            )
            raise ValueError(f"악성코드가 발견되어 업로드를 거부했습니다: {result.signature}")
        self.audit.append(
            user.actor, "upload.scan_error", pid, {"sha256": digest, "error": result.error}
        )
        if not self.settings.av_fail_open:
            raise StateError(f"백신 검사를 할 수 없어 업로드를 거부했습니다 ({result.error})")
        log.warning("av scan unavailable, accepted (fail open)", extra={"project": pid})

    def _pii(self, doc: Document) -> Document:
        found = find_pii(doc.text())
        if not found:
            return doc
        warnings = [*doc.warnings, f"개인정보 의심: {describe(found)}"]
        if not self.settings.pii_mask:
            return doc.model_copy(update={"warnings": warnings})
        blocks = [
            b.model_copy(
                update={
                    "text": mask_pii(b.text),
                    "cells": tuple(mask_pii(c) for c in b.cells) if b.cells else b.cells,
                }
            )
            for b in doc.blocks
        ]
        warnings.append("개인정보를 가린 텍스트로 분석합니다 (원본은 암호화 보관)")
        return doc.model_copy(update={"blocks": blocks, "warnings": warnings})
