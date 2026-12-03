"""D4 HWPX 내보내기: 패키지 구조 검사와 자체 파서로 되읽기 (한글 열림은 미확인)."""

from __future__ import annotations

import io
import zipfile
from datetime import date
from pathlib import Path

from fastapi.testclient import TestClient
from tve_engine.io import read_document

from tve_core.auth import Role
from tve_core.documents.parsers import parse_hwpx
from tve_core.reports.hwpx import MIMETYPE, validate_hwpx
from tve_core.service import ProjectService
from tve_core.web.app import create_app

from .test_workbench import PASSWORD, _login, service  # noqa: F401

EXAMPLE = Path(__file__).parents[2] / "engine" / "examples" / "ip_collateral_example.yaml"


def _report(service: ProjectService) -> tuple[str, bytes]:  # noqa: F811
    kim = service.create_user("kim", "kim", PASSWORD, [Role.EVALUATOR])
    pid = service.create_project(kim, "HWPX <특수> & 문자", date(2026, 12, 31))
    data = read_document(EXAMPLE)
    data["meta"]["name"] = "HWPX <특수> & 문자"
    service.set_input(kim, pid, data)
    service.confirm_parameters(kim, pid)
    service.run_valuation(kim, pid)
    service.build_report(kim, pid)
    return pid, service.report_hwpx(kim, pid)


def test_hwpx_structure_and_round_trip(service: ProjectService) -> None:  # noqa: F811
    _, data = _report(service)
    assert validate_hwpx(data) == []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        first = z.infolist()[0]
        assert first.filename == "mimetype" and first.compress_type == zipfile.ZIP_STORED
        assert z.read("mimetype").decode() == MIMETYPE

    blocks = parse_hwpx(data).blocks
    texts = [b.text for b in blocks]
    assert any("평가 대상: HWPX <특수> & 문자" in t for t in texts)  # 특수문자 이스케이프
    assert any("AI 활용 초안" in t for t in texts)
    rows = [b for b in blocks if b.kind == "table_row"]
    assert rows and rows[0].cells is not None and len(rows[0].cells) >= 2
    assert not any("【미해결" in t for t in texts)
    ev = [e for e in service.audit.events if e.action == "export.report"][-1]
    assert ev.data["format"] == "hwpx"


def test_validate_detects_broken_packages(service: ProjectService) -> None:  # noqa: F811
    _, data = _report(service)

    def rebuild(
        skip: str = "", replace: dict[str, bytes] | None = None, stored: bool = True
    ) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(buf, "w") as out:
            for info in src.infolist():
                if info.filename == skip:
                    continue
                body = (replace or {}).get(info.filename, src.read(info.filename))
                kind = (
                    zipfile.ZIP_STORED
                    if stored and info.filename == "mimetype"
                    else zipfile.ZIP_DEFLATED
                )
                out.writestr(info.filename, body, compress_type=kind)
        return buf.getvalue()

    assert validate_hwpx(b"not a zip") == ["ZIP 형식이 아닙니다"]
    assert "필수 파일 없음: Contents/header.xml" in validate_hwpx(
        rebuild(skip="Contents/header.xml")
    )
    assert "mimetype이 압축되어 있습니다" in validate_hwpx(rebuild(stored=False))
    broken = rebuild(replace={"Contents/section0.xml": b"<hs:sec"})
    assert any(p.startswith("XML 오류 Contents/section0.xml") for p in validate_hwpx(broken))


def test_hwpx_download(service: ProjectService) -> None:  # noqa: F811
    pid, _ = _report(service)
    client = TestClient(create_app(service), follow_redirects=False)
    _login(client, "kim")
    assert "HWPX (시험용)" in client.get(f"/projects/{pid}").text
    r = client.get(f"/projects/{pid}/report.hwpx")
    assert r.status_code == 200 and r.headers["content-type"] == MIMETYPE
    assert validate_hwpx(r.content) == []
