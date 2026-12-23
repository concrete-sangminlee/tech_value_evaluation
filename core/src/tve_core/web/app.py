"""워크벤치 웹 앱: 서버 렌더링 화면 + JSON API (ADR-0006).

화면은 JS 없이 HTML 폼만으로 동작한다 (폐쇄망·보안 심사 대응). 모든 변경 요청은 세션의
CSRF 토큰을 확인한다.

    uvicorn tve_core.web.app:create_app --factory
"""

from __future__ import annotations

import secrets
import time
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware
from tve_engine.money import format_money

from ..agents.proposals import FINDING_TOPICS, PARAMETERS
from ..auth import AuthorizationError, User
from ..clock import kst
from ..graph import GraphLockedError, GraphOrderError
from ..logs import request_id, setup_logging
from ..service import PURPOSES, NotFoundError, ProjectService, Settings, StateError
from ..sso import OidcClient
from .common import (
    ACCOUNT_PATHS,
    AGENT_LABELS,
    HERE,
    PUBLIC_POSTS,
    AccountActionRequired,
    BodyLimit,
    LoginRequired,
    Ui,
    _escape,
    log,
    seen_token,
    sent_fields,
)
from .forms import FormError
from .routes import admin, api, auth, documents, inputs, pilot, projects, report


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
    templates.env.filters["kst"] = kst
    templates.env.filters["money"] = lambda value, unit: format_money(value, unit or "")
    templates.env.globals.update(
        PARAMETERS=PARAMETERS,
        FINDING_TOPICS=FINDING_TOPICS,
        AGENT_LABELS=AGENT_LABELS,
        PURPOSES=PURPOSES,
        seen=seen_token,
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
            {
                "user": user,
                "csrf": csrf_token(request),
                "messages": messages,
                "failed": getattr(request.state, "failed", None),
                **context,
            },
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

    async def _show_again(request: Request, message: str, status: int) -> Response | None:
        """저장에 실패한 화면을 보낸 값과 함께 다시 그린다 (static/forms.js가 채운다).

        값은 이 응답에만 싣고 세션이나 서버에 남기지 않는다. 그릴 수 없으면 None.
        """
        fields = await sent_fields(request)
        path = request.url.path
        found = next(((v, m) for v in ui.form_views if (m := v.pattern.match(path))), None)
        if not fields or found is None:
            return None
        view, match = found
        request.state.failed = {
            "action": path,
            "url": view.url.format(*match.groups()),
            "message": message,
            "fields": fields,
        }
        try:
            response = await view.render(request, *match.groups())
        except (ValueError, NotFoundError, StateError, AuthorizationError):
            return None  # 볼 수 없는 화면이면 전처럼 이전 화면으로 돌려보낸다
        except (LoginRequired, AccountActionRequired):
            return None
        response.status_code = status
        return response

    async def _handled(request: Request, exc: Exception, status: int) -> Response:
        if wants_json(request) or request.method == "GET":
            if wants_json(request):
                return JSONResponse({"error": str(exc)}, status_code=status)
            return error_page(status, str(exc))
        again = await _show_again(request, str(exc), status)
        if again is not None:
            return again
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
            again = await _show_again(request, message, 422)
            if again is not None:
                return again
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
        (FormError, 422),
    ]:
        app.add_exception_handler(exc_type, handler_for(status))

    ui = Ui(
        back=back,
        check_csrf=check_csrf,
        csrf_token=csrf_token,
        flash=flash,
        oidc=oidc,
        page=page,
        service=service,
        user_of=user_of,
    )
    auth.register(app, ui)
    admin.register(app, ui)
    projects.register(app, ui)
    report.register(app, ui)
    inputs.register(app, ui)
    documents.register(app, ui)
    pilot.register(app, ui)
    api.register(app, ui)
    return app
