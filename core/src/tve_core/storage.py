"""저장소: SQLAlchemy(운영 PostgreSQL, 개발·테스트 SQLite) + 원문 파일 저장소.

업무 데이터는 pydantic 모델을 JSON 열로 저장해 스키마를 단순하게 유지한다 (ADR-0006).
감사 로그는 DB 테이블에 해시 체인으로 저장한다.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import threading
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    create_engine,
    event,
    select,
    text,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from .audit import GENESIS, AuditEvent, Verification, compute_hash, verify_events


def now() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class UserRow(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    display_name: Mapped[str] = mapped_column(String(128))
    password_hash: Mapped[str] = mapped_column(String(256))
    roles: Mapped[list[str]] = mapped_column(JSON, default=list)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    mfa_secret: Mapped[str | None] = mapped_column(Text, nullable=True)  # 암호화된 TOTP 비밀값
    mfa_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    mfa_last_step: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 코드 재사용 방지
    recovery_codes: Mapped[list[str]] = mapped_column(JSON, default=list, server_default="[]")
    password_changed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    password_history: Mapped[list[str]] = mapped_column(JSON, default=list, server_default="[]")
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    sso_subject: Mapped[str | None] = mapped_column(
        String(255), nullable=True, unique=True, index=True
    )  # SSO(OIDC) 사용자 식별자
    qualification: Mapped[str | None] = mapped_column(
        Text, nullable=True
    )  # 평가자 자격·경력 (보고서 '평가자의 적격성')


class SessionRow(Base):
    """서버 쪽 로그인 세션. 쿠키에는 무작위 토큰만, DB에는 토큰의 해시만 둔다."""

    __tablename__ = "sessions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # sha256(토큰)
    username: Mapped[str] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    client: Mapped[str | None] = mapped_column(String(256), nullable=True)


class AuthFailureRow(Base):
    """로그인·2단계 인증 실패 기록 (잠금 판단). 여러 워커·재시작에도 유지된다.

    key: ``login:<아이디 해시>`` 또는 ``mfa:<아이디>``. 아이디 칸에 잘못 친 비밀번호가 남지
    않도록 로그인 키는 해시만 쓴다.
    """

    __tablename__ = "auth_failures"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key: Mapped[str] = mapped_column(String(128), index=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)


class ReferenceRow(Base):
    """설치된 기준표 (서명된 팩 또는 기관 보유). 같은 ID는 가장 최근에 설치한 표를 쓴다."""

    __tablename__ = "reference_tables"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    table_id: Mapped[str] = mapped_column(String(128), index=True)
    version: Mapped[str] = mapped_column(String(64))
    origin: Mapped[str] = mapped_column(String(256))  # pack:<id>@<버전> 또는 institution
    status: Mapped[str] = mapped_column(String(32))
    table: Mapped[dict[str, Any]] = mapped_column(JSON)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    installed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    installed_by: Mapped[str] = mapped_column(String(64))


class SettingRow(Base):
    """기관 설정 (키-값). 예: institution → 평가기관 정보·자격."""

    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_by: Mapped[str | None] = mapped_column(String(64), nullable=True)


class ProjectRow(Base):
    __tablename__ = "projects"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(256))
    purpose: Mapped[str] = mapped_column(String(32))
    valuation_date: Mapped[date] = mapped_column(Date)
    created_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    graph: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    retain_until: Mapped[date | None] = mapped_column(Date, nullable=True)
    revision_of: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    input_notes: Mapped[dict[str, Any]] = mapped_column(
        JSON, default=dict, server_default="{}"
    )  # 입력 항목별 근거 메모 (점수표 등)
    input_draft: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    confirmed_input: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    confidential_terms: Mapped[list[str]] = mapped_column(JSON, default=list)
    members: Mapped[list[str]] = mapped_column(JSON, default=list)
    review_comments: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, default=list, server_default="[]"
    )  # 검토·승인 의견과 반려 기록 (보고서에는 나오지 않음)
    engagement: Mapped[dict[str, Any]] = mapped_column(
        JSON, default=dict, server_default="{}"
    )  # 평가 기본사항: 의뢰자·평가범위·가치 기준·제한조건 (운영지침 제71조)
    quality_review: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True
    )  # 검토자의 내부 품질관리 점검표 (실무가이드 <표 8>)
    time_log: Mapped[dict[str, Any]] = mapped_column(
        JSON, default=dict, server_default="{}"
    )  # 작업 시간 기록과 기존 방식 예상 시간 (파일럿 측정, 보고서에는 나오지 않음)
    benchmark: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True
    )  # 과거 발행 보고서의 핵심 수치 (재평가 대조, 보고서에는 나오지 않음)
    section_owners: Mapped[dict[str, str] | None] = mapped_column(
        JSON, nullable=True
    )  # 보고서 섹션 id → 담당 평가자 (L1). 없으면 참여 평가자 누구나 고친다
    approval_line: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True
    )  # 결재선: 지정 검토자·승인자와 검토 서명 (M1, approval.ApprovalLine)


class DocumentRow(Base):
    __tablename__ = "documents"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    doc_id: Mapped[str] = mapped_column(String(64))
    filename: Mapped[str] = mapped_column(String(512))
    blob_key: Mapped[str] = mapped_column(String(256))
    parsed: Mapped[dict[str, Any]] = mapped_column(JSON)
    uploaded_by: Mapped[str] = mapped_column(String(64))
    uploaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class RecordRow(Base):
    """근거·제안·발견 (kind로 구분, data는 pydantic 모델 JSON)."""

    __tablename__ = "records"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16), index=True)  # evidence | proposal | finding
    record_id: Mapped[str] = mapped_column(String(64), index=True)
    data: Mapped[dict[str, Any]] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class ValuationRow(Base):
    __tablename__ = "valuations"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    input: Mapped[dict[str, Any]] = mapped_column(JSON)
    result: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class ReportRow(Base):
    __tablename__ = "reports"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    valuation_id: Mapped[int] = mapped_column(ForeignKey("valuations.id"))
    draft: Mapped[dict[str, Any]] = mapped_column(JSON)
    qa: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class JobRow(Base):
    __tablename__ = "jobs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[str] = mapped_column(String(32), index=True)
    kind: Mapped[str] = mapped_column(String(32))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    requested_by: Mapped[str] = mapped_column(String(64))
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    worker: Mapped[str | None] = mapped_column(String(128), nullable=True)


class AuditRow(Base):
    __tablename__ = "audit_events"
    seq: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    actor: Mapped[str] = mapped_column(String(128))
    action: Mapped[str] = mapped_column(String(64), index=True)
    subject: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    data: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    prev_hash: Mapped[str] = mapped_column(String(64))
    hash: Mapped[str] = mapped_column(String(64))


class Database:
    def __init__(self, url: str, *, migrate: bool = True) -> None:
        kwargs: dict[str, Any] = {}
        if url.startswith("sqlite"):
            kwargs["connect_args"] = {"check_same_thread": False}
        self.engine: Engine = create_engine(url, **kwargs)
        if url.startswith("sqlite"):
            # 운영 DB(PostgreSQL)처럼 외래 키를 검사한다 (SQLite 기본값은 꺼짐)
            @event.listens_for(self.engine, "connect")
            def _fk(dbapi_connection: Any, _: Any) -> None:
                dbapi_connection.execute("PRAGMA foreign_keys=ON")

        self.Session = sessionmaker(self.engine, expire_on_commit=False)
        if migrate:
            from .migrate import upgrade

            self.migration = upgrade(self.engine)

    def session(self) -> Session:
        return self.Session()


class DbAuditLog:
    """``audit.AuditLog``와 같은 인터페이스를 DB 테이블로 구현한다."""

    _lock = threading.Lock()

    def __init__(self, db: Database) -> None:
        self.db = db

    def append(
        self,
        actor: str,
        action: str,
        subject: str | None = None,
        data: dict[str, Any] | None = None,
        *,
        at: datetime | None = None,
    ) -> AuditEvent:
        with self._lock, self.db.session() as s, s.begin():
            if s.bind is not None and s.bind.dialect.name == "postgresql":
                # 웹·워커 등 여러 프로세스가 동시에 쓸 때 체인이 갈라지지 않도록 트랜잭션 잠금
                s.execute(text("select pg_advisory_xact_lock(:k)"), {"k": AUDIT_LOCK_KEY})
            last = s.scalars(select(AuditRow).order_by(AuditRow.seq.desc()).limit(1)).first()
            at_dt = at or now()
            seq = (last.seq if last else 0) + 1
            prev = last.hash if last else GENESIS
            payload = data or {}
            body: dict[str, Any] = {
                "seq": seq,
                "at": at_dt.isoformat(),
                "actor": actor,
                "action": action,
                "subject": subject,
                "data": payload,
                "prev_hash": prev,
            }
            digest = compute_hash(body)
            s.add(
                AuditRow(
                    seq=seq,
                    at=at_dt,
                    actor=actor,
                    action=action,
                    subject=subject,
                    data=payload,
                    prev_hash=prev,
                    hash=digest,
                )
            )
            return AuditEvent(**body, hash=digest)

    @property
    def events(self) -> list[AuditEvent]:
        return self.query()

    def query(self, subject: str | None = None) -> list[AuditEvent]:
        with self.db.session() as s:
            stmt = select(AuditRow).order_by(AuditRow.seq)
            if subject is not None:
                stmt = stmt.where(AuditRow.subject == subject)
            return [
                AuditEvent(
                    seq=r.seq,
                    at=_aware(r.at),
                    actor=r.actor,
                    action=r.action,
                    subject=r.subject,
                    data=r.data,
                    prev_hash=r.prev_hash,
                    hash=r.hash,
                )
                for r in s.scalars(stmt)
            ]

    def verify(self) -> Verification:
        return verify_events(self.query())


def _aware(dt: datetime) -> datetime:
    """DB가 세션 시간대로 돌려줘도 해시 재계산이 같도록 UTC로 맞춘다."""
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).astimezone(UTC)


AUDIT_LOCK_KEY = 7_340_001  # pg_advisory_xact_lock 키 (감사 체인 전용)
BLOB_MAGIC = b"TVE1"


def _write_private(path: Path, data: bytes) -> None:
    """소유자만 읽을 수 있게 쓴다 (폴더 0700, 파일 0600)."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


DEK_FILE = ".dek"


class BlobStore:
    """원문 파일 저장소 (로컬 디렉터리).

    ``master_key``(32바이트)를 주면 저장 시 암호화한다 (AES-256-GCM, 봉투 암호화).
    프로젝트(namespace)마다 데이터 키를 만들어 마스터 키로 감싸 보관하고, 파일 이름도
    데이터 키의 HMAC으로 정해 내용 해시가 드러나지 않게 한다. 프로젝트 삭제 시 데이터
    키를 먼저 지우므로 백업에 남은 사본도 복호화할 수 없다 (crypto-shredding).
    """

    def __init__(self, root: str | Path, master_key: bytes | None = None) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if master_key is not None and len(master_key) != 32:
            raise ValueError("마스터 키는 32바이트여야 합니다")
        self.master_key = master_key

    @property
    def encrypted(self) -> bool:
        return self.master_key is not None

    def _dek(self, namespace: str, *, create: bool) -> bytes | None:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        assert self.master_key is not None
        path = self.root / namespace / DEK_FILE
        aad = f"dek:{namespace}".encode()
        if path.exists():
            raw = path.read_bytes()
            return AESGCM(self.master_key).decrypt(raw[:12], raw[12:], aad)
        if not create:
            return None
        dek = AESGCM.generate_key(bit_length=256)
        nonce = secrets.token_bytes(12)
        _write_private(path, nonce + AESGCM(self.master_key).encrypt(nonce, dek, aad))
        return dek

    def put(self, data: bytes, *, namespace: str) -> str:
        if "/" in namespace or namespace.startswith("."):
            raise ValueError("잘못된 namespace")
        if self.master_key is None:
            name = hashlib.sha256(data).hexdigest()
            payload = data
        else:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM

            dek = self._dek(namespace, create=True)
            assert dek is not None
            name = hmac.new(dek, data, hashlib.sha256).hexdigest()
            nonce = secrets.token_bytes(12)
            aad = f"{namespace}/{name}".encode()
            payload = BLOB_MAGIC + nonce + AESGCM(dek).encrypt(nonce, data, aad)
        key = f"{namespace}/{name}"
        path = self.root / key
        if not path.exists():
            _write_private(path, payload)
        return key

    def get(self, key: str) -> bytes:
        path = (self.root / key).resolve()
        if self.root.resolve() not in path.parents or path.name == DEK_FILE:
            raise PermissionError("저장소 밖 경로입니다")
        raw = path.read_bytes()
        if not raw.startswith(BLOB_MAGIC):
            return raw  # 암호화 도입 전 파일
        if self.master_key is None:
            raise PermissionError("암호화된 파일입니다. TVE_BLOB_KEY가 필요합니다")
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        namespace = key.split("/", 1)[0]
        dek = self._dek(namespace, create=False)
        if dek is None:
            raise PermissionError("데이터 키가 삭제된 파일입니다")
        body = raw[len(BLOB_MAGIC) :]
        return AESGCM(dek).decrypt(body[:12], body[12:], key.encode())

    def delete(self, key: str) -> bool:
        """파일 하나를 지운다 (같은 내용을 다른 문서가 쓰는지는 호출하는 쪽이 확인한다)."""
        path = (self.root / key).resolve()
        if self.root.resolve() not in path.parents or path.name == DEK_FILE:
            raise PermissionError("저장소 밖 경로입니다")
        if not path.exists():
            return False
        path.unlink()
        return True

    def rewrap(self, new_master: bytes) -> list[Path]:
        """모든 프로젝트 데이터 키를 새 마스터 키로 다시 감싼다 (파일 내용은 그대로).

        1단계: 새로 감싼 키를 .dek.new로 모두 쓴다. 2단계(commit_rewrap): 이름을 바꿔 교체한다.
        중간에 멈추면 .dek(옛 키)가 그대로 남아 옛 마스터 키로 계속 읽을 수 있다.
        """
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        if self.master_key is None:
            raise ValueError("현재 마스터 키가 없습니다 (암호화하지 않은 저장소)")
        if len(new_master) != 32:
            raise ValueError("새 마스터 키는 32바이트여야 합니다")
        staged = []
        for dek_path in sorted(self.root.glob(f"*/{DEK_FILE}")):
            namespace = dek_path.parent.name
            dek = self._dek(namespace, create=False)
            assert dek is not None
            nonce = secrets.token_bytes(12)
            new_path = dek_path.with_name(DEK_FILE + ".new")
            _write_private(
                new_path,
                nonce + AESGCM(new_master).encrypt(nonce, dek, f"dek:{namespace}".encode()),
            )
            staged.append(new_path)
        return staged

    def commit_rewrap(self, staged: list[Path], new_master: bytes) -> None:
        for path in staged:
            os.replace(path, path.with_name(DEK_FILE))
        self.master_key = new_master

    def delete_namespace(self, namespace: str) -> int:
        """프로젝트 원본 파일을 지운다. 데이터 키를 먼저 지운다 (crypto-shredding)."""
        removed = 0
        directory = self.root / namespace
        if directory.exists():
            dek = directory / DEK_FILE
            if dek.exists():
                dek.unlink()
            for p in directory.iterdir():
                p.unlink()
                removed += 1
            directory.rmdir()
        return removed
