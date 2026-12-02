"""위변조 탐지가 가능한 감사 로그 (해시 체인, 추가 전용).

각 이벤트는 직전 이벤트의 해시를 포함해 자신의 해시를 만든다. 중간 이벤트를 고치거나
지우면 그 뒤의 체인이 모두 깨지므로 ``verify()``가 위치를 찾아낸다.

감사 로그에는 기밀 원문을 넣지 않는다. 식별자·해시·수치·등급만 넣는다.
"""

from __future__ import annotations

import hashlib
import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

GENESIS = "0" * 64


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


class AuditEvent(BaseModel):
    model_config = ConfigDict(frozen=True)

    seq: int
    at: datetime
    actor: str
    action: str
    subject: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)
    prev_hash: str
    hash: str

    def body(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "at": self.at.isoformat(),
            "actor": self.actor,
            "action": self.action,
            "subject": self.subject,
            "data": self.data,
            "prev_hash": self.prev_hash,
        }


def compute_hash(body: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


class Verification(BaseModel):
    ok: bool
    checked: int
    broken_at: int | None = None
    reason: str | None = None


class AuditSink(Protocol):
    """감사 로그 저장소 공통 인터페이스 (메모리·JSONL ``AuditLog``, DB ``DbAuditLog``)."""

    def append(
        self,
        actor: str,
        action: str,
        subject: str | None = None,
        data: dict[str, Any] | None = None,
        *,
        at: datetime | None = None,
    ) -> AuditEvent: ...

    @property
    def events(self) -> list[AuditEvent]: ...

    def verify(self) -> Verification: ...


class AuditLog:
    """메모리 또는 JSONL 파일에 기록한다. M6에서 DB 저장소가 같은 인터페이스를 구현한다."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self._events: list[AuditEvent] = []
        self._lock = threading.Lock()
        if path is not None and path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    self._events.append(AuditEvent.model_validate_json(line))

    @property
    def events(self) -> list[AuditEvent]:
        return list(self._events)

    def append(
        self,
        actor: str,
        action: str,
        subject: str | None = None,
        data: dict[str, Any] | None = None,
        *,
        at: datetime | None = None,
    ) -> AuditEvent:
        with self._lock:
            prev = self._events[-1].hash if self._events else GENESIS
            body = {
                "seq": len(self._events) + 1,
                "at": (at or datetime.now(UTC)).isoformat(),
                "actor": actor,
                "action": action,
                "subject": subject,
                "data": data or {},
                "prev_hash": prev,
            }
            event = AuditEvent(**body, hash=compute_hash(body))
            self._events.append(event)
            if self.path is not None:
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(event.model_dump_json() + "\n")
            return event

    def verify(self) -> Verification:
        return verify_events(self._events)


def verify_events(events: list[AuditEvent]) -> Verification:
    prev = GENESIS
    for i, event in enumerate(events, start=1):
        if event.seq != i:
            return Verification(ok=False, checked=i - 1, broken_at=i, reason="순번이 맞지 않습니다")
        if event.prev_hash != prev:
            return Verification(
                ok=False, checked=i - 1, broken_at=i, reason="이전 해시가 맞지 않습니다"
            )
        if compute_hash(event.body()) != event.hash:
            return Verification(
                ok=False, checked=i - 1, broken_at=i, reason="내용과 해시가 맞지 않습니다"
            )
        prev = event.hash
    return Verification(ok=True, checked=len(events))
