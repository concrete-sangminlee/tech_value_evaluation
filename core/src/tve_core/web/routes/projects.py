"""프로젝트 화면과 평가자 작업, 과거 평가 검색, 참여자·개정판·보존 기간·삭제."""

from __future__ import annotations

import asyncio
import contextvars
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from functools import partial
from typing import Any

import yaml
from fastapi import FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ... import clock
from ...auth import Role
from ...benchmark import ITEMS as BENCHMARK_ITEMS
from ...benchmark import parse_form as parse_benchmark
from ...graph import NodeStatus
from ...headline import CONCLUSION_LABELS, headline
from ...reports.placeholders import external_outcomes
from ...service import PURPOSES, ProjectView
from ...service._proposal_rules import MONEY_KEYS
from ...timelog import KINDS as TIME_KINDS
from ...timelog import format_minutes, parse_minutes
from ...worklist import HINTS as TODO_HINTS
from .. import forms
from ..common import EMPTY_FORM, Ui, check_seen
from ..quality_view import quality_hints


def _yaml(draft: dict[str, Any]) -> str:
    return yaml.safe_dump(draft, allow_unicode=True, sort_keys=False)


def _status(project: ProjectView, node: str) -> str:
    return next((str(n["status"]) for n in project.graph if n["id"] == node), "")


def register(app: FastAPI, ui: Ui) -> None:
    back = ui.back
    check_csrf = ui.check_csrf
    flash = ui.flash
    page = ui.page
    service = ui.service
    user_of = ui.user_of
    # 자료 해석은 수십 초 걸릴 수 있어 별도 스레드에서 한다 (그동안 다른 화면이 멈추지 않게).
    # 한 번에 하나씩 처리한다: 같은 자료의 중복 확인과 프로젝트 데이터 키 생성이 겹치지 않는다.
    uploads = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tve-upload")

    @app.get("/", response_class=HTMLResponse)
    async def home(request: Request) -> Response:
        user = user_of(request)
        return page(
            request,
            "projects.html",
            projects=service.list_projects(user),
            worklist=service.worklist(user),
            next_steps=service.next_steps(user),
            today=clock.today().isoformat(),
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
        qa = service.report_view(user, pid).qa if report else None  # 보고서 화면과 같은 QA
        engagement = service.engagement(user, pid)
        bench = service.benchmark(user, pid)
        project = service.project(user, pid)
        # 검토자 점검표를 채울 때만 유사 과거 평가 범위를 계산한다 (열람이 감사 기록에 남는다)
        reviewing = report is not None and user.has(Role.REVIEWER) and not project.locked
        similar = service.similar_cases(user, pid).ranges if reviewing and latest else None
        return page(
            request,
            "project.html",
            project=project,
            documents=service.documents(user, pid),
            proposals=service.proposals(user, pid),
            proposal_notes=service.proposal_notes(user, pid),
            agent_reports=service.agent_reports(user, pid),
            money_keys=MONEY_KEYS,
            money_unit=(draft.get("meta") or {}).get("currency_unit"),
            findings=service.findings(user, pid),
            evidence=service.evidence(user, pid),
            input_yaml=_yaml(draft),
            input_errors=errors,
            valuation=latest[2] if latest else None,
            external_outcomes=external_outcomes(latest[2]) if latest else [],
            conclusion_labels=CONCLUSION_LABELS,
            outdated=_status(project, "valuation") != NodeStatus.DONE,
            review_comments=service.review_comments(user, pid),
            report=report[1] if report else None,
            qa=qa,
            terms=service.terms(user, pid),
            llm_ready=service.gateway is not None,
            usage=service.usage(user, pid),
            members=service.members(user, pid),
            engagement=engagement,
            checklist=service.quality_checklist(),
            time_log=service.time_log(user, pid),
            benchmark=bench,
            comparison=service.benchmark_comparison(user, pid),
            benchmark_items=BENCHMARK_ITEMS,
            benchmark_form={
                i.key: forms.num(bench.values[i.key], i.kind == "rate")
                for i in BENCHMARK_ITEMS
                if i.key in bench.values
            }
            if bench
            else {},
            time_kinds=TIME_KINDS,
            fmt_minutes=format_minutes,
            today=clock.today().isoformat(),
            quality=service.quality_review(user, pid),
            approval=service.approval_view(user, pid),
            todo=service.project_todo(user, pid),
            todo_hints=TODO_HINTS,
            evaluator_options=service.users_with_role(Role.EVALUATOR),
            hints=quality_hints(
                qa,
                engagement,
                draft,
                service.input_notes(user, pid),
                latest[2] if latest else None,
                similar,
            ),
        )

    ui.shows_form(r"^/projects$", "/", home)
    ui.shows_form(
        r"^/projects/([^/]+)/(?!inputs/|report/|documents/[^/]+/evidence$)",
        "/projects/{0}",
        project_page,
    )

    @app.post("/projects/{pid}/time")
    async def add_time(request: Request, pid: str) -> Response:
        await check_csrf(request)
        form = await request.form()
        try:
            day = date.fromisoformat(str(form.get("day") or ""))
        except ValueError:
            raise ValueError("날짜를 고르세요") from None
        minutes = parse_minutes(str(form.get("hours") or ""), str(form.get("minutes") or ""))
        service.add_time(
            user_of(request),
            pid,
            day,
            minutes,
            str(form.get("kind") or ""),
            str(form.get("note") or ""),
        )
        flash(request, f"작업 시간 {format_minutes(minutes)}을 적었습니다")
        return back(pid, "#time")

    @app.post("/projects/{pid}/time/{entry_id}/remove")
    async def remove_time(request: Request, pid: str, entry_id: str) -> Response:
        await check_csrf(request)
        service.remove_time(user_of(request), pid, entry_id)
        flash(request, "작업 시간 기록을 지웠습니다")
        return back(pid, "#time")

    @app.post("/projects/{pid}/time/baseline")
    async def time_baseline(request: Request, pid: str) -> Response:
        await check_csrf(request)
        form = await request.form()
        raw = str(form.get("hours") or "").strip()
        try:
            hours = float(raw) if raw else None
        except ValueError:
            raise ValueError("시간은 숫자로 적으세요") from None
        service.set_time_baseline(user_of(request), pid, hours)
        flash(
            request,
            "기존 방식 예상 시간을 저장했습니다" if hours else "기존 방식 예상 시간을 지웠습니다",
        )
        return back(pid, "#time")

    @app.post("/projects/{pid}/benchmark")
    async def save_benchmark(request: Request, pid: str) -> Response:
        await check_csrf(request)
        form = await request.form()
        fields = {k: str(v) for k, v in form.items() if isinstance(v, str)}
        bench = service.benchmark(user_of(request), pid)
        check_seen(form, bench.model_dump() if bench else None)
        issued = fields.get("issued_on", "").strip()
        try:
            issued_on = date.fromisoformat(issued) if issued else None
        except ValueError:
            raise ValueError("발행일을 YYYY-MM-DD 형식으로 고르세요") from None
        service.set_benchmark(
            user_of(request),
            pid,
            parse_benchmark(fields),
            report_no=fields.get("report_no", ""),
            issued_on=issued_on,
            note=fields.get("note", ""),
        )
        flash(request, "과거 보고서 수치를 저장했습니다")
        return back(pid, "#benchmark")

    @app.post("/projects/{pid}/benchmark/clear")
    async def clear_benchmark(request: Request, pid: str) -> Response:
        await check_csrf(request)
        service.clear_benchmark(user_of(request), pid)
        flash(request, "과거 보고서 수치를 지웠습니다")
        return back(pid, "#benchmark")

    @app.post("/projects/{pid}/engagement")
    async def save_engagement(request: Request, pid: str) -> Response:
        await check_csrf(request)
        form = await request.form()
        fields = ("client", "client_request", "scope", "value_basis", "method_rationale")
        data: dict[str, Any] = {k: str(form.get(k) or "") for k in (*fields, "standards")}
        data["limitations"] = str(form.get("limitations") or "").splitlines()
        check_seen(form, service.engagement(user_of(request), pid).model_dump())
        service.save_engagement(user_of(request), pid, data)
        flash(request, "평가 기본사항을 저장했습니다")
        return back(pid, "#engagement")

    @app.post("/projects/{pid}/documents")
    async def upload(request: Request, pid: str, file: UploadFile) -> Response:
        await check_csrf(request)
        data = await file.read()
        work = partial(service.upload, user_of(request), pid, file.filename or "upload", data)
        # 요청 ID가 로그에 이어지도록 문맥을 함께 넘긴다
        doc = await asyncio.get_running_loop().run_in_executor(
            uploads, partial(contextvars.copy_context().run, work)
        )
        flash(
            request,
            f"{doc.filename}: {doc.doc_type.label}, 블록 {len(doc.blocks)}개"
            + (f", 경고 {len(doc.warnings)}건" if doc.warnings else ""),
        )
        return back(pid, "#documents")

    @app.post("/projects/{pid}/terms")
    async def terms(request: Request, pid: str, terms: str = EMPTY_FORM) -> Response:
        await check_csrf(request)
        check_seen(await request.form(), service.terms(user_of(request), pid))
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
        done = "수용" if decision == "accept" else "거절"
        flash(request, f"{p.label}: {done}" + (f". {p.notice}" if p.notice else ""))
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
        check_seen(await request.form(), _yaml(service.input_draft(user_of(request), pid)[0]))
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
        flash(request, headline(result))
        return back(pid, "#valuation")

    async def _archive(request: Request, params: Any) -> Response:
        from ...archive import METHOD_LABELS, ArchiveQuery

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

    @app.get("/projects/{pid}/similar", response_class=HTMLResponse)
    async def similar_page(request: Request, pid: str) -> Response:
        from ...archive import METHOD_LABELS

        user = user_of(request)
        return page(
            request,
            "similar.html",
            project=service.project(user, pid),
            view=service.similar_cases(user, pid),
            methods=METHOD_LABELS,
            purposes=PURPOSES,
        )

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
        _, redrafted = service.change_member(
            user_of(request), pid, username.strip(), action == "add"
        )
        text = f"참여자를 {'추가' if action == 'add' else '제외'}했습니다: {username}"
        if redrafted:
            text += (
                ". 보고서 초안의 평가자 표에도 바로 반영했습니다. 이미 검토나 승인을 받았으면 "
                "다시 받아야 합니다"
            )
        flash(request, text)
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
