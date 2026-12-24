"""웹 앱 공통: 상수, 요청 크기 제한, 감사 화면 이름표, 라우터 도우미."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ..auth import User
from ..service import ProjectService, StateError
from ..sso import OidcClient

HERE = Path(__file__).parent
EMPTY_FORM = Form("")
AGENT_LABELS = {
    "extraction": "자료 추출",
    "patent": "특허·기술",
    "market": "시장",
    "finance": "재무·사업성",
}


class LoginRequired(Exception):
    pass


class AccountActionRequired(Exception):
    """비밀번호 변경·2단계 인증 등록을 먼저 해야 한다."""


class EditConflict(StateError):
    """화면을 연 뒤 다른 사람(또는 다른 탭)이 같은 내용을 바꿔 저장했다."""


def seen_token(value: Any) -> str:
    """화면에 보여 준 저장 값의 지문. 폼의 ``seen`` 칸에 실어 저장할 때 다시 비교한다."""
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def check_seen(form: Mapping[str, Any], current: Any) -> None:
    """화면을 연 뒤 저장 값이 바뀌었으면 덮어쓰지 않고 알린다 (``seen`` 칸이 없으면 넘어간다)."""
    seen = form.get("seen")
    if seen and seen != seen_token(current):
        raise EditConflict(
            "이 화면을 연 뒤 저장된 내용이 바뀌었습니다 (다른 평가자나 다른 탭). 덮어쓰지 "
            "않았습니다. 저장된 내용을 새 탭에서 확인한 뒤, 이대로 바꾸려면 다시 저장하세요"
        )


# 저장에 실패해도 화면으로 돌려보내지 않는 칸 (비밀번호·인증 코드·폼 관리용)
NEVER_RETURNED = frozenset(
    {"csrf", "seen", "password", "temporary", "current", "new", "confirm", "code"}
)


async def sent_fields(request: Request) -> list[list[str]]:
    """실패한 요청이 보낸 [이름, 값] 목록 (파일과 비밀 칸은 뺀다)."""
    kind = request.headers.get("content-type", "")
    if not kind.startswith(("application/x-www-form-urlencoded", "multipart/form-data")):
        return []
    form = await request.form()
    return [[k, v] for k, v in form.multi_items() if isinstance(v, str) and k not in NEVER_RETURNED]


@dataclass(frozen=True)
class FormView:
    """저장에 실패했을 때 다시 보일 화면: 저장 주소 형식, 화면 주소, 화면을 그리는 함수."""

    pattern: re.Pattern[str]
    url: str
    render: Callable[..., Awaitable[Response]]


ACCOUNT_PATHS = ("/account", "/logout", "/static/", "/healthz")
PUBLIC_POSTS = frozenset({"/login", "/login/mfa", "/setup"})  # 로그인 전에 받는 POST
MAX_REQUEST_BYTES = 110 * 1024 * 1024  # 업로드 한도(100MB) + 양식 여유


class BodyLimit:
    """요청 본문 크기 상한 (Content-Length가 없거나 속여도 읽는 동안 센다)."""

    def __init__(self, app: Any, limit: int = MAX_REQUEST_BYTES) -> None:
        self.app, self.limit = app, limit

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        length = dict(scope.get("headers") or []).get(b"content-length")
        if length is not None and (not length.isdigit() or int(length) > self.limit):
            await _too_large(send)
            return
        seen = 0

        async def limited() -> Any:
            nonlocal seen
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > self.limit:
                    raise HTTPException(413, "요청이 너무 큽니다")
            return message

        await self.app(scope, limited, send)


async def _too_large(send: Any) -> None:
    body = "요청이 너무 큽니다 (최대 100MB)".encode()
    await send(
        {
            "type": "http.response.start",
            "status": 413,
            "headers": [
                (b"content-type", b"text/plain; charset=utf-8"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


MFA_PENDING_SECONDS = 300


log = logging.getLogger("tve.web")


AUDIT_LABELS = {
    "agent.finish": "분석 에이전트 완료",
    "agent.start": "분석 에이전트 시작",
    "archive.search": "과거 평가 검색",
    "archive.similar": "유사 평가 보기",
    "benchmark.clear": "과거 보고서 대조 삭제",
    "benchmark.update": "과거 보고서 대조",
    "audit.view": "감사 기록 열람",
    "auth.local_blocked": "통합 로그인 계정의 비밀번호 로그인 차단",
    "auth.locked": "계정 잠금",
    "auth.login": "로그인",
    "auth.logout": "로그아웃",
    "auth.mfa": "2단계 인증",
    "auth.mfa_locked": "2단계 인증 잠금",
    "auth.sso": "통합 로그인",
    "auth.sso_failed": "통합 로그인 실패",
    "auth.sso_link": "통합 로그인 연결",
    "auth.sso_unknown": "등록되지 않은 통합 로그인",
    "document.delete": "자료 삭제",
    "document.download": "원본 내려받기",
    "document.upload": "자료 올림",
    "document.view": "자료 열람",
    "egress.blocked_confidential": "기밀어 포함 외부 요청 차단",
    "egress.blocked_host": "허용되지 않은 외부 요청 차단",
    "egress.request": "외부 자료 요청",
    "evidence.add": "근거 등록",
    "export.model": "엑셀 내려받기",
    "export.report": "보고서 내려받기",
    "gate.return": "반려",
    "graph.update": "단계 변경",
    "input.update": "입력 수정",
    "institution.defaults": "기본 문구 수정",
    "institution.update": "기관 정보 수정",
    "job.enqueue": "분석 요청",
    "job.failed": "작업 실패",
    "job.requeued": "작업 재시도",
    "key.rotate": "암호화 키 교체",
    "llm.blocked": "LLM 호출 차단",
    "llm.call": "LLM 호출",
    "llm.unavailable": "LLM 사용 불가",
    "mfa.enable": "2단계 인증 등록",
    "mfa.reset": "2단계 인증 초기화",
    "password.change": "비밀번호 변경",
    "project.create": "프로젝트 생성",
    "project.delete": "프로젝트 삭제",
    "project.engagement": "평가 기본사항 수정",
    "project.member_add": "참여자 추가",
    "project.member_remove": "참여자 제외",
    "project.purge_skipped": "보존 기간 삭제 보류",
    "project.retention": "보존 기간 변경",
    "project.revision": "개정판 생성",
    "proposal.accept": "제안 채택",
    "proposal.created": "제안 생성",
    "proposal.reject": "제안 기각",
    "proposal.rejected": "제안 자동 기각",
    "pilot.report": "파일럿 지표 조회",
    "quality.checklist": "점검표 변경",
    "quality.review": "품질관리 점검",
    "reference.install": "기준표 설치",
    "reference.institution": "기관 기준표 등록",
    "report.add_sentence": "보고서 문장 추가",
    "report.approve_section": "보고서 섹션 승인",
    "report.assign": "보고서 섹션 담당 지정",
    "review.signoff": "검토 승인 (복수 검토)",
    "approval.line": "결재선 지정",
    "approval.policy": "결재 정책 변경",
    "report.assessors": "보고서 평가자 적격성 표 갱신",
    "report.edit": "보고서 문장 수정",
    "report.issue": "보고서 발행",
    "report.remove_sentence": "보고서 문장 삭제",
    "report.template": "기관 양식 등록",
    "report.template_cleared": "기관 양식 해제",
    "session.revoke": "세션 종료",
    "terms.update": "기밀어 사전 수정",
    "time.baseline": "기존 방식 예상 시간",
    "time.log": "작업 시간 기록",
    "time.remove": "작업 시간 삭제",
    "upload.infected": "악성 파일 차단",
    "upload.scan_error": "백신 검사 오류",
    "user.active": "계정 활성 상태 변경",
    "user.create": "사용자 생성",
    "user.qualification": "평가자 자격 수정",
    "user.roles": "역할 변경",
    "user.sso_link": "통합 로그인 식별자 등록",
}


def _escape(text: str) -> str:
    import html

    return html.escape(text)


@dataclass(frozen=True)
class Ui:
    """라우터가 쓰는 공통 도우미 (create_app이 만든다)."""

    back: Callable[..., RedirectResponse]
    check_csrf: Callable[[Request], Awaitable[None]]
    csrf_token: Callable[[Request], str]
    flash: Callable[..., None]
    oidc: OidcClient | None
    page: Callable[..., HTMLResponse]
    service: ProjectService
    user_of: Callable[[Request], User]
    form_views: list[FormView] = field(default_factory=list)

    def shows_form(
        self, pattern: str, url: str, render: Callable[..., Awaitable[Response]]
    ) -> None:
        """``pattern`` 주소로 보낸 저장이 실패하면 ``render`` 화면에 보낸 값을 다시 채운다."""
        self.form_views.append(FormView(re.compile(pattern), url, render))
