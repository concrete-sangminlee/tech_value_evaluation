"""로그인·통합 로그인·2단계 인증·첫 설정·내 계정 화면."""

from __future__ import annotations

import time

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ...auth import AuthorizationError, Role
from ...sso import SsoError
from ..common import MFA_PENDING_SECONDS, Ui


def register(app: FastAPI, ui: Ui) -> None:
    check_csrf = ui.check_csrf
    csrf_token = ui.csrf_token
    flash = ui.flash
    oidc = ui.oidc
    page = ui.page
    service = ui.service
    user_of = ui.user_of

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

    ui.shows_form(r"^/account/qualification$", "/account", account_page)

    @app.post("/account/qualification")
    async def account_qualification(request: Request) -> Response:
        await check_csrf(request)
        form = await request.form()
        n = service.set_qualification(user_of(request), str(form.get("qualification") or ""))
        text = "자격·경력을 저장했습니다"
        if n:
            text += (
                f". 발행 전 보고서 초안 {n}건에 바로 반영했습니다. 그중 이미 검토나 승인을 받은 "
                "보고서는 다시 받아야 합니다"
            )
        flash(request, text)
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
