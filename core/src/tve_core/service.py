"""평가 서비스: 프로젝트 생성부터 발행까지의 모든 동작.

모든 동작은 권한 확인 → 평가 그래프 갱신 → 감사 로그 순서로 처리한다. API와 화면은
이 서비스만 호출한다.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import secrets
import socket
import threading
import time
import zipfile
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, TypeVar, cast

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import delete, select
from tve_engine import ValuationInput, evaluate_full
from tve_engine.models import ValuationResult
from tve_engine.reference import ReferenceStore, ReferenceTable
from tve_engine.xlsx import export_xlsx

from .agents.context import AgentContext
from .agents.proposals import Finding, Proposal, apply_proposals
from .agents.registry import ANALYSIS_ORDER, run_analysis
from .archive import ArchiveHit, ArchiveQuery
from .archive import entry_from as archive_entry
from .archive import search as archive_search
from .audit import AuditEvent, canonical_json
from .auth import AuthorizationError, Role, User, hash_password, require, verify_password
from .confidential import ConfidentialTerms
from .connectors.base import EgressPolicy
from .connectors.public_data import PUBLIC_DATA_HOSTS
from .documents import Document, ingest
from .documents.safety import check_size, check_zip
from .engagement import Assessor, Engagement, EngagementDefaults
from .evidence.models import CitationCheck, CitationStatus, Evidence, Reliability, SourceType
from .graph import GraphLockedError, NodeStatus, ValuationGraph
from .institution import InstitutionProfile
from .llm.gateway import Gateway, GatewayConfig
from .policy import (
    HISTORY,
    hash_recovery,
    new_recovery_codes,
    new_totp_secret,
    otpauth_uri,
    password_problems,
    seal,
    unseal,
    verify_totp,
)
from .quality import (
    DEFAULT_CHECKLIST,
    Checklist,
    ItemResult,
    QualityReview,
    parse_checklist,
    parse_checklist_text,
    problems_for_pass,
)
from .refpack import parse_table, read_pack, trusted_keys
from .reports import ReportDraft, ReportSpec, Sentence, build_report, check_report, render_docx
from .reports.builder import apply_engagement
from .reports.models import Signature, strip_control
from .reports.qa import QaReport, Severity
from .scanning import ClamdScanner, Scanner, describe, find_injection, find_pii, mask_pii
from .security import DataClass
from .sso import OidcConfig
from .storage import (
    AuthFailureRow,
    BlobStore,
    Database,
    DbAuditLog,
    DocumentRow,
    JobRow,
    ProjectRow,
    RecordRow,
    ReferenceRow,
    ReportRow,
    SessionRow,
    SettingRow,
    UserRow,
    ValuationRow,
    now,
)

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


class _Heartbeat:
    """작업을 처리하는 동안 주기적으로 하트비트를 남긴다 (워커 비정상 종료 탐지용)."""

    def __init__(self, service: ProjectService, job_id: int, interval: float | None = None) -> None:
        self.service, self.job_id = service, job_id
        self.interval = interval or max(1.0, service.settings.job_stale_seconds / 5)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.service.heartbeat(self.job_id)
            except Exception:  # 하트비트 실패가 작업을 멈추지는 않는다
                log.warning("heartbeat failed", extra={"job_id": self.job_id})

    def __enter__(self) -> _Heartbeat:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=5)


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
        if "TVE_SECRET_KEY" not in os.environ:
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


def _report_no(row: ProjectRow, issued_at: datetime) -> str:
    """보고서 번호: 발행연도-프로젝트-판. 기관 번호 체계가 있으면 양식에서 바꾼다 [확인]."""
    return f"TVE-{issued_at:%Y}-{row.id.removeprefix('prj_')[:6].upper()}-{row.revision or 1:02d}"


def _carry_over(old: ReportDraft, new: ReportDraft, *, keep_approvals: bool) -> ReportDraft:
    """보고서를 다시 만들 때 평가자가 쓰거나 고친 문장을 잃지 않는다.

    평가자 손을 탄 섹션(직접 쓴 문장 또는 고친 문장이 있음)은 이전 문장을 그대로 쓴다. 숫자는
    자리표시자라서 새 산정 결과로 다시 채워진다. 표는 새로 만든 것을 쓴다. 승인 표시는 같은
    산정 결과로 다시 만들 때만 유지한다 (숫자가 바뀌면 다시 확인해야 한다).
    """
    before = {sec.id: sec for sec in old.sections}
    sections = []
    for sec in new.sections:
        prev = before.get(sec.id)
        touched = prev is not None and any(
            x.origin == "evaluator" or x.previous for x in prev.sentences
        )
        update: dict[str, Any] = {}
        if touched:
            assert prev is not None
            update["sentences"] = [x.model_copy() for x in prev.sentences]
        if prev is not None and keep_approvals and prev.approved:
            update["approved"] = True
        sections.append(sec.model_copy(update=update) if update else sec)
    return new.model_copy(update={"sections": sections})


def _report_sha(draft: ReportDraft) -> str:
    """점검표가 어느 보고서 내용에 대한 것인지 묶는 해시."""
    return hashlib.sha256(canonical_json(draft.model_dump(mode="json")).encode()).hexdigest()


class ProjectService:
    def __init__(
        self,
        settings: Settings,
        *,
        gateway: Gateway | None = None,
        transport: Any | None = None,
    ) -> None:
        self.settings = settings
        if settings.database_url.startswith("sqlite:///"):
            Path(settings.database_url.removeprefix("sqlite:///")).parent.mkdir(
                parents=True, exist_ok=True
            )
        self.db = Database(settings.database_url)
        self.blobs = BlobStore(settings.blob_dir, settings.master_key())
        self.audit = DbAuditLog(self.db)
        if gateway is None and settings.llm_config:
            gateway = Gateway(GatewayConfig.load(settings.llm_config), audit=self.audit)
        if gateway is not None:
            gateway.audit = self.audit  # LLM 호출도 같은 감사 체인에 남긴다
        self.gateway = gateway
        self.transport = transport
        self.scanner: Scanner | None = (
            ClamdScanner.from_url(settings.av_url) if settings.av_url else None
        )

    # ------------------------------------------------------------------ 사용자

    def create_user(
        self,
        username: str,
        display_name: str,
        password: str,
        roles: list[Role],
        *,
        by: User | None = None,
    ) -> User:
        with self.db.session() as s, s.begin():
            has_users = s.scalars(select(UserRow).limit(1)).first() is not None
            if has_users:
                if by is None:
                    raise AuthorizationError("관리자만 사용자를 만들 수 있습니다")
                require(by, Role.ADMIN)
            if s.scalars(select(UserRow).where(UserRow.username == username)).first():
                raise ValueError(f"이미 있는 사용자입니다: {username}")
            problems = password_problems(password, username)
            if problems:
                raise ValueError("비밀번호 규칙: " + "; ".join(problems))
            s.add(
                UserRow(
                    username=username,
                    display_name=display_name,
                    password_hash=hash_password(password),
                    roles=[r.value for r in roles],
                    password_changed_at=now(),
                    # 관리자가 정해 준 임시 비밀번호는 첫 로그인 때 바꾸게 한다
                    must_change_password=bool(by) and self.settings.force_password_change,
                )
            )
        self.audit.append(
            by.actor if by else "system:bootstrap",
            "user.create",
            None,
            {"username": username, "roles": [r.value for r in roles]},
        )
        return User(username=username, display_name=display_name, roles=roles)

    def _failure_key(self, kind: str, username: str) -> str:
        if kind == "login":
            return "login:" + hashlib.sha256(username.encode()).hexdigest()[:40]
        return f"{kind}:{username}"[:128]

    def _recent_failures(self, key: str) -> int:
        since = now() - timedelta(seconds=self.settings.login_lockout_seconds)
        with self.db.session() as s:
            rows = s.scalars(
                select(AuthFailureRow.id).where(
                    AuthFailureRow.key == key, AuthFailureRow.at >= since
                )
            )
            return len(list(rows))

    def _record_failure(self, key: str) -> None:
        cutoff = now() - timedelta(seconds=max(self.settings.login_lockout_seconds, 86400))
        with self.db.session() as s, s.begin():
            s.add(AuthFailureRow(key=key, at=now()))
            s.execute(delete(AuthFailureRow).where(AuthFailureRow.at < cutoff))

    def _clear_failures(self, key: str) -> None:
        with self.db.session() as s, s.begin():
            s.execute(delete(AuthFailureRow).where(AuthFailureRow.key == key))

    def _login_actor(self, username: str, exists: bool) -> str:
        # 없는 아이디는 원문을 남기지 않는다
        # (아이디 칸에 잘못 친 비밀번호가 감사 로그에 영구히 남는 것 방지)
        if exists:
            return f"user:{username}"
        return "unknown:" + hashlib.sha256(username.encode()).hexdigest()[:16]

    def authenticate(self, username: str, password: str) -> User | None:
        """로그인. 연속 실패가 한도를 넘으면 일정 시간 잠근다 (DB 기록, 모든 워커 공통).

        통합 로그인(SSO)에 연결된 계정은 로컬 비밀번호로 로그인할 수 없다 (2단계 인증 우회 방지).
        관리자가 연결을 풀면 다시 쓸 수 있다.
        """
        key = self._failure_key("login", username)
        with self.db.session() as s:
            row = s.scalars(select(UserRow).where(UserRow.username == username)).first()
            exists = row is not None
            sso_bound = bool(row is not None and row.sso_subject)
            ok = row is not None and row.active and verify_password(password, row.password_hash)
        actor = self._login_actor(username, exists)
        if self._recent_failures(key) >= self.settings.login_max_failures:
            self.audit.append(actor, "auth.locked", None, {})
            return None
        if ok and sso_bound:
            self.audit.append(actor, "auth.local_blocked", None, {"reason": "sso_bound"})
            self._record_failure(key)
            return None
        self.audit.append(actor, "auth.login" if ok else "auth.failed", None, {})
        if ok:
            self._clear_failures(key)
            return self.get_user(username)
        self._record_failure(key)
        return None

    def is_locked(self, username: str) -> bool:
        return self._recent_failures(self._failure_key("login", username)) >= (
            self.settings.login_max_failures
        )

    def is_sso_bound(self, username: str) -> bool:
        with self.db.session() as s:
            row = s.scalars(select(UserRow).where(UserRow.username == username)).first()
            return bool(row is not None and row.sso_subject)

    def get_user(self, username: str) -> User:
        with self.db.session() as s:
            row = s.scalars(select(UserRow).where(UserRow.username == username)).first()
            if row is None or not row.active:
                raise NotFoundError(f"사용자를 찾을 수 없습니다: {username}")
            return User(
                username=row.username,
                display_name=row.display_name,
                roles=[Role(r) for r in row.roles],
            )

    def has_users(self) -> bool:
        with self.db.session() as s:
            return s.scalars(select(UserRow).limit(1)).first() is not None

    # ------------------------------------------------------------------ 계정 보안

    def _mfa_master(self) -> bytes:
        return (
            self.settings.master_key() or hashlib.sha256(self.settings.secret_key.encode()).digest()
        )

    def _user_row(self, s: Any, username: str) -> UserRow:
        row = s.scalars(select(UserRow).where(UserRow.username == username)).first()
        if row is None:
            raise NotFoundError(f"사용자를 찾을 수 없습니다: {username}")
        return row  # type: ignore[no-any-return]

    def login(self, username: str, password: str) -> tuple[User | None, str]:
        """비밀번호 확인. 결과: ok(바로 로그인), mfa(2단계 인증 필요), invalid, locked."""
        user = self.authenticate(username, password)
        if user is None:
            return None, "locked" if self.is_locked(username) else "invalid"
        with self.db.session() as s:
            mfa = self._user_row(s, username).mfa_enabled
        return user, "mfa" if mfa else "ok"

    def verify_second_factor(self, username: str, code: str) -> bool:
        """TOTP 코드(재사용 불가) 또는 1회용 복구 코드 확인."""
        key = self._failure_key("mfa", username)
        if self._recent_failures(key) >= self.settings.login_max_failures:
            self.audit.append(f"user:{username}", "auth.mfa_locked", None, {})
            return False
        ok, method = False, "totp"
        with self.db.session() as s, s.begin():
            row = self._user_row(s, username)
            if row.mfa_enabled and row.mfa_secret:
                step = verify_totp(unseal(row.mfa_secret, self._mfa_master()), code)
                if step is not None and (row.mfa_last_step is None or step > row.mfa_last_step):
                    row.mfa_last_step, ok = step, True
                elif step is None and hash_recovery(code) in (row.recovery_codes or []):
                    row.recovery_codes = [c for c in row.recovery_codes if c != hash_recovery(code)]
                    ok, method = True, "recovery"
        self.audit.append(
            f"user:{username}", "auth.mfa" if ok else "auth.mfa_failed", None, {"method": method}
        )
        if ok:
            self._clear_failures(key)
        else:
            self._record_failure(key)
        return ok

    def mfa_begin(self, user: User) -> tuple[str, str]:
        """2단계 인증 등록 시작: 새 비밀값과 인증 앱용 URI (확인 전에는 켜지지 않는다)."""
        secret = new_totp_secret()
        with self.db.session() as s, s.begin():
            row = self._user_row(s, user.username)
            if row.mfa_enabled:
                raise StateError("이미 2단계 인증을 쓰고 있습니다")
            row.mfa_secret = seal(secret, self._mfa_master())
        return secret, otpauth_uri(secret, user.username)

    def mfa_pending(self, user: User) -> dict[str, str] | None:
        """등록을 시작했지만 아직 확인하지 않은 2단계 인증 (인증 앱에 넣을 키·주소).
        코드를 잘못 넣어도 같은 키로 다시 시도할 수 있다."""
        with self.db.session() as s:
            row = self._user_row(s, user.username)
            if row.mfa_enabled or not row.mfa_secret:
                return None
            secret = unseal(row.mfa_secret, self._mfa_master())
        uri = otpauth_uri(secret, user.username)
        return {"secret": secret, "uri": uri, "qr": _qr_data_uri(uri)}

    def mfa_confirm(self, user: User, code: str) -> list[str]:
        """인증 앱 코드로 등록을 마친다. 복구 코드(한 번만 보여 줌)를 돌려준다."""
        codes = new_recovery_codes()
        with self.db.session() as s, s.begin():
            row = self._user_row(s, user.username)
            if not row.mfa_secret or row.mfa_enabled:
                raise StateError("먼저 2단계 인증 등록을 시작하세요")
            step = verify_totp(unseal(row.mfa_secret, self._mfa_master()), code)
            if step is None:
                raise ValueError("코드가 맞지 않습니다. 인증 앱의 현재 코드를 넣으세요")
            row.mfa_enabled, row.mfa_last_step = True, step
            row.recovery_codes = [hash_recovery(c) for c in codes]
        self.audit.append(user.actor, "mfa.enable", None, {})
        return codes

    def mfa_reset(self, by: User, username: str) -> None:
        """관리자가 2단계 인증을 초기화한다 (기기 분실 등). 세션도 끊는다."""
        require(by, Role.ADMIN)
        with self.db.session() as s, s.begin():
            row = self._user_row(s, username)
            row.mfa_enabled, row.mfa_secret, row.recovery_codes = False, None, []
        self.audit.append(by.actor, "mfa.reset", None, {"user": username})
        self.revoke_sessions(by, username, "2단계 인증 초기화")

    def change_password(self, user: User, current: str, new: str) -> None:
        with self.db.session() as s:
            row = self._user_row(s, user.username)
            if not verify_password(current, row.password_hash):
                raise ValueError("현재 비밀번호가 맞지 않습니다")
        self._set_password(user.username, new, by=user, must_change=False)

    def reset_password(self, by: User, username: str, temporary: str) -> None:
        """관리자가 임시 비밀번호로 초기화한다. 첫 로그인 때 바꾸게 하고 세션을 끊는다."""
        require(by, Role.ADMIN)
        self._set_password(
            username, temporary, by=by, must_change=self.settings.force_password_change
        )
        self.revoke_sessions(by, username, "비밀번호 초기화")

    def _set_password(self, username: str, new: str, *, by: User, must_change: bool) -> None:
        with self.db.session() as s, s.begin():
            row = self._user_row(s, username)
            history = [*(row.password_history or []), row.password_hash]
            problems = password_problems(new, username, history)
            if problems:
                raise ValueError("비밀번호 규칙: " + "; ".join(problems))
            row.password_hash = hash_password(new)
            row.password_history = history[-HISTORY:]
            row.password_changed_at = now()
            row.must_change_password = must_change
        self.audit.append(
            by.actor,
            "password.change",
            None,
            {"user": username, "by_admin": by.username != username},
        )

    def sso_login(
        self, claims: dict[str, Any], username_claim: str, *, auto_link: bool = False
    ) -> User:
        """검증된 OIDC 클레임으로 계정을 찾는다. 계정은 관리자가 미리 만들어 둬야 한다.

        계정은 IdP 식별자(iss|sub)로만 찾는다. 관리자가 미리 연결하거나(`link_sso`),
        auto_link를 켠 경우에만 첫 로그인 때 username_claim으로 연결한다. 이 값은 IdP에서
        바뀔 수 있어, 검토·승인·감사·관리자 역할 계정은 자동 연결하지 않는다.
        """
        subject = f"{claims['iss']}|{claims['sub']}"
        with self.db.session() as s, s.begin():
            row = s.scalars(select(UserRow).where(UserRow.sso_subject == subject)).first()
            if row is None:
                username = str(claims.get(username_claim) or "")
                cand = (
                    s.scalars(select(UserRow).where(UserRow.username == username)).first()
                    if auto_link and username
                    else None
                )
                privileged = {r.value for r in PRIVILEGED_ROLES}
                if cand is None or cand.sso_subject is not None or privileged & set(cand.roles):
                    self.audit.append(
                        f"sso:{subject}",
                        "auth.sso_unknown",
                        None,
                        {"username_len": len(username)},
                    )
                    raise AuthorizationError(
                        "워크벤치 계정에 연결되지 않은 통합 로그인입니다. 관리자에게 이 식별자로 "
                        f"계정 연결을 요청하세요: {subject}"
                    )
                cand.sso_subject = subject
                row = cand
                self.audit.append(
                    f"user:{row.username}", "auth.sso_link", None, {"issuer": claims["iss"]}
                )
            if not row.active:
                raise AuthorizationError("비활성 계정입니다")
            username = row.username
        self.audit.append(f"user:{username}", "auth.sso", None, {"issuer": claims["iss"]})
        return self.get_user(username)

    def link_sso(self, by: User, username: str, subject: str | None) -> None:
        """관리자가 계정에 IdP 식별자(iss|sub)를 연결하거나 푼다. 연결된 계정은 로컬 비밀번호
        로그인이 막힌다."""
        require(by, Role.ADMIN)
        if subject is not None:
            subject = subject.strip()
            if "|" not in subject or len(subject) > 255:
                raise ValueError("식별자는 '발급자|sub' 형식이어야 합니다")
        with self.db.session() as s, s.begin():
            row = self._user_row(s, username)
            if subject is not None:
                other = s.scalars(select(UserRow).where(UserRow.sso_subject == subject)).first()
                if other is not None and other.username != username:
                    raise ValueError("이미 다른 계정에 연결된 식별자입니다")
            row.sso_subject = subject or None
        self.audit.append(
            by.actor, "user.sso_link" if subject else "user.sso_unlink", None, {"user": username}
        )
        if subject:
            self.revoke_sessions(by, username, "통합 로그인 연결")

    def account_actions(self, user: User) -> list[str]:
        """로그인 후 먼저 해야 할 일: change_password, enroll_mfa."""
        actions = []
        with self.db.session() as s:
            row = self._user_row(s, user.username)
            expired = False
            if self.settings.password_max_days and row.password_changed_at is not None:
                age = now() - _utc(row.password_changed_at)
                expired = age > timedelta(days=self.settings.password_max_days)
            if (row.must_change_password or expired) and not row.sso_subject:
                actions.append("change_password")
            required = set(self.settings.mfa_required_roles) & set(row.roles)
            if required and not row.mfa_enabled and not row.sso_subject:
                actions.append("enroll_mfa")
        return actions

    def rotate_master_key(self, by: User, new_key_b64: str) -> dict[str, int]:
        """마스터 키 교체: 프로젝트 데이터 키를 다시 감싸고 2단계 인증 비밀값을 다시 봉인한다.

        원문 파일은 다시 암호화하지 않는다 (데이터 키가 그대로이므로). 끝나면 TVE_BLOB_KEY를 새
        값으로 바꾸고 재시작해야 한다.
        """
        require(by, Role.ADMIN)
        new = Settings(blob_key=new_key_b64).master_key()
        if new is None:
            raise ValueError("새 마스터 키가 필요합니다")
        old_master = self._mfa_master()
        staged = self.blobs.rewrap(new)
        with self.db.session() as s, s.begin():
            rows = list(s.scalars(select(UserRow).where(UserRow.mfa_secret.is_not(None))))
            for row in rows:
                assert row.mfa_secret is not None
                row.mfa_secret = seal(unseal(row.mfa_secret, old_master), new)
            self.blobs.commit_rewrap(staged, new)
        self.settings = self.settings.model_copy(update={"blob_key": new_key_b64})
        result = {"projects": len(staged), "mfa_secrets": len(rows)}
        self.audit.append(by.actor, "key.rotate", None, result)
        return result

    def list_users(self, by: User) -> list[dict[str, Any]]:
        require(by, Role.ADMIN)
        with self.db.session() as s:
            return [
                {
                    "username": r.username,
                    "display_name": r.display_name,
                    "roles": [Role(x).label for x in r.roles],
                    "role_values": list(r.roles),
                    "active": r.active,
                    "mfa": r.mfa_enabled,
                    "sso": bool(r.sso_subject),
                    "must_change": r.must_change_password,
                }
                for r in s.scalars(select(UserRow).order_by(UserRow.username))
            ]

    def set_user_roles(self, by: User, username: str, roles: list[Role]) -> None:
        """역할을 바꾼다. 마지막 활성 관리자의 관리자 역할은 뺄 수 없다."""
        require(by, Role.ADMIN)
        if not roles:
            raise ValueError("역할을 하나 이상 고르세요")
        with self.db.session() as s, s.begin():
            row = self._user_row(s, username)
            before = list(row.roles)
            new = [r.value for r in roles]
            if Role.ADMIN.value in before and Role.ADMIN.value not in new:
                self._keep_an_admin(s, username)
            row.roles = new
        self.revoke_sessions(by, username, "역할 변경")
        self.audit.append(
            by.actor, "user.roles", None, {"user": username, "before": before, "after": new}
        )

    def set_user_active(self, by: User, username: str, active: bool) -> None:
        """계정을 비활성화(퇴사·휴직)하거나 되살린다. 기록은 지우지 않는다."""
        require(by, Role.ADMIN)
        if not active and username == by.username:
            raise ValueError("자기 계정은 비활성화할 수 없습니다")
        with self.db.session() as s, s.begin():
            row = self._user_row(s, username)
            if not active and Role.ADMIN.value in row.roles:
                self._keep_an_admin(s, username)
            row.active = active
        if not active:
            self.revoke_sessions(by, username, "계정 비활성화")
        self.audit.append(by.actor, "user.active", None, {"user": username, "active": active})

    @staticmethod
    def _keep_an_admin(s: Any, losing: str) -> None:
        others = [
            r
            for r in s.scalars(select(UserRow).where(UserRow.active.is_(True)))
            if r.username != losing and Role.ADMIN.value in r.roles
        ]
        if not others:
            raise ValueError("활성 관리자가 한 명은 있어야 합니다")

    def account(self, user: User) -> dict[str, Any]:
        with self.db.session() as s:
            row = self._user_row(s, user.username)
            return {
                "mfa_enabled": row.mfa_enabled,
                "mfa_pending": bool(row.mfa_secret) and not row.mfa_enabled,
                "recovery_left": len(row.recovery_codes or []),
                "password_changed_at": _utc(row.password_changed_at)
                if row.password_changed_at
                else None,
                "sso": bool(row.sso_subject),
            }

    # ------------------------------------------------------------------ 프로젝트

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
                    input_draft=input_template(name, valuation_date, purpose, currency_unit),
                    members=[user.username],
                    # 기관 기본 문구를 복사한다: 나중에 기관 문구를 바꿔도 이 평가는 바뀌지 않는다
                    engagement=Engagement.for_purpose(
                        purpose, self.engagement_defaults()
                    ).model_dump(mode="json"),
                    retain_until=(
                        date.today() + timedelta(days=self.settings.retention_days)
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
        """
        row = s.get(ProjectRow, pid)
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

    def search_archive(self, user: User, query: ArchiveQuery) -> list[ArchiveHit]:
        """기관 안의 과거 평가 검색. 이 사용자가 볼 수 있는 프로젝트만 대상이다."""
        reviewers = {Role.REVIEWER, Role.APPROVER, Role.AUDITOR, Role.ADMIN}
        sees_all = bool(reviewers & set(user.roles))
        entries = []
        with self.db.session() as s:
            for row in s.scalars(select(ProjectRow)):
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
        graph = ValuationGraph.for_purpose(row.purpose, row.graph)
        stale = graph.mark(node, status, by=user.username, note=note)
        row.graph = graph.dump()
        self.audit.append(
            user.actor,
            "graph.update",
            row.id,
            {"node": node, "status": status.value, "stale": stale},
        )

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
            row = s.get(ProjectRow, pid)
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

    # ------------------------------------------------------------------ 세션

    def create_session(self, username: str, client: str | None = None) -> str:
        """로그인 세션을 만든다. 돌려주는 토큰은 쿠키에만 두고 DB에는 해시만 저장한다."""
        token = secrets.token_urlsafe(32)
        with self.db.session() as s, s.begin():
            s.add(
                SessionRow(
                    id=_token_hash(token),
                    username=username,
                    expires_at=now() + timedelta(hours=self.settings.session_max_hours),
                    client=(client or "")[:256] or None,
                )
            )
        return token

    def resolve_session(self, token: str | None) -> User | None:
        """세션 토큰 → 사용자. 만료·유휴 초과·강제 종료·비활성 계정이면 None."""
        if not token:
            return None
        current = now()
        with self.db.session() as s, s.begin():
            row = s.get(SessionRow, _token_hash(token))
            if row is None or row.revoked_at is not None:
                return None
            idle = timedelta(minutes=self.settings.session_idle_minutes)
            if _utc(row.expires_at) < current or _utc(row.last_seen_at) + idle < current:
                row.revoked_at = current
                return None
            user = s.scalars(select(UserRow).where(UserRow.username == row.username)).first()
            if user is None or not user.active:
                row.revoked_at = current
                return None
            row.last_seen_at = current
            username = row.username
        return self.get_user(username)

    def end_session(self, token: str | None) -> None:
        if not token:
            return
        with self.db.session() as s, s.begin():
            row = s.get(SessionRow, _token_hash(token))
            if row is None or row.revoked_at is not None:
                return
            row.revoked_at = now()
            username = row.username
        self.audit.append(f"user:{username}", "auth.logout", None, {})

    def revoke_sessions(self, by: User | None, username: str, reason: str) -> int:
        """사용자의 모든 세션을 끊는다 (관리자 또는 본인, 비밀번호 변경 시 자동)."""
        if by is not None and by.username != username:
            require(by, Role.ADMIN)
        with self.db.session() as s, s.begin():
            rows = s.scalars(
                select(SessionRow).where(
                    SessionRow.username == username, SessionRow.revoked_at.is_(None)
                )
            ).all()
            for row in rows:
                row.revoked_at = now()
        actor = by.actor if by else "system"
        self.audit.append(
            actor, "session.revoke", None, {"user": username, "count": len(rows), "reason": reason}
        )
        return len(rows)

    def active_sessions(self, user: User) -> list[dict[str, Any]]:
        require(user, Role.ADMIN)
        current = now()
        idle = timedelta(minutes=self.settings.session_idle_minutes)
        with self.db.session() as s:
            rows = s.scalars(
                select(SessionRow)
                .where(SessionRow.revoked_at.is_(None))
                .order_by(SessionRow.last_seen_at.desc())
            ).all()
            return [
                {
                    "username": r.username,
                    "created_at": _utc(r.created_at),
                    "last_seen_at": _utc(r.last_seen_at),
                    "client": r.client,
                }
                for r in rows
                if _utc(r.expires_at) >= current and _utc(r.last_seen_at) + idle >= current
            ]

    # ------------------------------------------------------------------ 보존 기간

    def set_retention(self, user: User, pid: str, until: date | None) -> None:
        require(user, Role.ADMIN)
        if until is not None and until < date.today():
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
        today = on or date.today()
        with self.db.session() as s:
            rows = s.scalars(
                select(ProjectRow).where(
                    ProjectRow.retain_until.is_not(None), ProjectRow.retain_until < today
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

    # ------------------------------------------------------------------ 기준표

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

    # ------------------------------------------------------------------ 보고서 양식·개정판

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

    def members(self, user: User, pid: str) -> list[str]:
        with self.db.session() as s:
            return list(self._row(s, user, pid).members or [])

    def set_member(self, user: User, pid: str, username: str, add: bool) -> list[str]:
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
                if username not in members:
                    members.append(username)
            else:
                if username == row.created_by:
                    raise ValueError("작성자는 참여자에서 뺄 수 없습니다")
                members = [m for m in members if m != username]
            row.members = members
        self.audit.append(
            user.actor,
            "project.member_add" if add else "project.member_remove",
            pid,
            {"user": username},
        )
        return members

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
            existing = s.scalars(select(ProjectRow.id).where(ProjectRow.revision_of == pid)).first()
            if existing is not None:
                # 같은 판에서 개정판이 갈라지면 어느 쪽이 최신인지 알 수 없다
                raise StateError(
                    f"이 판의 개정판({existing})이 이미 있습니다. 개정판에서 이어서 작업하세요"
                )
            s.add(
                ProjectRow(
                    id=new_pid,
                    name=f"{source['name']} (개정 {source['revision']})",
                    purpose=source["purpose"],
                    valuation_date=source["valuation_date"],
                    created_by=user.username,
                    graph=graph.dump(),
                    input_draft=source["input"],
                    input_notes=source["notes"],
                    engagement=source["engagement"],
                    confidential_terms=source["terms"],
                    members=[user.username],
                    retain_until=source["retain_until"],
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

    # ------------------------------------------------------------------ 기관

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
            "in_kind_qualification": q.label if q is not None else "(해당 자격 없음)",
        }

    # ------------------------------------------------------------------ 문서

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
        key = self.blobs.put(data, namespace=pid)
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

    # ------------------------------------------------------------------ 분석

    def _records(self, s: Any, pid: str, kind: str) -> list[dict[str, Any]]:
        rows = s.scalars(
            select(RecordRow)
            .where(RecordRow.project_id == pid, RecordRow.kind == kind)
            .order_by(RecordRow.id)
        )
        return [r.data for r in rows]

    def proposals(self, user: User, pid: str) -> list[Proposal]:
        with self.db.session() as s:
            self._row(s, user, pid)
            return [Proposal.model_validate(d) for d in self._records(s, pid, "proposal")]

    def findings(self, user: User, pid: str) -> list[Finding]:
        with self.db.session() as s:
            self._row(s, user, pid)
            return [Finding.model_validate(d) for d in self._records(s, pid, "finding")]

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

    def run_analysis(self, user: User, pid: str, agents: list[str] | None = None) -> int:
        require(user, Role.EVALUATOR)
        agents = agents or list(ANALYSIS_ORDER)
        unknown = [a for a in agents if a not in AGENT_NODES]
        if unknown:
            raise ValueError(f"알 수 없는 에이전트: {unknown}")
        return self.enqueue(user, pid, "analysis", {"agents": agents})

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

    # ------------------------------------------------------------------ 제안·입력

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
            row.input_draft = data
            self._unconfirm(s, row, user, "입력 수정")
        _, errors = validation_errors(data)
        self.audit.append(user.actor, "input.update", pid, {"valid": not errors})
        return errors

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
        """잘못 올린 자료를 지운다. 그 자료를 인용한 근거도 지우고 AI 분석은 다시 해야 한다."""
        require(user, Role.EVALUATOR)
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid, write=True)
            if self._graph(row).locked:
                raise StateError("발행된 평가의 자료는 지울 수 없습니다")
            doc = self._document_row(s, pid, doc_id)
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
    def _document_row(s: Any, pid: str, doc_id: str) -> DocumentRow:
        row = s.scalars(
            select(DocumentRow).where(DocumentRow.project_id == pid, DocumentRow.doc_id == doc_id)
        ).first()
        if row is None:
            raise NotFoundError(f"문서를 찾을 수 없습니다: {doc_id}")
        return cast(DocumentRow, row)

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

    # ------------------------------------------------------------------ 가치 산정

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

    # ------------------------------------------------------------------ 보고서

    def _spec(self, purpose: str) -> ReportSpec:
        return ReportSpec.builtin(REPORT_SPECS.get(purpose, "ip_collateral"))

    def build_report(self, user: User, pid: str) -> tuple[ReportDraft, QaReport]:
        require(user, Role.EVALUATOR)
        latest = self.latest_valuation(user, pid)
        with self.db.session() as s:
            row = self._row(s, user, pid, write=True)
            graph = self._graph(row)
            purpose = row.purpose
        if latest is None or graph.status("valuation") != NodeStatus.DONE:
            raise StateError("가치 산정을 먼저 실행하세요")
        vid, inp, result = latest
        spec = self._spec(purpose)
        draft = build_report(
            spec,
            inp,
            result,
            findings=self.findings(user, pid),
            evidence=self.evidence(user, pid).values(),
            gateway=self.gateway,
            project_id=pid,
            report_id=f"rpt_{secrets.token_hex(4)}",
        )
        previous = self.latest_report(user, pid)
        if previous is not None:
            with self.db.session() as s:
                prev_row = s.get(ReportRow, previous[0])
                same_valuation = prev_row is not None and prev_row.valuation_id == vid
            draft = _carry_over(previous[1], draft, keep_approvals=same_valuation)
        self._apply_engagement(draft, pid, spec, inp, result)
        qa = self._check(draft, pid, spec, inp, result)
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid, write=True)
            s.add(
                ReportRow(
                    project_id=pid,
                    valuation_id=vid,
                    draft=draft.model_dump(mode="json"),
                    qa=qa.model_dump(mode="json"),
                )
            )
            self._graph_update(s, row, "report", NodeStatus.DONE, user)
            self._graph_update(
                s,
                row,
                "qa",
                NodeStatus.DONE if qa.passed else NodeStatus.FAILED,
                user,
                f"오류 {len(qa.errors)} · 경고 {len(qa.warnings)}",
            )
        return draft, qa

    def latest_report(self, user: User, pid: str) -> tuple[int, ReportDraft, QaReport] | None:
        with self.db.session() as s:
            self._row(s, user, pid)
            r = s.scalars(
                select(ReportRow).where(ReportRow.project_id == pid).order_by(ReportRow.id.desc())
            ).first()
            if r is None:
                return None
            return r.id, ReportDraft.model_validate(r.draft), QaReport.model_validate(r.qa)

    # ------------------------------------------------------------------ 평가 기본사항 (F1)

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
        return check_report(
            draft,
            spec,
            inp,
            result,
            for_issue=for_issue,
            extra_meta=self.report_meta(inp),
            engagement=self._engagement_of(pid),
            assessors=self.assessors(pid),
        )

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
        rep = self.latest_report(user, pid)
        latest = self.latest_valuation(user, pid)
        if rep is not None and latest is not None:
            rid, draft, _ = rep
            _, inp, result = latest
            if self._apply_engagement(draft, pid, self._spec(inp.meta.purpose.value), inp, result):
                self._save_report(user, pid, rid, draft)
        return engagement

    def set_qualification(self, user: User, text: str, username: str | None = None) -> None:
        """평가자 자격·경력 (보고서 '평가자의 적격성'). 본인이나 관리자가 적는다."""
        target = username or user.username
        if target != user.username:
            require(user, Role.ADMIN)
        text = strip_control(text).strip()
        if len(text) > 1000:
            raise ValueError("자격·경력은 1000자 이하로 적으세요")
        with self.db.session() as s, s.begin():
            row = self._user_row(s, target)
            row.qualification = text or None
        self.audit.append(user.actor, "user.qualification", None, {"username": target})

    def qualification(self, username: str) -> str:
        with self.db.session() as s:
            row = s.scalars(select(UserRow).where(UserRow.username == username)).first()
            return (row.qualification or "") if row is not None else ""

    def _save_report(self, user: User, pid: str, report_id: int, draft: ReportDraft) -> QaReport:
        latest = self.latest_valuation(user, pid)
        assert latest is not None
        _, inp, result = latest
        with self.db.session() as s:
            purpose = self._row(s, user, pid, write=True).purpose
        qa = self._check(draft, pid, self._spec(purpose), inp, result)
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid, write=True)
            rep = _must(s.get(ReportRow, report_id), "보고서")
            rep.draft = draft.model_dump(mode="json")
            rep.qa = qa.model_dump(mode="json")
            self._graph_update(
                s,
                row,
                "qa",
                NodeStatus.DONE if qa.passed else NodeStatus.FAILED,
                user,
                f"오류 {len(qa.errors)} · 경고 {len(qa.warnings)}",
            )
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
        rid, draft, _ = self._require_report(user, pid)
        known = self.evidence(user, pid) if evidence_ids is not None else {}
        for section, sentence in draft.sentences():
            if sentence.id == sentence_id:
                if evidence_ids is not None and not sentence.clause:
                    cited = [e for e in evidence_ids if e in known]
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
                sentence.text = text
                sentence.origin = "evaluator"
                section.approved = False
                break
        else:
            raise NotFoundError(f"문장을 찾을 수 없습니다: {sentence_id}")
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
        return self._save_report(user, pid, rid, draft)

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
        rid, draft, _ = self._require_report(user, pid)
        section = draft.section(section_id)
        known = self.evidence(user, pid)
        cited = [e for e in (evidence_ids or []) if e in known]
        for e in cited:
            draft.evidence[e] = known[e]
        section.sentences.append(
            Sentence(
                id=f"e{secrets.token_hex(3)}", text=text, evidence_ids=cited, origin="evaluator"
            )
        )
        section.approved = False
        self.audit.append(user.actor, "report.add_sentence", pid, {"section": section_id})
        return self._save_report(user, pid, rid, draft)

    def approve_section(self, user: User, pid: str, section_id: str) -> QaReport:
        require(user, Role.EVALUATOR)
        rid, draft, _ = self._require_report(user, pid)
        draft.section(section_id).approved = True
        self.audit.append(user.actor, "report.approve_section", pid, {"section": section_id})
        return self._save_report(user, pid, rid, draft)

    def _require_report(self, user: User, pid: str) -> tuple[int, ReportDraft, QaReport]:
        rep = self.latest_report(user, pid)
        if rep is None:
            raise StateError("보고서 초안이 없습니다")
        with self.db.session() as s:
            if self._graph(self._row(s, user, pid)).locked:
                raise StateError("발행된 보고서는 바꿀 수 없습니다")
        return rep

    # ------------------------------------------------------------------ 게이트·발행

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
        reviewer = review.by if passed and review is not None else None
        if step in ("approval", "issued") and reviewer == user.username:
            raise AuthorizationError("검토한 사람은 승인·발행할 수 없습니다 (직무 분리)")

    def pass_gate(
        self,
        user: User,
        pid: str,
        gate: Literal["review", "approval"],
        checklist: Mapping[str, Any] | None = None,
    ) -> None:
        """검토·최종 승인. 검토는 내부 품질관리 점검표(실무가이드 <표 8>)를 모두 적합 또는
        해당 없음으로 채워야 통과한다. 승인은 검토한 그 보고서 내용일 때만 된다."""
        role = Role.REVIEWER if gate == "review" else Role.APPROVER
        require(user, role)
        rep = self._require_report(user, pid)
        _, draft, _ = rep
        latest = self.latest_valuation(user, pid)
        assert latest is not None
        with self.db.session() as s:
            row = self._row(s, user, pid)
            self._check_duties(row, user, gate)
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
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid)
            graph = self._graph(row)
            if gate == "review" and graph.status("approval") == NodeStatus.CONFIRMED:
                # 다시 검토하면 최종 승인이 조용히 풀리므로 막는다: 반려 후 다시 진행한다
                raise StateError("이미 최종 승인된 보고서입니다. 바꿀 것이 있으면 반려하세요")
            self._graph_update(s, row, gate, NodeStatus.CONFIRMED, user)
            if gate == "review":
                review = QualityReview(
                    items=items,
                    by=user.username,
                    at=now(),
                    report_sha256=_report_sha(draft),
                    outcome="passed",
                    checklist=current,
                )
                row.quality_review = review.model_dump(mode="json")
        if gate == "review" and review is not None:
            self.audit.append(
                user.actor,
                "quality.review",
                pid,
                {"outcome": "passed", "counts": review.counts(), "report_id": draft.id},
            )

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
                    "text": text[:4000],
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

    def issue(self, user: User, pid: str) -> ReportDraft:
        require(user, Role.APPROVER)
        rid, draft, _ = self._require_report(user, pid)
        latest = self.latest_valuation(user, pid)
        if latest is None:
            raise StateError("가치 산정 결과가 없습니다")
        _, inp, result = latest
        spec = self._spec(inp.meta.purpose.value)
        engagement, assessors = self._engagement_of(pid), self.assessors(pid)
        institution = self._institution_line(inp.meta.valuation_date)
        with self.db.session() as s, s.begin():
            row = self._row(s, user, pid)
            self._check_duties(row, user, "issued")
            draft.status = "issued"
            draft.issued_at = now()
            draft.report_no = _report_no(row, draft.issued_at)
            draft.signatures = self._signatures(s, row, user, draft.issued_at)
            # 일반사항 표의 보고일을 채운다 (내용은 승인된 그대로)
            apply_engagement(draft, spec, inp, result, engagement, assessors, institution)
            rep = _must(s.get(ReportRow, rid), "보고서")
            rep.draft = draft.model_dump(mode="json")
            self._graph_update(s, row, "issued", NodeStatus.DONE, user, draft.id)
        self.audit.append(
            user.actor, "report.issue", pid, {"report_id": draft.id, "tech_value": draft.tech_value}
        )
        return draft

    def _signatures(self, s: Any, row: ProjectRow, issuer: User, at: datetime) -> list[Signature]:
        """보고서 서명란: 작성 평가자, 검토자, 승인·발행자 (단계 기록의 수행자)."""
        graph = self._graph(row)

        def person(role: str, username: str | None, when: datetime | None) -> Signature | None:
            if not username:
                return None
            user_row = s.scalars(select(UserRow).where(UserRow.username == username)).first()
            name = user_row.display_name if user_row is not None else username
            return Signature(role=role, name=name, username=username, at=when)

        evaluators = [row.created_by] + [m for m in (row.members or []) if m != row.created_by]
        out = [person("평가자", u, graph.state["valuation"].updated_at) for u in evaluators]
        out.append(person("검토자", graph.state["review"].by, graph.state["review"].updated_at))
        out.append(person("승인자", graph.state["approval"].by, graph.state["approval"].updated_at))
        if issuer.username != graph.state["approval"].by:
            out.append(person("발행자", issuer.username, at))
        return [x for x in out if x is not None]

    # ------------------------------------------------------------------ 내보내기

    def report_docx(self, user: User, pid: str) -> bytes:
        rep = self.latest_report(user, pid)
        latest = self.latest_valuation(user, pid)
        if rep is None or latest is None:
            raise StateError("보고서 초안이 없습니다")
        _, draft, _ = rep
        _, inp, result = latest
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            path = render_docx(
                draft,
                self._spec(inp.meta.purpose.value),
                inp,
                result,
                Path(tmp) / "r.docx",
                self.report_meta(inp),
                template=self.report_template(),
            )
            data = path.read_bytes()
        self.audit.append(
            user.actor, "export.report", pid, {"report_id": draft.id, "status": draft.status}
        )
        return data

    def report_hwpx(self, user: User, pid: str) -> bytes:
        """HWPX (시험용, 구조 검증만). 한글에서 열리는지는 기관 환경에서 확인한다."""
        from .reports.hwpx import render_hwpx

        rep = self.latest_report(user, pid)
        latest = self.latest_valuation(user, pid)
        if rep is None or latest is None:
            raise StateError("보고서 초안이 없습니다")
        _, draft, _ = rep
        _, inp, result = latest
        data = render_hwpx(
            draft, self._spec(inp.meta.purpose.value), inp, result, self.report_meta(inp)
        )
        self.audit.append(
            user.actor,
            "export.report",
            pid,
            {"report_id": draft.id, "status": draft.status, "format": "hwpx"},
        )
        return data

    def model_xlsx(self, user: User, pid: str) -> bytes:
        latest = self.latest_valuation(user, pid)
        if latest is None:
            raise StateError("가치 산정 결과가 없습니다")
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            path = export_xlsx(
                evaluate_full(latest[1], self.reference_store()), Path(tmp) / "m.xlsx"
            )
            data = path.read_bytes()
        self.audit.append(user.actor, "export.model", pid, {})
        return data

    def audit_events(self, user: User, pid: str | None = None) -> list[dict[str, Any]]:
        if pid is None:
            require(user, Role.AUDITOR)
        else:
            with self.db.session() as s:
                self._row(s, user, pid)
        return [e.model_dump(mode="json") for e in self.audit.query(pid)]

    def audit_search(
        self,
        user: User,
        *,
        pid: str | None = None,
        actor: str | None = None,
        action: str | None = None,
        limit: int = 500,
    ) -> list[AuditEvent]:
        """감사자 화면: 전체 감사 기록을 최근 것부터 거른다 (열람도 기록한다)."""
        require(user, Role.AUDITOR)
        events = self.audit.query(pid or None)
        if actor:
            events = [e for e in events if actor in e.actor]
        if action:
            events = [e for e in events if e.action.startswith(action)]
        self.audit.append(
            user.actor,
            "audit.view",
            None,
            {"project": pid or None, "actor": actor or None, "action": action or None},
        )
        return list(reversed(events))[:limit]

    def usage(self, user: User, pid: str | None = None) -> dict[str, Any]:
        """AI 사용량·비용 집계 (감사 기록 기준). 평가 1건의 원가 산정에 쓴다 (C4).

        비용은 LLM 설정의 price_per_mtok가 있을 때만 계산하고, 없는 호출 수를 따로 센다.
        """
        if pid is None:
            require(user, Role.ADMIN)
        else:
            with self.db.session() as s:
                self._row(s, user, pid)
        events = self.audit.query(pid)
        llm = [e.data for e in events if e.action == "llm.call"]
        by_step: dict[str, dict[str, Any]] = {}
        for c in llm:
            key = str(c.get("step") or "-")
            row = by_step.setdefault(
                key,
                {
                    "calls": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cost_usd": 0.0,
                    "latency_ms": 0,
                },
            )
            row["calls"] += 1
            row["input_tokens"] += int(c.get("input_tokens") or 0)
            row["output_tokens"] += int(c.get("output_tokens") or 0)
            row["cost_usd"] += float(c.get("cost_usd") or 0.0)
            row["latency_ms"] += int(c.get("latency_ms") or 0)
        models = sorted({f"{c.get('backend')}/{c.get('model')}" for c in llm})
        with self.db.session() as s:
            stmt = select(JobRow).where(JobRow.status.in_(["done", "failed"]))
            if pid is not None:
                stmt = stmt.where(JobRow.project_id == pid)
            jobs = [
                (_utc(j.finished_at) - _utc(j.started_at)).total_seconds()
                for j in s.scalars(stmt)
                if j.started_at and j.finished_at
            ]
        return {
            "project": pid,
            "llm": {
                "calls": len(llm),
                "input_tokens": sum(r["input_tokens"] for r in by_step.values()),
                "output_tokens": sum(r["output_tokens"] for r in by_step.values()),
                "cost_usd": round(sum(r["cost_usd"] for r in by_step.values()), 6),
                "calls_without_price": sum(1 for c in llm if c.get("cost_usd") is None),
                "blocked": sum(1 for e in events if e.action == "llm.blocked"),
                "models": models,
                "by_step": by_step,
            },
            "external": {
                "requests": sum(1 for e in events if e.action == "egress.request"),
                "blocked": sum(1 for e in events if e.action.startswith("egress.blocked")),
            },
            "jobs": {"count": len(jobs), "seconds": round(sum(jobs), 1)},
        }

    # ------------------------------------------------------------------ 작업 큐

    def enqueue(self, user: User, pid: str, kind: str, payload: dict[str, Any]) -> int:
        with self.db.session() as s, s.begin():
            self._row(s, user, pid, write=True)
            job = JobRow(project_id=pid, kind=kind, payload=payload, requested_by=user.username)
            s.add(job)
            s.flush()
            job_id = job.id
        self.audit.append(user.actor, "job.enqueue", pid, {"job_id": job_id, "kind": kind})
        if self.settings.inline_jobs:
            self.process(job_id)
        return job_id

    def process_next(self) -> int | None:
        with self.db.session() as s:
            job = s.scalars(
                select(JobRow).where(JobRow.status == "queued").order_by(JobRow.id).limit(1)
            ).first()
            job_id = job.id if job else None
        if job_id is not None:
            self.process(job_id)
        return job_id

    def process(self, job_id: int) -> None:
        with self.db.session() as s, s.begin():
            # 워커가 여러 개여도 한 작업은 한 번만 잡는다 (PostgreSQL 행 잠금)
            job = s.get(JobRow, job_id, with_for_update=True)
            if job is None or job.status != "queued":
                return
            job.status = "running"
            job.started_at = job.heartbeat_at = now()
            job.attempts = (job.attempts or 0) + 1
            job.worker = WORKER_ID
            kind, pid, payload, username = (
                job.kind,
                job.project_id,
                dict(job.payload),
                job.requested_by,
            )
        user = self.get_user(username)
        started = time.monotonic()
        try:
            if kind != "analysis":
                raise ValueError(f"알 수 없는 작업: {kind}")
            with _Heartbeat(self, job_id):
                result = self._do_analysis(user, pid, payload["agents"])
            status, error = "done", None
        except Exception as exc:  # 작업 실패는 기록하고 그래프에 반영한다
            result, status, error = None, "failed", f"{type(exc).__name__}: {exc}"
            with self.db.session() as s, s.begin():
                row = _must(s.get(ProjectRow, pid), "프로젝트")
                graph = self._graph(row)
                for agent in payload.get("agents", []):
                    node = AGENT_NODES.get(agent)
                    if node and graph.status(node) not in (NodeStatus.DONE, NodeStatus.CONFIRMED):
                        graph.state[node].status = NodeStatus.FAILED
                        graph.state[node].note = error[:200]
                row.graph = graph.dump()
        with self.db.session() as s, s.begin():
            job = _must(s.get(JobRow, job_id), "작업")
            job.status, job.error, job.result, job.finished_at = status, error, result, now()
        elapsed = time.monotonic() - started
        log.info(
            "job finished",
            extra={"job_id": job_id, "kind": kind, "status": status, "seconds": round(elapsed, 3)},
        )
        self.audit.append("system:worker", f"job.{status}", pid, {"job_id": job_id, "kind": kind})

    def heartbeat(self, job_id: int) -> None:
        with self.db.session() as s, s.begin():
            job = s.get(JobRow, job_id)
            if job is not None and job.status == "running":
                job.heartbeat_at = now()

    def recover_stale_jobs(self) -> dict[str, list[int]]:
        """하트비트가 끊긴 작업(워커 비정상 종료)을 다시 대기시킨다.

        재시도 한도를 넘은 작업은 실패로 처리한다.
        """
        cutoff = now() - timedelta(seconds=self.settings.job_stale_seconds)
        requeued: list[int] = []
        failed: list[int] = []
        with self.db.session() as s, s.begin():
            stale = s.scalars(
                select(JobRow)
                .where(JobRow.status == "running", JobRow.heartbeat_at < cutoff)
                .with_for_update(skip_locked=True)
            ).all()
            for job in stale:
                if (job.attempts or 0) >= self.settings.job_max_attempts:
                    job.status, job.finished_at = "failed", now()
                    job.error = f"워커 응답 없음: 재시도 {job.attempts}회 초과"
                    failed.append(job.id)
                else:
                    job.status, job.worker = "queued", None
                    requeued.append(job.id)
        for jid in requeued:
            self.audit.append("system:worker", "job.requeued", None, {"job_id": jid})
        for jid in failed:
            self.audit.append("system:worker", "job.failed", None, {"job_id": jid, "stale": True})
        return {"requeued": requeued, "failed": failed}

    def job(self, user: User, job_id: int) -> dict[str, Any]:
        with self.db.session() as s:
            job = s.get(JobRow, job_id)
            if job is None:
                raise NotFoundError(f"작업을 찾을 수 없습니다: {job_id}")
            self._row(s, user, job.project_id)
            return {
                "id": job.id,
                "kind": job.kind,
                "status": job.status,
                "error": job.error,
                "result": json.loads(json.dumps(job.result)) if job.result else None,
            }

    def qa_blockers(self, qa: QaReport) -> list[str]:
        return [i.code for i in qa.issues if i.severity == Severity.ERROR]
