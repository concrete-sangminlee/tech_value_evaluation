"""자료 원문 화면, 근거 등록, 원본 내려받기, 자료 삭제."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ..common import Ui


def register(app: FastAPI, ui: Ui) -> None:
    back = ui.back
    check_csrf = ui.check_csrf
    flash = ui.flash
    page = ui.page
    service = ui.service
    user_of = ui.user_of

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

    ui.shows_form(
        r"^/projects/([^/]+)/documents/([^/]+)/evidence$",
        "/projects/{0}/documents/{1}",
        document_page,
    )

    @app.post("/projects/{pid}/documents/{doc_id}/evidence")
    async def add_document_evidence(request: Request, pid: str, doc_id: str) -> Response:
        await check_csrf(request)
        form = await request.form()
        from ...evidence.models import Reliability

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
