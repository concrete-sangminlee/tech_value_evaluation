"""보고서 초안·편집 화면, 검토·반려·승인·발행, 보고서·엑셀 내려받기."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ...auth import Role, require
from ...headline import value_label
from ..common import Ui, check_seen


def register(app: FastAPI, ui: Ui) -> None:
    back = ui.back
    check_csrf = ui.check_csrf
    flash = ui.flash
    page = ui.page
    service = ui.service
    user_of = ui.user_of

    @app.post("/projects/{pid}/report")
    async def report(request: Request, pid: str) -> Response:
        await check_csrf(request)
        # AI가 문장을 쓰면 몇 분이 걸린다: 다른 사용자의 요청을 막지 않게 따로 돌린다
        _, qa = await run_in_threadpool(service.build_report, user_of(request), pid)
        flash(
            request,
            f"보고서 초안을 만들었습니다: QA 오류 {len(qa.errors)}건, 경고 {len(qa.warnings)}건",
        )
        return RedirectResponse(f"/projects/{pid}/report", status_code=303)

    @app.get("/projects/{pid}/report", response_class=HTMLResponse)
    async def report_page(request: Request, pid: str) -> Response:
        user = user_of(request)
        view = service.report_view(user, pid)
        from ...reports.builder import evidence_numbers
        from ...reports.placeholders import Resolver
        from ...reports.render import render_text

        spec = service._spec(view.inp.meta.purpose.value)
        resolver = Resolver(
            view.inp,
            view.result,
            spec.clauses,
            spec.validity,
            service.report_meta(view.inp),
            draft=view.draft,
        )
        project = service.project(user, pid)
        return page(
            request,
            "report.html",
            project=project,
            draft=view.draft,
            qa=view.qa,
            notices=view.notices,
            outdated=view.outdated,
            missing_files=service.missing_issued_files(user, pid),
            pick=request.query_params.get("pick", ""),
            render=lambda t: render_text(resolver, t),
            numbers=evidence_numbers(view.draft),
            evidence=list(service.evidence(user, pid).values()),
            owners=service.section_owners(user, pid),
            members=service.members(user, pid),
            can_assign=user.username == project.created_by or user.has(Role.ADMIN),
        )

    ui.shows_form(r"^/projects/([^/]+)/report/", "/projects/{0}/report", report_page)

    @app.post("/projects/{pid}/report/sentences/{sid}")
    async def edit_sentence(request: Request, pid: str, sid: str, text: str = Form()) -> Response:
        await check_csrf(request)
        form = await request.form()
        # 근거 선택 칸이 있는 화면에서만 근거를 바꾼다 (없으면 그대로 둔다)
        cited = [str(v) for v in form.getlist("evidence")] if "evidence_shown" in form else None
        rep = service.latest_report(user_of(request), pid)
        shown = next((x for _, x in rep[1].sentences() if x.id == sid), None) if rep else None
        if shown is not None:
            check_seen(form, [shown.text, shown.evidence_ids])
        service.edit_sentence(user_of(request), pid, sid, text, cited)
        return RedirectResponse(f"/projects/{pid}/report#{sid}", status_code=303)

    @app.post("/projects/{pid}/report/sentences/{sid}/remove")
    async def remove_sentence(request: Request, pid: str, sid: str) -> Response:
        await check_csrf(request)
        service.remove_sentence(user_of(request), pid, sid)
        flash(request, "문장을 지웠습니다. 지운 문장은 아래 '지운 문장'에 남습니다")
        return RedirectResponse(f"/projects/{pid}/report#removed", status_code=303)

    @app.post("/projects/{pid}/report/sections/{sec}/sentences")
    async def add_sentence(request: Request, pid: str, sec: str, text: str = Form()) -> Response:
        await check_csrf(request)
        form = await request.form()
        cited = [str(v) for v in form.getlist("evidence")]
        service.add_sentence(user_of(request), pid, sec, text, cited)
        return RedirectResponse(f"/projects/{pid}/report#{sec}", status_code=303)

    @app.post("/projects/{pid}/report/sections/{sec}/owner")
    async def assign_section(
        request: Request, pid: str, sec: str, owner: str = Form("")
    ) -> Response:
        await check_csrf(request)
        service.assign_section(user_of(request), pid, sec, owner.strip() or None)
        flash(request, "섹션 담당을 바꿨습니다" if owner.strip() else "섹션 담당을 해제했습니다")
        return RedirectResponse(f"/projects/{pid}/report#{sec}", status_code=303)

    @app.post("/projects/{pid}/report/owners")
    async def assign_owners(request: Request, pid: str) -> Response:
        """섹션 담당을 한 번에 정한다 (보고서 화면 "섹션 담당" 표). 바뀐 섹션만 기록한다."""
        await check_csrf(request)
        form = await request.form()
        user = user_of(request)
        current = service.section_owners(user, pid)
        check_seen(form, current)
        changed = 0
        for key in form:
            if not str(key).startswith("owner."):
                continue
            sec = str(key).removeprefix("owner.")
            owner = str(form.get(key) or "").strip() or None
            if current.get(sec) != owner:
                service.assign_section(user, pid, sec, owner)
                changed += 1
        if changed:
            flash(request, f"섹션 담당을 저장했습니다 ({changed}곳 바뀜)")
        else:
            flash(request, "바뀐 담당이 없습니다")
        return RedirectResponse(f"/projects/{pid}/report#owners", status_code=303)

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
        signed, needed = service.pass_gate(user_of(request), pid, gate, checklist)  # type: ignore[arg-type]
        if gate == "approval":
            flash(request, "최종 승인했습니다")
        elif signed < needed:
            flash(request, f"검토 승인 {signed}/{needed}: 다른 검토자의 승인이 더 필요합니다")
        else:
            flash(request, "검토를 승인했습니다")
        return back(pid, "#gates")

    @app.post("/projects/{pid}/approval-line")
    async def approval_line(request: Request, pid: str) -> Response:
        await check_csrf(request)
        form = await request.form()
        reviewers = [str(r) for r in form.getlist("reviewers")]
        now = service.approval_line(user_of(request), pid)
        check_seen(form, [now.reviewers, now.approver])
        line = service.set_approval_line(
            user_of(request), pid, reviewers, str(form.get("approver") or "")
        )
        flash(request, "결재선을 저장했습니다" if line.designated else "결재선 지정을 풀었습니다")
        return back(pid, "#approval-line")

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

    @app.get("/projects/{pid}/issue", response_class=HTMLResponse)
    async def issue_page(request: Request, pid: str) -> Response:
        """발행 확인 화면: 되돌릴 수 없는 일이므로 무엇을 발행하는지 보여 주고 한 번 더 묻는다."""
        user = user_of(request)
        require(user, Role.APPROVER)
        project = service.project(user, pid)
        found = service.latest_valuation(user, pid)
        if project.locked or found is None or service.latest_report(user, pid) is None:
            return back(pid, "#gates")
        return page(
            request,
            "issue.html",
            project=project,
            valuation=found[2],
            label=value_label(found[2]),
            qa=service.report_view(user, pid).qa,
            engagement=service.engagement(user, pid),
            approval=service.approval_view(user, pid),
            approved=any(
                n["id"] == "approval" and n["status"] == "confirmed" for n in project.graph
            ),
            number_format=service.institution().report_no_format,
        )

    @app.post("/projects/{pid}/issue")
    async def issue(request: Request, pid: str) -> Response:
        await check_csrf(request)
        user = user_of(request)
        if str((await request.form()).get("agree") or "") != "yes":
            service.project(user, pid)  # 볼 수 없는 평가인지 먼저 확인한다
            flash(request, "발행 확인 화면에서 확인란을 선택해야 발행합니다", "error")
            return RedirectResponse(f"/projects/{pid}/issue", status_code=303)
        service.issue(user, pid)
        flash(request, "보고서를 발행했습니다. 이 평가는 이제 잠깁니다")
        if missing := service.missing_issued_files(user_of(request), pid):
            flash(
                request,
                f"{', '.join(missing)} 발행본 파일은 만들지 못했습니다. DOCX로 제출하세요",
                "error",
            )
        return back(pid, "#gates")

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
