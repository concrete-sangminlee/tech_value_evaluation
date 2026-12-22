"""평가 입력 화면 (섹션별 폼)."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from .. import forms
from ..common import Ui, check_seen
from ..form_spec import SECTION_BY_ID, Section


def register(app: FastAPI, ui: Ui) -> None:
    check_csrf = ui.check_csrf
    flash = ui.flash
    page = ui.page
    service = ui.service
    user_of = ui.user_of

    def shown_state(section: Section, draft: dict[str, Any], notes: dict[str, Any]) -> Any:
        # 저장할 때 다른 섹션의 빈 계산 방식도 기관 기본값으로 채워지므로, 채운 값끼리 비교한다
        return forms.section_state(section, service.calc_defaults().fill(deepcopy(draft)), notes)

    @app.get("/projects/{pid}/inputs", response_class=HTMLResponse)
    async def inputs_page(request: Request, pid: str) -> Response:
        user = user_of(request)
        project = service.project(user, pid)
        draft, errors = service.input_draft(user, pid)
        notes = service.input_notes(user, pid)
        sections = forms.sections_for(project.purpose)
        return page(
            request,
            "inputs.html",
            project=project,
            draft=draft,
            states={s.id: shown_state(s, draft, notes) for s in sections},
            errors=errors,
            notes=notes,
            sections=sections,
            preview=service.preview(user, pid),
            tax_options=[
                (t["id"], f"{t['title']} (v{t['version']})")
                for t in service.reference_tables()
                if "tax" in t["id"]
            ],
            locked=next(n for n in project.graph if n["id"] == "issued")["status"] == "done",
            f=forms,
        )

    ui.shows_form(r"^/projects/([^/]+)/inputs/[^/]+$", "/projects/{0}/inputs", inputs_page)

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
        notes = service.input_notes(user, pid)
        check_seen(form, shown_state(section, draft, notes))
        draft, notes = forms.apply_section(
            section, draft, notes, values, lambda key: [str(v) for v in form.getlist(key)]
        )
        # 평가자가 고르지 않은 계산 방식은 기관 기본값으로 채운다 (Q4)
        draft = service.calc_defaults().fill(draft)
        errors = service.save_input_section(user, pid, draft, notes, section_id)
        mine = forms.section_errors(section, errors)
        if mine:
            flash(request, f"{section.title}: 확인할 항목 {len(mine)}개", "error")
        else:
            flash(request, f"{section.title}을(를) 저장했습니다")
        return RedirectResponse(f"/projects/{pid}/inputs#{section_id}", status_code=303)
