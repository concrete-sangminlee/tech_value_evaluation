"""저장소: SQLAlchemy(운영 PostgreSQL, 개발·테스트 SQLite) + 원문 파일 저장소.

업무 데이터는 pydantic 모델을 JSON 열로 저장해 스키마를 단순하게 유지한다 (ADR-0006).
감사 로그는 DB 테이블에 해시 체인으로 저장한다.
"""

from __future__ import annotations

import hashlib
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
    select,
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


class ProjectRow(Base):
    __tablename__ = "projects"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(256))
    purpose: Mapped[str] = mapped_column(String(32))
    valuation_date: Mapped[date] = mapped_column(Date)
    created_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    graph: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    input_draft: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    confirmed_input: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    confidential_terms: Mapped[list[str]] = mapped_column(JSON, default=list)
    members: Mapped[list[str]] = mapped_column(JSON, default=list)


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
    def __init__(self, url: str) -> None:
        kwargs: dict[str, Any] = {}
        if url.startswith("sqlite"):
            kwargs["connect_args"] = {"check_same_thread": False}
        self.engine: Engine = create_engine(url, **kwargs)
        self.Session = sessionmaker(self.engine, expire_on_commit=False)
        Base.metadata.create_all(self.engine)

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
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


class BlobStore:
    """원문 파일 저장소 (로컬 디렉터리). 운영에서는 같은 인터페이스로 S3 호환 저장소를 쓴다."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def put(self, data: bytes, *, namespace: str) -> str:
        digest = hashlib.sha256(data).hexdigest()
        key = f"{namespace}/{digest}"
        path = self.root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_bytes(data)
        return key

    def get(self, key: str) -> bytes:
        path = (self.root / key).resolve()
        if self.root.resolve() not in path.parents:
            raise PermissionError("저장소 밖 경로입니다")
        return path.read_bytes()

    def delete_namespace(self, namespace: str) -> int:
        """프로젝트 삭제 시 원본 파일을 지운다 (crypto-shredding은 M7 이후)."""
        removed = 0
        directory = self.root / namespace
        if directory.exists():
            for p in directory.iterdir():
                p.unlink()
                removed += 1
            directory.rmdir()
        return removed
