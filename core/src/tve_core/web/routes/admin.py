"""관리자 화면: 사용자, 기준표, 기관 정보·양식·기본 문구·점검표."""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import FastAPI, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError

from ...approval import MAX_REVIEWERS, ApprovalPolicy
from ...auth import AuthorizationError, Role
from ...calc_defaults import CHOICES as CALC_CHOICES
from ...engagement import Engagement
from ...institution import InstitutionProfile, Qualification
from ...quality import DEFAULT_CHECKLIST, HINTS
from ...reportno import TOKEN_HELP as REPORT_NO_TOKENS
from ...reportno import example as report_no_example
from ..common import Ui


def register(app: FastAPI, ui: Ui) -> None:
    check_csrf = ui.check_csrf
    flash = ui.flash
    page = ui.page
    service = ui.service
    user_of = ui.user_of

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
            report_no_example=report_no_example(service.institution().report_no_format),
            report_no_tokens=REPORT_NO_TOKENS,
            approval_policy=service.approval_policy(),
            calc_defaults=service.calc_defaults(),
            calc_choices=CALC_CHOICES,
            max_reviewers=MAX_REVIEWERS,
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
        try:
            profile = _institution_from(form, valid_until)
        except ValidationError as exc:
            # 번호 형식 등 검사 오류를 사람이 읽는 문장으로 (pydantic 머리말을 뗀다)
            msg = str(exc.errors()[0].get("msg", "입력을 확인하세요"))
            raise ValueError(msg.removeprefix("Value error, ")) from exc
        service.set_institution(user_of(request), profile)
        flash(request, "기관 정보를 저장했습니다")
        return RedirectResponse("/admin/institution", status_code=303)

    def _institution_from(form: Any, valid_until: str) -> InstitutionProfile:
        return InstitutionProfile(
            name=str(form.get("name", "")).strip(),
            head=str(form.get("head", "")).strip()[:128],
            qualifications=[Qualification(str(q)) for q in form.getlist("qualifications")],
            designation=str(form.get("designation") or "").strip() or None,
            valid_until=date.fromisoformat(valid_until) if valid_until else None,
            report_no_format=str(form.get("report_no_format") or ""),
        )

    @app.post("/admin/institution/approval")
    async def save_approval_policy(request: Request) -> Response:
        await check_csrf(request)
        form = await request.form()
        try:
            policy = ApprovalPolicy(
                reviews_required=int(str(form.get("reviews_required") or "1")),
                line_required=form.get("line_required") == "1",
            )
        except (ValueError, ValidationError):
            raise ValueError(f"검토자 수는 1명에서 {MAX_REVIEWERS}명 사이로 고르세요") from None
        service.set_approval_policy(user_of(request), policy)
        flash(request, "결재 정책을 저장했습니다")
        return RedirectResponse("/admin/institution#approval", status_code=303)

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

    @app.post("/admin/institution/calc")
    async def save_calc_defaults(request: Request) -> Response:
        await check_csrf(request)
        form = await request.form()
        data = {k: str(form.get(k) or "") for k, *_ in CALC_CHOICES if form.get(k)}
        try:
            service.set_calc_defaults(user_of(request), data)
        except ValueError as exc:
            return institution_view(request, error=str(exc))
        flash(request, "계산 방식 기본값을 저장했습니다. 이후 입력에서 고르지 않은 칸에 적용됩니다")
        return RedirectResponse("/admin/institution#calc", status_code=303)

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
