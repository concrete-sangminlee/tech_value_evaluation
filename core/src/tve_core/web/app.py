"""워크벤치 웹 앱: 서버 렌더링 화면 + JSON API (ADR-0006).

화면은 JS 없이 HTML 폼만으로 동작한다 (폐쇄망·보안 심사 대응). 모든 변경 요청은 세션의
CSRF 토큰을 확인한다.

    uvicorn tve_core.web.app:create_app --factory
"""

from __future__ import annotations

import logging
import secrets
import time
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml
from fastapi import FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from ..agents.proposals import FINDING_TOPICS, PARAMETERS
from ..auth import AuthorizationError, Role, User
from ..engagement import Engagement
from ..graph import GraphLockedError, GraphOrderError
from ..institution import InstitutionProfile, Qualification
from ..logs import request_id, setup_logging
from ..quality import DEFAULT_CHECKLIST, HINTS
from ..service import PURPOSES, NotFoundError, ProjectService, Settings, StateError
from ..sso import OidcClient, SsoError
from . import forms
from .quality_view import quality_hints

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
    "quality.checklist": "점검표 변경",
    "quality.review": "품질관리 점검",
    "reference.install": "기준표 설치",
    "reference.institution": "기관 기준표 등록",
    "report.add_sentence": "보고서 문장 추가",
    "report.approve_section": "보고서 섹션 승인",
    "report.edit": "보고서 문장 수정",
    "report.issue": "보고서 발행",
    "report.template": "기관 양식 등록",
    "report.template_cleared": "기관 양식 해제",
    "session.revoke": "세션 종료",
    "terms.update": "기밀어 사전 수정",
    "upload.infected": "악성 파일 차단",
    "upload.scan_error": "백신 검사 오류",
    "user.active": "계정 활성 상태 변경",
    "user.create": "사용자 생성",
    "user.qualification": "평가자 자격 수정",
    "user.roles": "역할 변경",
    "user.sso_link": "통합 로그인 식별자 등록",
}


def create_app(service: ProjectService | None = None) -> FastAPI:
    if service is None:
        setup_logging()
        service = ProjectService(Settings.from_env())
    app = FastAPI(title="기술가치평가 워크벤치", docs_url=None, redoc_url=None)
    app.state.service = service
    oidc = OidcClient(service.settings.oidc, service.transport) if service.settings.oidc else None
    app.state.oidc = oidc
    app.add_middleware(
        SessionMiddleware,
        secret_key=service.settings.secret_key,
        same_site="strict",
        max_age=8 * 3600,
        session_cookie="tve_session",
        https_only=service.settings.secure_cookies,
    )
    app.add_middleware(BodyLimit)

    @app.middleware("http")
    async def access_log(request: Request, call_next: Any) -> Response:
        """요청 ID와 접근 로그 (경로 형식·상태·소요 시간만, 본문·쿼리 없음)."""
        rid = request.headers.get("x-request-id", "")[:64] or secrets.token_hex(8)
        token = request_id.set(rid)
        started = time.monotonic()
        try:
            response: Response = await call_next(request)
        finally:
            request_id.reset(token)
        route = request.scope.get("route")
        log.info(
            "request",
            extra={
                "request_id": rid,
                "method": request.method,
                "route": getattr(route, "path", "?"),
                "status": response.status_code,
                "ms": round((time.monotonic() - started) * 1000, 1),
                "user": getattr(getattr(request.state, "user", None), "username", None),
            },
        )
        response.headers["X-Request-ID"] = rid
        return response

    @app.middleware("http")
    async def security_headers(request: Request, call_next: Any) -> Response:
        response: Response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self'; form-action 'self'; "
            "frame-ancestors 'none'; base-uri 'none'",
        )
        if not request.url.path.startswith("/static/"):
            response.headers.setdefault("Cache-Control", "no-store")
        if service.settings.secure_cookies:
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        return response

    @app.get("/healthz")
    async def healthz() -> Any:
        from sqlalchemy import text

        from .. import __version__

        with service.db.session() as s:
            s.execute(text("select 1"))
        return {"status": "ok", "version": __version__, "profile": service.settings.profile}

    templates = Jinja2Templates(directory=str(HERE / "templates"))
    templates.env.globals.update(
        PARAMETERS=PARAMETERS,
        FINDING_TOPICS=FINDING_TOPICS,
        AGENT_LABELS=AGENT_LABELS,
        PURPOSES=PURPOSES,
    )
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")

    # ------------------------------------------------------------------ 공통

    def csrf_token(request: Request) -> str:
        token = request.session.get("csrf")
        if not token:
            token = secrets.token_urlsafe(32)
            request.session["csrf"] = token
        return str(token)

    async def check_csrf(request: Request) -> None:
        expected = request.session.get("csrf")
        # 본문을 읽기 전에 거른다: 세션·로그인이 없는 요청의 큰 본문을 해석하지 않는다
        if not expected:
            raise HTTPException(403, "CSRF 토큰이 올바르지 않습니다")
        if not request.session.get("sid") and request.url.path not in PUBLIC_POSTS:
            raise LoginRequired()
        provided = request.headers.get("x-csrf-token")
        if provided is None and request.headers.get("content-type", "").startswith(
            ("application/x-www-form-urlencoded", "multipart/form-data")
        ):
            provided = str((await request.form()).get("csrf", ""))
        if not expected or not provided or not secrets.compare_digest(str(expected), provided):
            raise HTTPException(403, "CSRF 토큰이 올바르지 않습니다")

    def user_of(request: Request) -> User:
        cached = getattr(request.state, "user", None)
        if isinstance(cached, User):
            return cached
        user = service.resolve_session(request.session.get("sid"))
        if user is None:
            request.session.pop("sid", None)
            raise LoginRequired()
        request.state.user = user
        if not request.url.path.startswith(ACCOUNT_PATHS) and service.account_actions(user):
            raise AccountActionRequired()
        return user

    def flash(request: Request, message: str, kind: str = "info") -> None:
        request.session.setdefault("flash", []).append({"kind": kind, "message": message})

    def page(request: Request, name: str, **context: Any) -> HTMLResponse:
        messages = request.session.pop("flash", [])
        user = None
        if request.session.get("sid"):
            try:
                user = user_of(request)
            except (LoginRequired, AccountActionRequired):
                user = getattr(request.state, "user", None)
        return templates.TemplateResponse(
            request,
            name,
            {"user": user, "csrf": csrf_token(request), "messages": messages, **context},
        )

    def back(pid: str, anchor: str = "") -> RedirectResponse:
        return RedirectResponse(f"/projects/{pid}{anchor}", status_code=303)

    def wants_json(request: Request) -> bool:
        return request.url.path.startswith("/api/")

    @app.exception_handler(LoginRequired)
    async def _login(request: Request, exc: LoginRequired) -> Response:
        if wants_json(request):
            return JSONResponse({"error": "로그인이 필요합니다"}, status_code=401)
        return RedirectResponse("/login", status_code=303)

    @app.exception_handler(AccountActionRequired)
    async def _account(request: Request, exc: AccountActionRequired) -> Response:
        if wants_json(request):
            return JSONResponse({"error": "계정 설정을 먼저 마치세요"}, status_code=403)
        return RedirectResponse("/account", status_code=303)

    def _back(request: Request) -> str:
        """실패한 POST 뒤 돌아갈 곳: 같은 출처의 이전 화면, 없으면 요청 경로로 짐작한다."""
        referer = urlsplit(request.headers.get("referer") or "")
        safe = referer.path.startswith("/") and not referer.path.startswith(("//", "/\\"))
        if safe and (not referer.netloc or referer.netloc == request.url.netloc):
            return referer.path + (f"?{referer.query}" if referer.query else "")
        parts = request.url.path.strip("/").split("/")
        if len(parts) >= 2 and parts[0] in ("projects", "admin"):
            return "/" + "/".join(parts[:2]) if parts[0] == "projects" else f"/admin/{parts[1]}"
        return "/"

    titles = {
        400: "입력을 확인하세요",
        403: "권한이 없습니다",
        404: "찾을 수 없습니다",
        405: "지원하지 않는 요청입니다",
        409: "지금 상태에서는 할 수 없습니다",
        413: "요청이 너무 큽니다",
        422: "입력 형식이 맞지 않습니다",
    }

    def error_page(status: int, message: str) -> HTMLResponse:
        title = _escape(titles.get(status, "오류"))
        return HTMLResponse(
            '<!doctype html><html lang="ko"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{title}</title><link rel="stylesheet" href="/static/style.css"></head>'
            f'<body><main><section class="card"><h1>{title}</h1><p>{_escape(message)}</p>'
            '<p><a href="/">처음 화면으로</a></p></section></main></body></html>',
            status_code=status,
        )

    async def _handled(request: Request, exc: Exception, status: int) -> Response:
        if wants_json(request) or request.method == "GET":
            if wants_json(request):
                return JSONResponse({"error": str(exc)}, status_code=status)
            return error_page(status, str(exc))
        flash(request, str(exc), "error")
        return RedirectResponse(_back(request), status_code=303)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException) -> Response:
        detail = exc.detail if isinstance(exc.detail, str) else ""
        if exc.status_code == 405:
            detail = (
                detail if detail != "Method Not Allowed" else "주소를 직접 열 수 없는 작업입니다"
            )
        elif exc.status_code == 404 and detail == "Not Found":
            detail = "요청한 화면이 없습니다"
        if wants_json(request):
            return JSONResponse({"error": detail}, status_code=exc.status_code, headers=exc.headers)
        return error_page(exc.status_code, detail or titles.get(exc.status_code, "오류"))

    @app.exception_handler(RequestValidationError)
    async def _form_error(request: Request, exc: RequestValidationError) -> Response:
        missing = sorted({str(e["loc"][-1]) for e in exc.errors() if e.get("type") == "missing"})
        message = (
            f"빠진 입력이 있습니다: {', '.join(missing)}"
            if missing
            else "입력 형식이 맞지 않습니다"
        )
        if wants_json(request):
            return JSONResponse({"error": message}, status_code=422)
        if request.method != "GET":
            flash(request, message, "error")
            return RedirectResponse(_back(request), status_code=303)
        return error_page(422, message)

    def handler_for(status: int) -> Any:
        async def handler(request: Request, exc: Exception) -> Response:
            return await _handled(request, exc, status)

        return handler

    for exc_type, status in [
        (AuthorizationError, 403),
        (NotFoundError, 404),
        (StateError, 409),
        (GraphOrderError, 409),
        (GraphLockedError, 409),
        (ValueError, 400),
    ]:
        app.add_exception_handler(exc_type, handler_for(status))

    # ------------------------------------------------------------------ 로그인·설정

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request) -> Response:
        if not service.has_users():
            return RedirectResponse("/setup", status_code=303)
        return page(request, "login.html", sso_label=oidc.config.label if oidc else None)

    def start_session(request: Request, username: str) -> None:
        request.session.clear()  # 세션 고정 공격 방지: 로그인 시 새 세션
        request.session["sid"] = service.create_session(username, request.headers.get("user-agent"))
        csrf_token(request)

    @app.post("/login")
    async def login(request: Request, username: str = Form(), password: str = Form()) -> Response:
        await check_csrf(request)
        user, status = service.login(username, password)
        if user is None:
            flash(
                request,
                "로그인 시도가 너무 많아 잠시 잠겼습니다"
                if status == "locked"
                else "아이디 또는 비밀번호가 맞지 않습니다",
                "error",
            )
            return RedirectResponse("/login", status_code=303)
        if status == "mfa":
            request.session.clear()
            request.session["mfa_user"] = user.username
            request.session["mfa_at"] = time.time()
            csrf_token(request)
            return RedirectResponse("/login/mfa", status_code=303)
        start_session(request, user.username)
        return RedirectResponse("/", status_code=303)

    @app.get("/login/sso")
    async def sso_start(request: Request) -> Response:
        if oidc is None:
            raise HTTPException(404, "통합 로그인이 설정되지 않았습니다")
        url, pending = oidc.start()
        request.session["sso"] = pending
        return RedirectResponse(url, status_code=303)

    @app.get("/login/sso/callback")
    async def sso_callback(
        request: Request, code: str = "", state: str = "", error: str = ""
    ) -> Response:
        if oidc is None:
            raise HTTPException(404, "통합 로그인이 설정되지 않았습니다")
        pending = request.session.pop("sso", None) or {}
        try:
            if error:
                raise SsoError(f"IdP 오류: {error}")
            claims = oidc.finish(code, state, pending)
            user = service.sso_login(
                claims, oidc.config.username_claim, auto_link=oidc.config.auto_link
            )
        except (SsoError, AuthorizationError) as exc:
            service.audit.append("sso", "auth.sso_failed", None, {"reason": str(exc)[:200]})
            flash(request, f"통합 로그인 실패: {exc}", "error")
            return RedirectResponse("/login", status_code=303)
        start_session(request, user.username)
        return RedirectResponse("/", status_code=303)

    @app.get("/login/mfa", response_class=HTMLResponse)
    async def mfa_page(request: Request) -> Response:
        if not request.session.get("mfa_user"):
            return RedirectResponse("/login", status_code=303)
        return page(request, "login_mfa.html")

    @app.post("/login/mfa")
    async def mfa_login(request: Request, code: str = Form()) -> Response:
        await check_csrf(request)
        username = request.session.get("mfa_user")
        started = float(request.session.get("mfa_at") or 0)
        if not username or time.time() - started > MFA_PENDING_SECONDS:
            request.session.clear()
            flash(request, "인증 시간이 지났습니다. 다시 로그인하세요", "error")
            return RedirectResponse("/login", status_code=303)
        if not service.verify_second_factor(str(username), code):
            flash(request, "인증 코드가 맞지 않습니다", "error")
            return RedirectResponse("/login/mfa", status_code=303)
        start_session(request, str(username))
        return RedirectResponse("/", status_code=303)

    @app.post("/logout")
    async def logout(request: Request) -> Response:
        await check_csrf(request)
        service.end_session(request.session.get("sid"))
        request.session.clear()
        return RedirectResponse("/login", status_code=303)

    @app.get("/setup", response_class=HTMLResponse)
    async def setup_page(request: Request) -> Response:
        if service.has_users():
            return RedirectResponse("/login", status_code=303)
        return page(request, "setup.html")

    @app.post("/setup")
    async def setup(
        request: Request, username: str = Form(), display_name: str = Form(), password: str = Form()
    ) -> Response:
        await check_csrf(request)
        if service.has_users():
            raise HTTPException(403, "이미 설정되었습니다")
        service.create_user(username, display_name, password, [Role.ADMIN])
        flash(request, "관리자 계정을 만들었습니다. 로그인하세요")
        return RedirectResponse("/login", status_code=303)

    @app.get("/account", response_class=HTMLResponse)
    async def account_page(request: Request) -> Response:
        user = user_of(request)
        return page(
            request,
            "account.html",
            account=service.account(user),
            actions=service.account_actions(user),
            enrollment=service.mfa_pending(user),
            recovery=None,
            qualification=service.qualification(user.username),
        )

    @app.post("/account/qualification")
    async def account_qualification(request: Request) -> Response:
        await check_csrf(request)
        form = await request.form()
        service.set_qualification(user_of(request), str(form.get("qualification") or ""))
        flash(request, "자격·경력을 저장했습니다. 다음 보고서 초안부터 반영됩니다")
        return RedirectResponse("/account#qualification", status_code=303)

    @app.post("/account/password")
    async def account_password(
        request: Request, current: str = Form(), new: str = Form(), confirm: str = Form()
    ) -> Response:
        await check_csrf(request)
        user = user_of(request)
        if new != confirm:
            raise ValueError("새 비밀번호 확인이 맞지 않습니다")
        service.change_password(user, current, new)
        service.revoke_sessions(user, user.username, "비밀번호 변경")
        start_session(request, user.username)
        flash(request, "비밀번호를 바꿨습니다. 다른 기기의 로그인은 끊겼습니다")
        return RedirectResponse("/account", status_code=303)

    @app.post("/account/mfa/start")
    async def account_mfa_start(request: Request) -> Response:
        await check_csrf(request)
        # 등록 중인 비밀값은 서버(DB, 암호화)에만 두고 쿠키에 싣지 않는다
        service.mfa_begin(user_of(request))
        return RedirectResponse("/account#mfa", status_code=303)

    @app.post("/account/mfa/confirm")
    async def account_mfa_confirm(request: Request, code: str = Form()) -> Response:
        await check_csrf(request)
        user = user_of(request)
        codes = service.mfa_confirm(user, code)
        # 복구 코드는 이 응답에서 한 번만 보여 준다 (세션 쿠키에 저장하지 않음)
        flash(request, "2단계 인증을 켰습니다. 복구 코드를 안전한 곳에 보관하세요")
        return page(
            request,
            "account.html",
            account=service.account(user),
            actions=service.account_actions(user),
            enrollment=None,
            recovery=codes,
            qualification=service.qualification(user.username),
        )

    @app.post("/admin/users/{username}/reset-password")
    async def admin_reset_password(
        request: Request, username: str, temporary: str = Form()
    ) -> Response:
        await check_csrf(request)
        service.reset_password(user_of(request), username, temporary)
        flash(
            request, f"{username}의 비밀번호를 임시 비밀번호로 초기화했습니다 (첫 로그인 때 변경)"
        )
        return RedirectResponse("/admin/users", status_code=303)

    @app.post("/admin/users/{username}/reset-mfa")
    async def admin_reset_mfa(request: Request, username: str) -> Response:
        await check_csrf(request)
        service.mfa_reset(user_of(request), username)
        flash(request, f"{username}의 2단계 인증을 초기화했습니다")
        return RedirectResponse("/admin/users", status_code=303)

    @app.post("/admin/users/{username}/sso")
    async def admin_link_sso(request: Request, username: str) -> Response:
        await check_csrf(request)
        form = await request.form()
        subject = str(form.get("subject") or "").strip() or None
        service.link_sso(user_of(request), username, subject)
        flash(
            request,
            f"{username}을(를) 통합 로그인 식별자에 연결했습니다 (로컬 비밀번호 로그인 막힘)"
            if subject
            else f"{username}의 통합 로그인 연결을 풀었습니다",
        )
        return RedirectResponse("/admin/users", status_code=303)

    @app.get("/admin/users", response_class=HTMLResponse)
    async def users_page(request: Request) -> Response:
        user = user_of(request)
        if not user.has(Role.ADMIN):
            raise AuthorizationError("관리자만 볼 수 있습니다")
        return page(
            request,
            "users.html",
            roles=list(Role),
            users=service.list_users(user),
            sessions=service.active_sessions(user),
        )

    @app.post("/admin/users/{username}/roles")
    async def admin_set_roles(request: Request, username: str) -> Response:
        await check_csrf(request)
        form = await request.form()
        roles = [Role(str(r)) for r in form.getlist("roles")]
        service.set_user_roles(user_of(request), username, roles)
        flash(request, f"{username}의 역할을 바꿨습니다 (로그인 세션은 끊었습니다)")
        return RedirectResponse("/admin/users", status_code=303)

    @app.post("/admin/users/{username}/active")
    async def admin_set_active(request: Request, username: str) -> Response:
        await check_csrf(request)
        form = await request.form()
        active = form.get("active") == "1"
        service.set_user_active(user_of(request), username, active)
        flash(request, f"{username}을(를) {'다시 활성화' if active else '비활성화'}했습니다")
        return RedirectResponse("/admin/users", status_code=303)

    @app.post("/admin/users/{username}/revoke")
    async def revoke_user_sessions(request: Request, username: str) -> Response:
        await check_csrf(request)
        count = service.revoke_sessions(user_of(request), username, "관리자 화면")
        flash(request, f"{username}의 세션 {count}개를 끊었습니다")
        return RedirectResponse("/admin/users", status_code=303)

    @app.post("/admin/users")
    async def add_user(request: Request) -> Response:
        await check_csrf(request)
        user = user_of(request)
        form = await request.form()
        roles = [Role(str(r)) for r in form.getlist("roles")]
        service.create_user(
            str(form["username"]), str(form["display_name"]), str(form["password"]), roles, by=user
        )
        flash(request, f"사용자 {form['username']}을(를) 만들었습니다")
        return RedirectResponse("/admin/users", status_code=303)

    @app.get("/admin/references", response_class=HTMLResponse)
    async def references_page(request: Request) -> Response:
        user = user_of(request)
        if not user.has(Role.ADMIN):
            raise AuthorizationError("관리자만 볼 수 있습니다")
        return page(
            request,
            "references.html",
            tables=service.reference_tables(),
            trusted=bool(service.settings.refpack_trusted_keys),
        )

    @app.post("/admin/references/pack")
    async def install_pack(request: Request, file: UploadFile) -> Response:
        await check_csrf(request)
        result = service.install_reference_pack(user_of(request), await file.read())
        flash(
            request,
            f"기준 데이터 팩 {result['pack']} {result['version']} 설치: "
            + ", ".join(result["tables"]),
        )
        return RedirectResponse("/admin/references", status_code=303)

    @app.post("/admin/references/table")
    async def add_table(request: Request, file: UploadFile) -> Response:
        await check_csrf(request)
        raw = await file.read()
        table_id = service.add_institution_table(user_of(request), raw.decode("utf-8"))
        flash(request, f"기관 기준표 {table_id}를 등록했습니다")
        return RedirectResponse("/admin/references", status_code=303)

    def institution_view(
        request: Request,
        *,
        error: str = "",
        defaults_form: dict[str, Any] | None = None,
        checklist_form: dict[str, str] | None = None,
    ) -> HTMLResponse:
        """기관 정보 화면. 저장에 실패하면 적은 내용을 다시 보여 준다 (긴 점검표를 잃지 않게)."""
        user = user_of(request)
        if not user.has(Role.ADMIN):
            raise AuthorizationError("관리자만 볼 수 있습니다")
        if error:
            flash(request, error, "error")
        checklist = service.quality_checklist()
        response = page(
            request,
            "institution.html",
            institution=service.institution(),
            defaults=defaults_form or service.engagement_defaults().model_dump(),
            builtin=Engagement.for_purpose("ip_collateral"),
            builtin_in_kind=Engagement.for_purpose("in_kind_contribution").standards,
            checklist=checklist,
            checklist_form=checklist_form
            or {"name": checklist.name, "version": checklist.version, "text": checklist.to_text()},
            default_checklist=DEFAULT_CHECKLIST,
            hint_names=list(HINTS.values()),
            all_qualifications=list(Qualification),
            template=service.report_template_info(),
        )
        if error:
            response.status_code = 400
        return response

    @app.get("/admin/institution", response_class=HTMLResponse)
    async def institution_page(request: Request) -> Response:
        return institution_view(request)

    @app.post("/admin/institution/template")
    async def upload_template(request: Request, file: UploadFile) -> Response:
        await check_csrf(request)
        service.set_report_template(
            user_of(request), file.filename or "template.docx", await file.read()
        )
        flash(request, "보고서 양식을 등록했습니다. 다음 DOCX부터 적용됩니다")
        return RedirectResponse("/admin/institution", status_code=303)

    @app.post("/admin/institution/template/clear")
    async def clear_template(request: Request) -> Response:
        await check_csrf(request)
        service.clear_report_template(user_of(request))
        flash(request, "보고서 양식을 기본값으로 되돌렸습니다")
        return RedirectResponse("/admin/institution", status_code=303)

    @app.post("/admin/institution")
    async def save_institution(request: Request) -> Response:
        await check_csrf(request)
        form = await request.form()
        valid_until = str(form.get("valid_until") or "")
        profile = InstitutionProfile(
            name=str(form.get("name", "")).strip(),
            head=str(form.get("head", "")).strip()[:128],
            qualifications=[Qualification(str(q)) for q in form.getlist("qualifications")],
            designation=str(form.get("designation") or "").strip() or None,
            valid_until=date.fromisoformat(valid_until) if valid_until else None,
        )
        service.set_institution(user_of(request), profile)
        flash(request, "기관 정보를 저장했습니다")
        return RedirectResponse("/admin/institution", status_code=303)

    @app.post("/admin/institution/defaults")
    async def save_engagement_defaults(request: Request) -> Response:
        await check_csrf(request)
        form = await request.form()
        data: dict[str, Any] = {
            k: str(form.get(k) or "") for k in ("value_basis", "standards", "standards_in_kind")
        }
        data["limitations"] = str(form.get("limitations") or "").splitlines()
        try:
            service.set_engagement_defaults(user_of(request), data)
        except ValueError as exc:
            return institution_view(request, error=str(exc), defaults_form=data)
        flash(request, "평가 기본사항 기본 문구를 저장했습니다. 새로 만드는 평가부터 적용됩니다")
        return RedirectResponse("/admin/institution#defaults", status_code=303)

    @app.post("/admin/institution/checklist")
    async def save_checklist(request: Request) -> Response:
        await check_csrf(request)
        form = await request.form()
        fields = {k: str(form.get(k) or "") for k in ("name", "version", "text")}
        try:
            checklist = service.set_quality_checklist(
                user_of(request), fields["text"], fields["name"], fields["version"]
            )
        except ValueError as exc:
            return institution_view(request, error=str(exc), checklist_form=fields)
        flash(request, f"점검표를 등록했습니다: {checklist.title}, 항목 {len(checklist.items)}개")
        return RedirectResponse("/admin/institution#checklist", status_code=303)

    @app.post("/admin/institution/checklist/clear")
    async def clear_checklist(request: Request) -> Response:
        await check_csrf(request)
        service.clear_quality_checklist(user_of(request))
        flash(request, "기본 점검표(실무가이드 <표 8>)로 되돌렸습니다")
        return RedirectResponse("/admin/institution#checklist", status_code=303)

    # ------------------------------------------------------------------ 프로젝트 화면

    @app.get("/", response_class=HTMLResponse)
    async def home(request: Request) -> Response:
        user = user_of(request)
        return page(
            request,
            "projects.html",
            projects=service.list_projects(user),
            today=date.today().isoformat(),
        )

    @app.post("/projects")
    async def create_project(
        request: Request,
        name: str = Form(),
        valuation_date: date = Form(),
        purpose: str = Form("ip_collateral"),
    ) -> Response:
        await check_csrf(request)
        pid = service.create_project(user_of(request), name, valuation_date, purpose)
        if purpose == "in_kind_contribution" and not service.institution().in_kind_basis(
            valuation_date, venture_company=True
        ):
            flash(
                request,
                "현물출자 평가 자격(기술이전법 제35조 기술평가기관 등)이 등록되어 있지 않습니다. "
                "자격 없이는 보고서를 승인·발행할 수 없습니다",
                "error",
            )
        return back(pid)

    @app.get("/projects/{pid}", response_class=HTMLResponse)
    async def project_page(request: Request, pid: str) -> Response:
        user = user_of(request)
        draft, errors = service.input_draft(user, pid)
        latest = service.latest_valuation(user, pid)
        report = service.latest_report(user, pid)
        engagement = service.engagement(user, pid)
        return page(
            request,
            "project.html",
            project=service.project(user, pid),
            documents=service.documents(user, pid),
            proposals=service.proposals(user, pid),
            findings=service.findings(user, pid),
            evidence=service.evidence(user, pid),
            input_yaml=yaml.safe_dump(draft, allow_unicode=True, sort_keys=False),
            input_errors=errors,
            valuation=latest[2] if latest else None,
            review_comments=service.review_comments(user, pid),
            report=report[1] if report else None,
            qa=report[2] if report else None,
            terms=service.terms(user, pid),
            llm_ready=service.gateway is not None,
            usage=service.usage(user, pid),
            members=service.members(user, pid),
            engagement=engagement,
            checklist=service.quality_checklist(),
            quality=service.quality_review(user, pid),
            hints=quality_hints(
                report[2] if report else None,
                engagement,
                draft,
                service.input_notes(user, pid),
                latest[2] if latest else None,
            ),
        )

    @app.post("/projects/{pid}/engagement")
    async def save_engagement(request: Request, pid: str) -> Response:
        await check_csrf(request)
        form = await request.form()
        fields = ("client", "client_request", "scope", "value_basis", "method_rationale")
        data: dict[str, Any] = {k: str(form.get(k) or "") for k in (*fields, "standards")}
        data["limitations"] = str(form.get("limitations") or "").splitlines()
        service.save_engagement(user_of(request), pid, data)
        flash(request, "평가 기본사항을 저장했습니다")
        return back(pid, "#engagement")

    @app.post("/projects/{pid}/documents")
    async def upload(request: Request, pid: str, file: UploadFile) -> Response:
        await check_csrf(request)
        data = await file.read()
        doc = service.upload(user_of(request), pid, file.filename or "upload", data)
        flash(
            request,
            f"{doc.filename}: {doc.doc_type.label}, 블록 {len(doc.blocks)}개"
            + (f", 경고 {len(doc.warnings)}건" if doc.warnings else ""),
        )
        return back(pid, "#documents")

    @app.post("/projects/{pid}/terms")
    async def terms(request: Request, pid: str, terms: str = EMPTY_FORM) -> Response:
        await check_csrf(request)
        service.set_terms(
            user_of(request), pid, [t.strip() for t in terms.splitlines() if t.strip()]
        )
        flash(request, "기밀어 사전을 저장했습니다")
        return back(pid, "#terms")

    @app.post("/projects/{pid}/analysis")
    async def analysis(request: Request, pid: str) -> Response:
        await check_csrf(request)
        agents = [str(a) for a in (await request.form()).getlist("agents")]
        job_id = service.run_analysis(user_of(request), pid, agents or None)
        job = service.job(user_of(request), job_id)
        flash(
            request,
            f"분석 작업 {job_id}: {job['status']}" + (f" ({job['error']})" if job["error"] else ""),
            "error" if job["status"] == "failed" else "info",
        )
        return back(pid, "#proposals")

    @app.post("/projects/{pid}/proposals/{prop}/{decision}")
    async def decide(request: Request, pid: str, prop: str, decision: str) -> Response:
        await check_csrf(request)
        if decision not in ("accept", "reject"):
            raise HTTPException(404)
        p = service.decide(user_of(request), pid, prop, decision == "accept")
        flash(request, f"{p.label}: {'수용' if decision == 'accept' else '거절'}")
        return back(pid, "#proposals")

    @app.post("/projects/{pid}/input")
    async def save_input(request: Request, pid: str, input_yaml: str = Form()) -> Response:
        await check_csrf(request)
        try:
            data = yaml.safe_load(input_yaml)
        except yaml.YAMLError as exc:
            raise ValueError(f"YAML 형식 오류: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("입력은 YAML 매핑이어야 합니다")
        errors = service.set_input(user_of(request), pid, data)
        flash(
            request,
            "입력을 저장했습니다"
            + (f" (미완성 항목 {len(errors)}개)" if errors else " (검증 통과)"),
        )
        return back(pid, "#input")

    @app.post("/projects/{pid}/confirm")
    async def confirm(request: Request, pid: str) -> Response:
        await check_csrf(request)
        service.confirm_parameters(user_of(request), pid)
        flash(request, "파라미터를 확정했습니다")
        return back(pid, "#valuation")

    @app.post("/projects/{pid}/valuation")
    async def valuation(request: Request, pid: str) -> Response:
        await check_csrf(request)
        result = service.run_valuation(user_of(request), pid)
        flash(request, f"기술가치 {result.tech_value:,.1f}{result.meta.currency_unit.value}")
        return back(pid, "#valuation")

    @app.post("/projects/{pid}/report")
    async def report(request: Request, pid: str) -> Response:
        await check_csrf(request)
        _, qa = service.build_report(user_of(request), pid)
        flash(
            request,
            f"보고서 초안을 만들었습니다: QA 오류 {len(qa.errors)}건, 경고 {len(qa.warnings)}건",
        )
        return RedirectResponse(f"/projects/{pid}/report", status_code=303)

    @app.get("/projects/{pid}/report", response_class=HTMLResponse)
    async def report_page(request: Request, pid: str) -> Response:
        user = user_of(request)
        rep = service.latest_report(user, pid)
        if rep is None:
            raise StateError("보고서 초안이 없습니다")
        latest = service.latest_valuation(user, pid)
        assert latest is not None
        from ..reports.builder import evidence_numbers
        from ..reports.placeholders import Resolver
        from ..reports.render import render_text

        spec = service._spec(latest[1].meta.purpose.value)
        resolver = Resolver(
            latest[1],
            latest[2],
            spec.clauses,
            spec.validity,
            service.report_meta(latest[1]),
            draft=rep[1],
        )
        return page(
            request,
            "report.html",
            project=service.project(user, pid),
            draft=rep[1],
            qa=rep[2],
            render=lambda t: render_text(resolver, t),
            numbers=evidence_numbers(rep[1]),
            evidence=list(service.evidence(user, pid).values()),
        )

    @app.post("/projects/{pid}/report/sentences/{sid}")
    async def edit_sentence(request: Request, pid: str, sid: str, text: str = Form()) -> Response:
        await check_csrf(request)
        form = await request.form()
        # 근거 선택 칸이 있는 화면에서만 근거를 바꾼다 (없으면 그대로 둔다)
        cited = [str(v) for v in form.getlist("evidence")] if "evidence_shown" in form else None
        service.edit_sentence(user_of(request), pid, sid, text, cited)
        return RedirectResponse(f"/projects/{pid}/report#{sid}", status_code=303)

    @app.post("/projects/{pid}/report/sections/{sec}/sentences")
    async def add_sentence(request: Request, pid: str, sec: str, text: str = Form()) -> Response:
        await check_csrf(request)
        form = await request.form()
        cited = [str(v) for v in form.getlist("evidence")]
        service.add_sentence(user_of(request), pid, sec, text, cited)
        return RedirectResponse(f"/projects/{pid}/report#{sec}", status_code=303)

    @app.post("/projects/{pid}/report/sections/{sec}/approve")
    async def approve_section(request: Request, pid: str, sec: str) -> Response:
        await check_csrf(request)
        service.approve_section(user_of(request), pid, sec)
        return RedirectResponse(f"/projects/{pid}/report#{sec}", status_code=303)

    @app.post("/projects/{pid}/gates/{gate}")
    async def gate(request: Request, pid: str, gate: str) -> Response:
        await check_csrf(request)
        if gate not in ("review", "approval"):
            raise HTTPException(404)
        form = await request.form()
        checklist = _checklist(form) if gate == "review" else None
        service.pass_gate(user_of(request), pid, gate, checklist)  # type: ignore[arg-type]
        flash(request, "검토를 승인했습니다" if gate == "review" else "최종 승인했습니다")
        return back(pid, "#gates")

    def _checklist(form: Any) -> dict[str, dict[str, str]] | None:
        """점검표 칸(q.항목, n.항목)을 모은다. 점검표가 없는 요청이면 None."""
        if not any(str(k).startswith("q.") or str(k).startswith("n.") for k in form):
            return None
        return {
            item_id: {
                "verdict": str(form.get(f"q.{item_id}") or ""),
                "note": str(form.get(f"n.{item_id}") or ""),
            }
            for item_id in service.quality_checklist().ids
        }

    @app.post("/projects/{pid}/return")
    async def return_project(request: Request, pid: str) -> Response:
        await check_csrf(request)
        form = await request.form()
        service.return_to_evaluator(
            user_of(request), pid, str(form.get("comment") or ""), _checklist(form)
        )
        flash(request, "평가자에게 반려했습니다. 검토·승인은 다시 해야 합니다")
        return back(pid, "#gates")

    @app.post("/projects/{pid}/issue")
    async def issue(request: Request, pid: str) -> Response:
        await check_csrf(request)
        service.issue(user_of(request), pid)
        flash(request, "보고서를 발행했습니다. 이 평가는 이제 잠깁니다")
        return back(pid, "#gates")

    @app.get("/projects/{pid}/inputs", response_class=HTMLResponse)
    async def inputs_page(request: Request, pid: str) -> Response:
        user = user_of(request)
        project = service.project(user, pid)
        draft, errors = service.input_draft(user, pid)
        return page(
            request,
            "inputs.html",
            project=project,
            draft=draft,
            errors=errors,
            notes=service.input_notes(user, pid),
            sections=forms.sections_for(project.purpose),
            preview=service.preview(user, pid),
            tax_options=[
                (t["id"], f"{t['title']} (v{t['version']})")
                for t in service.reference_tables()
                if "tax" in t["id"]
            ],
            locked=next(n for n in project.graph if n["id"] == "issued")["status"] == "done",
            f=forms,
        )

    @app.post("/projects/{pid}/inputs/{section_id}")
    async def save_inputs(request: Request, pid: str, section_id: str) -> Response:
        await check_csrf(request)
        user = user_of(request)
        section = forms.SECTION_BY_ID.get(section_id)
        if section is None:
            raise HTTPException(404, "알 수 없는 입력 섹션입니다")
        form = await request.form()
        values = {k: str(v) for k, v in form.items()}
        draft, _ = service.input_draft(user, pid)
        try:
            draft, notes = forms.apply_section(
                section,
                draft,
                service.input_notes(user, pid),
                values,
                lambda key: [str(v) for v in form.getlist(key)],
            )
        except forms.FormError as exc:
            flash(request, str(exc), "error")
            return RedirectResponse(f"/projects/{pid}/inputs#{section_id}", status_code=303)
        errors = service.save_input_section(user, pid, draft, notes, section_id)
        mine = forms.section_errors(section, errors)
        if mine:
            flash(request, f"{section.title}: 확인할 항목 {len(mine)}개", "error")
        else:
            flash(request, f"{section.title}을(를) 저장했습니다")
        return RedirectResponse(f"/projects/{pid}/inputs#{section_id}", status_code=303)

    @app.get("/projects/{pid}/documents/{doc_id}", response_class=HTMLResponse)
    async def document_page(request: Request, pid: str, doc_id: str, at: str = "") -> Response:
        user = user_of(request)
        doc = service.document(user, pid, doc_id)
        target = next((b.index for b in doc.blocks if b.anchor.locator == at), None)
        return page(
            request,
            "document.html",
            project=service.project(user, pid),
            doc=doc,
            at=at,
            target=target,
            cited={
                e.anchor.locator
                for e in service.evidence(user, pid).values()
                if e.document_id == doc.id and e.anchor is not None
            },
        )

    @app.post("/projects/{pid}/documents/{doc_id}/evidence")
    async def add_document_evidence(request: Request, pid: str, doc_id: str) -> Response:
        await check_csrf(request)
        form = await request.form()
        from ..evidence.models import Reliability

        try:
            block = int(str(form.get("block") or ""))
            reliability = Reliability(str(form.get("reliability") or "C"))
        except ValueError as exc:
            raise ValueError("근거로 등록할 위치·신뢰도를 확인하세요") from exc
        ev = service.add_document_evidence(
            user_of(request), pid, doc_id, block, reliability, str(form.get("note") or "")
        )
        flash(request, f"근거로 등록했습니다 ({ev.anchor}). 보고서 문장에서 고를 수 있습니다")
        return RedirectResponse(f"/projects/{pid}/documents/{doc_id}#b{block}", status_code=303)

    @app.get("/projects/{pid}/documents/{doc_id}/file")
    async def document_file(request: Request, pid: str, doc_id: str) -> Response:
        filename, data = service.document_file(user_of(request), pid, doc_id)
        from urllib.parse import quote

        return Response(
            data,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
                "Cache-Control": "no-store",
            },
        )

    @app.post("/projects/{pid}/documents/{doc_id}/delete")
    async def delete_document(request: Request, pid: str, doc_id: str) -> Response:
        await check_csrf(request)
        service.delete_document(user_of(request), pid, doc_id)
        flash(request, "자료를 지웠습니다. AI 분석을 했다면 다시 실행하세요")
        return back(pid, "#documents")

    async def _archive(request: Request, params: Any) -> Response:
        from ..archive import METHOD_LABELS, ArchiveQuery

        user = user_of(request)

        def opt(key: str) -> str | None:
            value = str(params.get(key) or "").strip()
            return value[:64] or None

        def day(key: str) -> date | None:
            value = opt(key)
            try:
                return date.fromisoformat(value) if value else None
            except ValueError as exc:
                raise ValueError(f"날짜 형식이 올바르지 않습니다: {value}") from exc

        searched = any(
            params.get(k) for k in ("q", "purpose", "method", "ipc", "industry", "from", "to")
        )
        query = ArchiveQuery(
            text=str(params.get("q") or "")[:200],
            purpose=opt("purpose"),
            method=opt("method"),
            ipc=opt("ipc"),
            industry=opt("industry"),
            date_from=day("from"),
            date_to=day("to"),
        )
        hits = service.search_archive(user, query) if searched else []
        return page(
            request,
            "archive.html",
            query=query,
            searched=searched,
            hits=hits,
            methods=METHOD_LABELS,
            purposes=PURPOSES,
        )

    @app.get("/archive", response_class=HTMLResponse)
    async def archive_page(request: Request) -> Response:
        # 검색어가 주소·서버 접근 로그·브라우저 기록에 남지 않도록 검색은 POST로만 받는다
        return await _archive(request, {})

    @app.post("/archive", response_class=HTMLResponse)
    async def archive_search(request: Request) -> Response:
        await check_csrf(request)
        return await _archive(request, await request.form())

    @app.get("/projects/{pid}/history", response_class=HTMLResponse)
    async def history_page(request: Request, pid: str) -> Response:
        user = user_of(request)
        return page(
            request,
            "history.html",
            project=service.project(user, pid),
            history=service.valuation_history(user, pid),
        )

    @app.post("/projects/{pid}/members")
    async def members(
        request: Request, pid: str, username: str = Form(), action: str = Form("add")
    ) -> Response:
        await check_csrf(request)
        service.set_member(user_of(request), pid, username.strip(), action == "add")
        flash(request, f"참여자를 {'추가' if action == 'add' else '제외'}했습니다: {username}")
        return back(pid, "#members")

    @app.post("/projects/{pid}/revision")
    async def revision(request: Request, pid: str, reason: str = Form("")) -> Response:
        await check_csrf(request)
        new_pid = service.create_revision(user_of(request), pid, reason)
        flash(request, "개정판을 만들었습니다. 입력을 고친 뒤 다시 확정·산정·검토·발행하세요")
        return back(new_pid)

    @app.post("/projects/{pid}/retention")
    async def set_retention(request: Request, pid: str, until: str = Form("")) -> Response:
        await check_csrf(request)
        service.set_retention(user_of(request), pid, date.fromisoformat(until) if until else None)
        flash(request, "보존 기한을 저장했습니다")
        return back(pid, "#delete")

    @app.post("/projects/{pid}/delete")
    async def delete_project(
        request: Request,
        pid: str,
        reason: str = Form(""),
        confirm: str = Form(""),
        include_revisions: str = Form(""),
    ) -> Response:
        await check_csrf(request)
        if confirm.strip() != pid:
            raise ValueError("삭제하려면 프로젝트 ID를 그대로 입력하세요")
        counts = service.delete_project(
            user_of(request), pid, reason, include_revisions=bool(include_revisions)
        )
        flash(
            request,
            f"프로젝트를 삭제했습니다 (문서 {counts['documents']}건, 파일 {counts['blobs']}개)",
        )
        return RedirectResponse("/", status_code=303)

    @app.get("/projects/{pid}/report.docx")
    async def report_docx(request: Request, pid: str) -> Response:
        data = service.report_docx(user_of(request), pid)
        return Response(
            data,
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            headers={"Content-Disposition": f'attachment; filename="{pid}-report.docx"'},
        )

    @app.get("/projects/{pid}/report.hwpx")
    async def report_hwpx(request: Request, pid: str) -> Response:
        data = service.report_hwpx(user_of(request), pid)
        return Response(
            data,
            media_type="application/hwp+zip",
            headers={"Content-Disposition": f'attachment; filename="{pid}-report.hwpx"'},
        )

    @app.get("/projects/{pid}/model.xlsx")
    async def model_xlsx(request: Request, pid: str) -> Response:
        data = service.model_xlsx(user_of(request), pid)
        return Response(
            data,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{pid}-model.xlsx"'},
        )

    # ------------------------------------------------------------------ JSON API

    @app.get("/api/projects")
    async def api_projects(request: Request) -> Any:
        return [p.model_dump(mode="json") for p in service.list_projects(user_of(request))]

    @app.get("/api/projects/{pid}")
    async def api_project(request: Request, pid: str) -> Any:
        return service.project(user_of(request), pid).model_dump(mode="json")

    @app.get("/api/projects/{pid}/proposals")
    async def api_proposals(request: Request, pid: str) -> Any:
        return [p.model_dump(mode="json") for p in service.proposals(user_of(request), pid)]

    @app.get("/api/projects/{pid}/input")
    async def api_input(request: Request, pid: str) -> Any:
        draft, errors = service.input_draft(user_of(request), pid)
        return {"input": draft, "errors": errors}

    @app.put("/api/projects/{pid}/input")
    async def api_set_input(request: Request, pid: str) -> Any:
        await check_csrf(request)
        data = await request.json()
        return {"errors": service.set_input(user_of(request), pid, data)}

    @app.get("/api/projects/{pid}/valuation")
    async def api_valuation(request: Request, pid: str) -> Any:
        latest = service.latest_valuation(user_of(request), pid)
        if latest is None:
            raise StateError("가치 산정 결과가 없습니다")
        return latest[2].model_dump(mode="json")

    @app.get("/api/projects/{pid}/report")
    async def api_report(request: Request, pid: str) -> Any:
        rep = service.latest_report(user_of(request), pid)
        if rep is None:
            raise StateError("보고서 초안이 없습니다")
        return {"draft": rep[1].model_dump(mode="json"), "qa": rep[2].model_dump(mode="json")}

    @app.get("/api/projects/{pid}/audit")
    async def api_audit(request: Request, pid: str) -> Any:
        return service.audit_events(user_of(request), pid)

    @app.get("/api/projects/{pid}/usage")
    async def api_usage(request: Request, pid: str) -> Any:
        return service.usage(user_of(request), pid)

    @app.get("/api/jobs/{job_id}")
    async def api_job(request: Request, job_id: int) -> Any:
        return service.job(user_of(request), job_id)

    @app.get("/audit", response_class=HTMLResponse)
    async def audit_page(
        request: Request, project: str = "", actor: str = "", action: str = ""
    ) -> Response:
        user = user_of(request)
        events = service.audit_search(
            user, pid=project.strip(), actor=actor.strip(), action=action.strip()
        )
        return page(
            request,
            "audit.html",
            events=events,
            verification=service.audit.verify(),
            filters={"project": project, "actor": actor, "action": action},
            labels=AUDIT_LABELS,
        )

    @app.get("/api/audit/verify")
    async def api_audit_verify(request: Request) -> Any:
        user = user_of(request)
        if not (user.has(Role.AUDITOR) or user.has(Role.ADMIN)):
            raise AuthorizationError("감사자만 볼 수 있습니다")
        return service.audit.verify().model_dump()

    return app


def _escape(text: str) -> str:
    import html

    return html.escape(text)
