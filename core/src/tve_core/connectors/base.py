"""외부 연동 프록시 (docs/architecture/security.md §4.2).

모든 외부 호출의 단일 출구다.
- 허용 목록에 없는 호스트는 차단한다.
- 쿼리 값에 기밀어가 있으면 차단한다 (``ConfidentialTerms``).
- 폐쇄망(A 프로파일)에서는 프록시 자체를 끈다.
- 응답 원본을 스냅샷으로 남겨 재현성과 감사를 확보한다. 인증 키는 기록하지 않는다.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from itertools import count
from typing import Any
from urllib.parse import unquote_plus, urlparse

from pydantic import BaseModel, Field

from ..audit import AuditLog, AuditSink, canonical_json
from ..confidential import ConfidentialTerms

ACTOR = "system:egress"


class EgressBlockedError(PermissionError):
    pass


class EgressDisabledError(PermissionError):
    pass


class ConnectorError(RuntimeError):
    pass


def _decoded(text: str) -> list[str]:
    """원문과, 퍼센트 인코딩을 더 바뀌지 않을 때까지 푼 문자열들. 기밀어 검사에 쓴다."""
    forms = [text]
    while (decoded := unquote_plus(forms[-1])) != forms[-1]:
        forms.append(decoded)
    # 옛 국내 사이트는 한글을 EUC-KR(CP949)로 인코딩한다
    return [*forms, unquote_plus(text, encoding="cp949", errors="replace")]


class EgressPolicy(BaseModel):
    enabled: bool = True
    allowed_hosts: list[str] = Field(default_factory=list)
    timeout_s: float = 30.0

    def allows(self, url: str) -> bool:
        host = (urlparse(url).hostname or "").lower()
        return any(host == h or host.endswith("." + h) for h in self.allowed_hosts)


class ExternalSnapshot(BaseModel):
    id: str
    source: str
    url: str
    params: dict[str, str]
    status: int
    content_type: str | None
    body: str
    sha256: str
    retrieved_at: datetime


class EgressProxy:
    def __init__(
        self,
        policy: EgressPolicy,
        terms: ConfidentialTerms | None = None,
        *,
        audit: AuditSink | None = None,
        transport: Any | None = None,
        project_id: str | None = None,
    ) -> None:
        self.policy = policy
        self.terms = terms or ConfidentialTerms()
        self.audit: AuditSink = audit or AuditLog()
        self.transport = transport
        self.project_id = project_id
        self.snapshots: dict[str, ExternalSnapshot] = {}
        self._cache: dict[str, str] = {}
        self._raw: dict[str, bytes] = {}
        self._ids = count(1)

    def get(
        self,
        source: str,
        url: str,
        params: Mapping[str, Any] | None = None,
        *,
        secret_params: Iterable[str] = (),
        query_params: Iterable[str] = (),
        secret_path: str | None = None,
    ) -> ExternalSnapshot:
        """GET 요청. ``query_params``의 값은 기밀어 검사 대상이다.

        ``secret_path``: URL 경로에 들어가는 인증 키 (ECOS 등). 기록에서는 가린다.
        """
        snapshot, _ = self._request(
            source, url, params, secret_params, query_params, secret_path, binary=False
        )
        return snapshot

    def get_bytes(
        self,
        source: str,
        url: str,
        params: Mapping[str, Any] | None = None,
        *,
        secret_params: Iterable[str] = (),
    ) -> tuple[ExternalSnapshot, bytes]:
        """바이너리 응답 (예: ZIP). 스냅샷에는 해시와 크기만 남긴다."""
        return self._request(source, url, params, secret_params, (), None, binary=True)

    def _request(
        self,
        source: str,
        url: str,
        params: Mapping[str, Any] | None,
        secret_params: Iterable[str],
        query_params: Iterable[str],
        secret_path: str | None,
        *,
        binary: bool,
    ) -> tuple[ExternalSnapshot, bytes]:
        if not self.policy.enabled:
            raise EgressDisabledError("외부 조회가 꺼져 있습니다 (폐쇄망 프로파일)")
        if not self.policy.allows(url):
            self.audit.append(
                ACTOR,
                "egress.blocked_host",
                self.project_id,
                {"source": source, "host": urlparse(url).hostname},
            )
            raise EgressBlockedError(f"허용 목록에 없는 호스트입니다: {urlparse(url).hostname}")

        all_params = {k: str(v) for k, v in (params or {}).items() if v is not None}
        visible = urlparse(url.replace(secret_path, "") if secret_path else url)
        checked = [all_params[k] for k in query_params if k in all_params]
        # 호스트는 허용 목록에 있으므로 뺀다. 그 앞의 사용자 정보(user@)는 함께 나간다.
        checked += [visible.path, visible.query, visible.fragment]
        checked.append(visible.netloc.rpartition("@")[0])
        try:
            self.terms.check(*(form for text in checked for form in _decoded(text)))
        except Exception:
            self.audit.append(
                ACTOR, "egress.blocked_confidential", self.project_id, {"source": source}
            )
            raise

        secrets = set(secret_params)
        public_params = {k: ("***" if k in secrets else v) for k, v in all_params.items()}
        public_url = url.replace(secret_path, "***") if secret_path else url
        cache_key = canonical_json({"url": public_url, "params": public_params})
        if cache_key in self._cache:
            return self.snapshots[self._cache[cache_key]], self._raw.get(
                self._cache[cache_key], b""
            )

        import httpx

        try:
            with httpx.Client(transport=self.transport, timeout=self.policy.timeout_s) as http:
                # params를 넘기면 주소에 있던 질의가 사라지므로 합쳐서 보낸다
                target = httpx.URL(url)
                resp = http.get(target.copy_merge_params(all_params) if all_params else target)
        except httpx.TransportError as exc:
            raise ConnectorError(f"{source}: 연결 실패 ({exc})") from exc

        raw = resp.content
        body = f"<binary {len(raw)} bytes>" if binary else resp.text
        snapshot = ExternalSnapshot(
            id=f"snap_{next(self._ids)}",
            source=source,
            url=public_url,
            params=public_params,
            status=resp.status_code,
            content_type=resp.headers.get("content-type"),
            body=body,
            sha256=hashlib.sha256(raw).hexdigest(),
            retrieved_at=datetime.now(UTC),
        )
        self.snapshots[snapshot.id] = snapshot
        if resp.status_code < 400:
            self._cache[cache_key] = snapshot.id
            if binary:
                self._raw[snapshot.id] = raw
        self.audit.append(
            ACTOR,
            "egress.request",
            self.project_id,
            {
                "source": source,
                "url": public_url,
                "params": public_params,
                "status": resp.status_code,
                "sha256": snapshot.sha256,
            },
        )
        if resp.status_code >= 400:
            raise ConnectorError(f"{source}: HTTP {resp.status_code}")
        return snapshot, raw


def api_key(env_name: str) -> str:
    value = os.environ.get(env_name)
    if not value:
        raise ConnectorError(f"API 키가 설정되지 않았습니다 (환경 변수 {env_name})")
    return value
