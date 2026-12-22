"""JSON API와 감사 기록 화면."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, Response

from ...auth import AuthorizationError, Role
from ...service import StateError
from ..common import AUDIT_LABELS, Ui


def register(app: FastAPI, ui: Ui) -> None:
    check_csrf = ui.check_csrf
    page = ui.page
    service = ui.service
    user_of = ui.user_of

    @app.get("/api/session")
    async def api_session(request: Request) -> Any:
        """저장 직전에 로그인이 살아 있는지 확인한다 (static/forms.js). 끊겼으면 401."""
        return {"user": user_of(request).username, "csrf": ui.csrf_token(request)}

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
