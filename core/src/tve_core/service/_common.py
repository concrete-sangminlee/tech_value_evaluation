"""서비스 공용: 설정, 오류, 입력 서식, 보조 함수."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import secrets
import socket
import zipfile
from datetime import UTC, date, datetime
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, Field, ValidationError
from tve_engine import ValuationInput

from ..audit import canonical_json
from ..auth import Role
from ..connectors.base import EgressPolicy
from ..connectors.public_data import PUBLIC_DATA_HOSTS
from ..reports import ReportDraft
from ..reports.models import strip_control
from ..sso import OidcConfig

T = TypeVar("T")
log = logging.getLogger("tve.service")
WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"


def _flatten(data: Any, prefix: str = "") -> dict[str, Any]:
    """중첩 입력을 경로 → 값으로 편다 (목록은 통째로 비교)."""
    if isinstance(data, dict):
        out: dict[str, Any] = {}
        for k, v in data.items():
            out.update(_flatten(v, f"{prefix}.{k}" if prefix else str(k)))
        return out
    return {prefix: data}


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


# 직무 분리 판단에 쓰는 "작성·수정" 감사 행위
AUTHOR_ACTIONS = frozenset(
    {
        "document.upload",
        "input.update",
        "proposal.accept",
        "proposal.reject",
        "report.edit",
        "report.add_sentence",
        "report.remove_sentence",
        "report.approve_section",
        "terms.update",
        "project.engagement",
        "job.enqueue",
    }
)
GATE_NODES = frozenset({"review", "approval", "issued"})

PRIVILEGED_ROLES = frozenset({Role.REVIEWER, Role.APPROVER, Role.AUDITOR, Role.ADMIN})


def _docx_external_links(data: bytes) -> set[str]:
    """DOCX 관계 파일에서 외부(TargetMode=External) 연결의 종류를 모은다. 하이퍼링크는 허용."""
    import defusedxml.ElementTree as SafeET

    kinds: set[str] = set()
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        for name in zf.namelist():
            if not name.endswith(".rels"):
                continue
            root = SafeET.fromstring(zf.read(name))
            for rel in root:
                if rel.get("TargetMode") == "External":
                    kind = (rel.get("Type") or "").rsplit("/", 1)[-1]
                    if kind != "hyperlink":
                        kinds.add(kind or "unknown")
    return kinds


MAX_SENTENCE_HISTORY = 20


def _clean_text(text: str) -> str:
    """평가자가 쓴 문장: 제어 문자 제거 (DOCX·HWPX가 열리지 않는 원인), 앞뒤 공백 정리."""
    cleaned = strip_control(text).strip()
    if not cleaned:
        raise ValueError("문장이 비어 있습니다")
    return cleaned


AGENT_NODES = {
    "extraction": "extraction",
    "patent": "tech_analysis",
    "market": "market_research",
    "finance": "business_analysis",
}
REPORT_SPECS = {
    "ip_collateral": "ip_collateral",
    "tech_transfer": "tech_transfer",
    "in_kind_contribution": "in_kind_contribution",
}
PURPOSES = {
    "ip_collateral": "IP 담보",
    "tech_transfer": "기술이전",
    "in_kind_contribution": "현물출자",
}


class Settings(BaseModel):
    database_url: str = "sqlite:///./tve-data/tve.db"
    blob_dir: str = "./tve-data/blobs"
    secret_key: str = Field(default_factory=lambda: secrets.token_hex(32))
    llm_config: str | None = None
    profile: Literal["S", "P", "A"] = "S"
    allowed_hosts: list[str] = Field(default_factory=lambda: list(PUBLIC_DATA_HOSTS))
    inline_jobs: bool = True
    secure_cookies: bool = False
    login_max_failures: int = 5
    login_lockout_seconds: int = 900
    session_idle_minutes: int = 60
    session_max_hours: int = 8
    job_stale_seconds: int = 300
    job_max_attempts: int = 3
    mfa_required_roles: list[str] = Field(
        default_factory=lambda: ["admin"], description="2단계 인증을 반드시 써야 하는 역할"
    )
    force_password_change: bool = Field(
        default=True, description="관리자가 만든·초기화한 계정은 첫 로그인 때 비밀번호 변경"
    )
    password_max_days: int | None = Field(
        default=None, description="비밀번호 만료(일). 없으면 만료 없음"
    )
    refpack_trusted_keys: str | None = Field(
        default=None, description="기준 데이터 팩 서명 공개키 (base64, 쉼표 구분)"
    )
    av_url: str | None = Field(default=None, description="백신 주소 (clamd://호스트:포트)")
    av_fail_open: bool = Field(default=False, description="백신 검사 불가 시 업로드 허용")
    pii_mask: bool = Field(default=False, description="추출 텍스트의 개인정보를 가린다")
    oidc: OidcConfig | None = Field(default=None, description="기관 통합 로그인 (OIDC)")
    retention_days: int | None = Field(
        default=None, description="프로젝트 기본 보존 기간(일). 없으면 기한 없음"
    )
    blob_key: str | None = Field(
        default=None, description="원문 파일 암호화 마스터 키 (base64, 32바이트). 운영 필수"
    )

    @classmethod
    def from_env(cls) -> Settings:
        env = os.environ
        values: dict[str, Any] = {}
        mapping = {
            "TVE_DATABASE_URL": "database_url",
            "TVE_BLOB_DIR": "blob_dir",
            "TVE_SECRET_KEY": "secret_key",
            "TVE_LLM_CONFIG": "llm_config",
            "TVE_PROFILE": "profile",
            "TVE_BLOB_KEY": "blob_key",
        }
        for var, field in mapping.items():
            if env.get(var):
                values[field] = env[var]
        if env.get("TVE_ALLOWED_HOSTS"):
            values["allowed_hosts"] = [
                h.strip() for h in env["TVE_ALLOWED_HOSTS"].split(",") if h.strip()
            ]
        if env.get("TVE_INLINE_JOBS"):
            values["inline_jobs"] = env["TVE_INLINE_JOBS"] not in ("0", "false", "False")
        for var, field in [
            ("TVE_SESSION_IDLE_MINUTES", "session_idle_minutes"),
            ("TVE_SESSION_MAX_HOURS", "session_max_hours"),
            ("TVE_JOB_STALE_SECONDS", "job_stale_seconds"),
            ("TVE_JOB_MAX_ATTEMPTS", "job_max_attempts"),
            ("TVE_RETENTION_DAYS", "retention_days"),
            ("TVE_PASSWORD_MAX_DAYS", "password_max_days"),
        ]:
            if env.get(var):
                values[field] = int(env[var])
        if "TVE_MFA_REQUIRED_ROLES" in env:
            values["mfa_required_roles"] = [
                r.strip() for r in env["TVE_MFA_REQUIRED_ROLES"].split(",") if r.strip()
            ]
        if env.get("TVE_FORCE_PASSWORD_CHANGE"):
            values["force_password_change"] = env["TVE_FORCE_PASSWORD_CHANGE"] in (
                "1",
                "true",
                "True",
            )
        if env.get("TVE_REFPACK_TRUSTED_KEYS"):
            values["refpack_trusted_keys"] = env["TVE_REFPACK_TRUSTED_KEYS"]
        if env.get("TVE_AV_URL"):
            values["av_url"] = env["TVE_AV_URL"]
        if env.get("TVE_AV_FAIL_OPEN"):
            values["av_fail_open"] = env["TVE_AV_FAIL_OPEN"] in ("1", "true", "True")
        if env.get("TVE_PII_MASK"):
            values["pii_mask"] = env["TVE_PII_MASK"] in ("1", "true", "True")
        oidc = OidcConfig.from_env()
        if oidc is not None:
            values["oidc"] = oidc
        if env.get("TVE_SECURE_COOKIES"):
            values["secure_cookies"] = env["TVE_SECURE_COOKIES"] in ("1", "true", "True")
        return cls(**values)

    def master_key(self) -> bytes | None:
        if not self.blob_key:
            return None
        import base64

        key = base64.b64decode(
            self.blob_key.strip() + "=" * (-len(self.blob_key.strip()) % 4), altchars=b"-_"
        )
        if len(key) != 32:
            raise ValueError("TVE_BLOB_KEY는 base64로 인코딩한 32바이트여야 합니다")
        return key

    def production_warnings(self) -> list[str]:
        """운영 배포 전 점검. 비어 있어야 한다 (tve-admin check)."""
        warnings = []
        if not os.environ.get("TVE_SECRET_KEY"):
            warnings.append("TVE_SECRET_KEY 미설정: 재시작하면 모든 세션이 끊깁니다")
        if not self.blob_key:
            warnings.append("TVE_BLOB_KEY 미설정: 원문 파일이 암호화되지 않습니다")
        if not self.secure_cookies:
            warnings.append("TVE_SECURE_COOKIES 미설정: HTTPS 전용 쿠키가 아닙니다")
        if self.database_url.startswith("sqlite"):
            warnings.append("SQLite 사용 중: 운영에서는 PostgreSQL을 쓰세요")
        if self.inline_jobs:
            warnings.append("TVE_INLINE_JOBS=1: 분석이 웹 요청 안에서 실행됩니다 (워커 권장)")
        return warnings

    def egress_policy(self) -> EgressPolicy:
        return EgressPolicy(enabled=self.profile != "A", allowed_hosts=self.allowed_hosts)


class NotFoundError(LookupError):
    pass


class StateError(RuntimeError):
    """현재 평가 단계에서 할 수 없는 동작."""


def input_template(name: str, valuation_date: date, purpose: str, unit: str) -> dict[str, Any]:
    """새 프로젝트의 엔진 입력 초안. 빈 값은 에이전트 제안이나 평가자 입력으로 채운다."""
    return {
        "meta": {
            "name": name,
            "valuation_date": valuation_date.isoformat(),
            "currency_unit": unit,
            "methodology": "kr-guide-2021",
            "purpose": purpose,
        },
        "economic_life": {"method": "direct", "years": None},
        "revenue": {"method": "explicit", "base_year_revenue": None, "values": []},
        "operating": {
            "cogs_ratio": None,
            "sga_ratio": None,
            "depreciation_ratio": 0.0,
            "capex_ratio": 0.0,
            "nwc_ratio": 0.0,
        },
        # 추정 첫해(평가기준일 다음 해)에 맞는 법인세율표
        "tax": {
            "method": "progressive",
            "table": "kr-corporate-tax-2026"
            if valuation_date.year + 1 >= 2026
            else "kr-corporate-tax-2023",
        },
        "contribution": {
            "industry_factor": {"value": None},
            "tech_share": None,
            "tech_strength": {"technical_scores": [], "business_scores": []},
        },
        "discount_rate": {
            "method": "wacc_buildup",
            "buildup": {
                "risk_free_rate": None,
                "beta": None,
                "market_risk_premium": None,
                "size_premium": 0.0,
                "tech_risk_premium": 0.0,
                "base_cost_of_debt": None,
                "company_size": "small",
                "debt_ratio": None,
                "marginal_tax_rate": None,
            },
        },
        "discounting": {"convention": "end_of_year"},
        "sensitivity": {},
        **(_TRANSFER_TEMPLATE if purpose == "tech_transfer" else {}),
        **(_IN_KIND_TEMPLATE if purpose == "in_kind_contribution" else {}),
    }


# 현물출자: 민감도·보수적 시나리오가 필수다 (R-IK-3)
_IN_KIND_TEMPLATE: dict[str, Any] = {
    "in_kind": {
        "contribution_amount": None,
        "route": "new_shares",
        "contributor": None,
        "company": None,
        "holding_company": False,
        "venture_company": False,
    },
    "scenarios": [
        {
            "name": "보수",
            "description": "할인율 +2%p, 매출 10% 감소",
            "overrides": {"discount_rate": {"method": "direct", "rate": None}},
        }
    ],
}


# 기술이전: 로열티공제법과 결론 방식 초안 (2021 실무가이드 Ⅳ장)
_TRANSFER_TEMPLATE: dict[str, Any] = {
    "royalty": {
        "base_rate": {
            "method": "industry_stats",
            "industry": {"industry_code": None, "q1": None, "median": None, "q3": None},
            "point": "median",
            "skipped_steps_reason": None,
        },
        "adjustment": {"scores": []},
        "pioneering_rate": 1.0,
    },
    "conclusion": {"method": "selected", "selected": "로열티공제법", "rationale": None},
}


def jsonable(data: dict[str, Any]) -> dict[str, Any]:
    """YAML에서 읽은 날짜 등을 JSON 열에 저장할 수 있는 형태로 바꾼다."""
    result: dict[str, Any] = json.loads(json.dumps(data, default=str, ensure_ascii=False))
    return result


def validation_errors(data: dict[str, Any]) -> tuple[ValuationInput | None, list[str]]:
    try:
        return ValuationInput.model_validate(data), []
    except ValidationError as exc:
        return None, [_error_line(e) for e in exc.errors()]


def _must(obj: T | None, what: str) -> T:
    if obj is None:
        raise NotFoundError(f"{what}을(를) 찾을 수 없습니다")
    return obj


_ERROR_TEXT = {
    "missing": "값이 필요합니다",
    "extra_forbidden": "이 항목은 받지 않습니다 (이름을 확인하세요)",
    "greater_than": "{gt}보다 커야 합니다",
    "greater_than_equal": "{ge} 이상이어야 합니다",
    "less_than": "{lt}보다 작아야 합니다",
    "less_than_equal": "{le} 이하여야 합니다",
    "float_parsing": "숫자가 아닙니다",
    "float_type": "숫자가 아닙니다",
    "int_parsing": "정수가 아닙니다",
    "int_type": "정수가 아닙니다",
    "int_from_float": "정수여야 합니다",
    "finite_number": "유한한 숫자여야 합니다",
    "bool_parsing": "예/아니오 값이 아닙니다",
    "date_parsing": "날짜 형식이 아닙니다 (YYYY-MM-DD)",
    "date_from_datetime_parsing": "날짜 형식이 아닙니다 (YYYY-MM-DD)",
    "date_type": "날짜 형식이 아닙니다 (YYYY-MM-DD)",
    "list_type": "목록이어야 합니다",
    "dict_type": "항목 묶음이어야 합니다",
    "string_type": "글자여야 합니다",
    "string_too_short": "{min_length}자 이상 입력하세요",
    "too_short": "{min_length}개 이상 필요합니다",
    "too_long": "{max_length}개 이하여야 합니다",
    "literal_error": "다음 중 하나여야 합니다: {expected}",
    "enum": "다음 중 하나여야 합니다: {expected}",
}


def _error_line(e: Any) -> str:
    """입력 검증 오류를 평가자가 읽을 수 있는 한국어로 (위치: 내용)."""
    where = ".".join(str(p) for p in e["loc"]) or "(전체)"
    template = _ERROR_TEXT.get(str(e.get("type")))
    if template is not None:
        try:
            return f"{where}: {template.format(**(e.get('ctx') or {}))}"
        except (KeyError, IndexError):
            pass
    return f"{where}: {str(e['msg']).removeprefix('Value error, ')}"


class ProjectView(BaseModel):
    id: str
    name: str
    purpose: str
    valuation_date: date
    created_by: str
    graph: list[dict[str, Any]]
    locked: bool
    progress: tuple[int, int] = (0, 0)  # (끝난 단계, 셀 단계) — 건너뛴 선택 단계는 빼고 센다
    documents: int
    proposals: int
    findings: int
    retain_until: date | None = None
    revision_of: str | None = None
    revision: int = 1


def _qr_data_uri(text: str) -> str:
    """QR 코드 SVG (data URI). 키가 외부 서비스로 나가지 않게 서버에서 그린다."""
    import segno

    return str(segno.make(text, error="m").svg_data_uri(scale=4, border=2))


def _carry_over(old: ReportDraft, new: ReportDraft, *, keep_approvals: bool) -> ReportDraft:
    """보고서를 다시 만들 때 평가자가 쓰거나 고친 문장을 잃지 않는다.

    평가자 손을 탄 섹션(직접 쓴 문장·고친 문장·지운 문장이 있음)은 이전 문장을 그대로 쓴다. 숫자는
    자리표시자라서 새 산정 결과로 다시 채워진다. 표는 새로 만든 것을 쓴다. 승인 표시는 같은
    산정 결과로 다시 만들 때만 유지한다 (숫자가 바뀌면 다시 확인해야 한다).

    이어받은 문장이 인용한 근거도 함께 옮긴다. 새 문장의 id는 이전 초안의 id와 겹치지 않게
    한다: 겹치면 이전 화면에서 보낸 수정·삭제가 다른 문장에 닿는다.
    """
    before = {sec.id: sec for sec in old.sections}
    removed_in = {r.section_id for r in old.removed}
    taken = {x.id: (sec.id, x.text) for sec, x in old.sentences()}
    taken.update({r.id: (r.section_id, r.text) for r in old.removed})
    sections = []
    for sec in new.sections:
        prev = before.get(sec.id)
        touched = prev is not None and (
            sec.id in removed_in
            or any(x.origin == "evaluator" or x.previous for x in prev.sentences)
        )
        update: dict[str, Any] = {}
        if touched:
            assert prev is not None
            update["sentences"] = [x.model_copy() for x in prev.sentences]
        else:
            update["sentences"] = [
                x.model_copy(update={"id": f"s{secrets.token_hex(4)}"})
                if x.id in taken and taken[x.id] != (sec.id, x.text)
                else x
                for x in sec.sentences
            ]
        if prev is not None and keep_approvals and prev.approved:
            update["approved"] = True
        sections.append(sec.model_copy(update=update))
    removed = [r.model_copy() for r in old.removed]
    known = {**old.evidence, **new.evidence}
    cited = {e for sec in sections for x in sec.sentences for e in x.evidence_ids}
    evidence = {eid: known[eid] for eid in known if eid in cited}
    return new.model_copy(update={"sections": sections, "removed": removed, "evidence": evidence})


def _report_sha(draft: ReportDraft) -> str:
    """점검표가 어느 보고서 내용에 대한 것인지 묶는 해시."""
    return hashlib.sha256(canonical_json(draft.model_dump(mode="json")).encode()).hexdigest()
