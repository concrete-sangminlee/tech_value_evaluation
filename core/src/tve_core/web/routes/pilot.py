"""파일럿 지표 보고서(H3)와 운영 준비 점검(H4) 화면."""

from __future__ import annotations

from datetime import date

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, Response

from ...pilot import CSV_COLUMNS, KST, STAGES, csv_row, to_csv
from ...service import ReadinessItem
from ...timelog import format_minutes
from ..common import Ui


def _date(value: str | None, label: str) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{label}을 YYYY-MM-DD 형식으로 고르세요") from None


def register(app: FastAPI, ui: Ui) -> None:
    page = ui.page
    service = ui.service
    user_of = ui.user_of

    def _params(request: Request) -> tuple[date | None, date | None, bool]:
        q = request.query_params
        return (
            _date(q.get("since"), "시작일"),
            _date(q.get("until"), "종료일"),
            q.get("anonymous") == "1",
        )

    @app.get("/admin/pilot", response_class=HTMLResponse)
    async def pilot_page(request: Request) -> Response:
        since, until, anonymous = _params(request)
        report = service.pilot_report(user_of(request), since, until, anonymous=anonymous)
        return page(
            request,
            "pilot.html",
            report=report,
            summary=report.summary(),
            stages=STAGES,
            rows=[(p, csv_row(p, anonymous=anonymous)) for p in report.projects],
            columns=CSV_COLUMNS,
            fmt_minutes=format_minutes,
            query=request.url.query,
            kst=KST,
        )

    @app.get("/admin/pilot.csv")
    async def pilot_csv(request: Request) -> Response:
        since, until, anonymous = _params(request)
        report = service.pilot_report(
            user_of(request), since, until, anonymous=anonymous, audit_format="csv"
        )
        name = f"pilot-{since or 'all'}-{until or 'now'}.csv"
        return Response(
            to_csv(report).encode("utf-8"),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{name}"'},
        )

    @app.get("/admin/readiness", response_class=HTMLResponse)
    async def readiness_page(request: Request) -> Response:
        items = service.readiness(user_of(request))
        groups: dict[str, list[ReadinessItem]] = {}
        for item in items:
            groups.setdefault(item.group, []).append(item)
        missing = sum(1 for i in items if i.status == "missing")
        return page(request, "readiness.html", groups=groups, missing=missing)
