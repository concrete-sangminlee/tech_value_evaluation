"""평가 입력 화면 (섹션별 폼)."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from .. import forms
from ..common import Ui
from ..form_spec import SECTION_BY_ID


def register(app: FastAPI, ui: Ui) -> None:
    check_csrf = ui.check_csrf
    flash = ui.flash
    page = ui.page
    service = ui.service
    user_of = ui.user_of

    def render(
        request: Request, pid: str, *, restore: dict[str, Any] | None = None
    ) -> HTMLResponse:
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
            restore=restore,
        )

    @app.get("/projects/{pid}/inputs", response_class=HTMLResponse)
    async def inputs_page(request: Request, pid: str) -> Response:
        return render(request, pid)

    @app.post("/projects/{pid}/inputs/{section_id}")
    async def save_inputs(request: Request, pid: str, section_id: str) -> Response:
        await check_csrf(request)
        user = user_of(request)
        section = SECTION_BY_ID.get(section_id)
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
            # 저장하지 않고 방금 넣은 값을 그대로 다시 보인다 (static/inputs.js가 채운다)
            fields = [[k, str(v)] for k, v in form.multi_items() if k != "csrf"]
            restore = {"section": section_id, "message": str(exc), "fields": fields}
            response = render(request, pid, restore=restore)
            response.status_code = 422
            return response
        # 평가자가 고르지 않은 계산 방식은 기관 기본값으로 채운다 (Q4)
        draft = service.calc_defaults().fill(draft)
        errors = service.save_input_section(user, pid, draft, notes, section_id)
        mine = forms.section_errors(section, errors)
        if mine:
            flash(request, f"{section.title}: 확인할 항목 {len(mine)}개", "error")
        else:
            flash(request, f"{section.title}을(를) 저장했습니다")
        return RedirectResponse(f"/projects/{pid}/inputs#{section_id}", status_code=303)
