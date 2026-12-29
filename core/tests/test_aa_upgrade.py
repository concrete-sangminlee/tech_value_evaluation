"""이전 판이 저장한 진행 중인 평가를 새 판이 그대로 열고, 이어서 발행까지 하는지 확인한다.

자료는 이전 판의 코드로 한 번 만든 것이다 (fixtures/make_release_data.py). 이 시험이 깨지면
업그레이드한 기관의 진행 중인 보고서가 막힌다는 뜻이므로, 자료를 다시 만들어 맞추지 않는다.
"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tve_engine import evaluate_full

from tve_core.demo import DEMO_PASSWORD
from tve_core.quality import all_ok
from tve_core.reports.builder import input_hash
from tve_core.service import ProjectService, Settings
from tve_core.web.app import create_app

DATA = Path(__file__).parent / "fixtures" / "release_z.zip"
PURPOSES = ("ip_collateral", "tech_transfer", "in_kind_contribution")
STAGES = ("draft", "written", "reviewed", "approved", "issued")


@pytest.fixture
def stored(tmp_path: Path) -> tuple[ProjectService, dict[str, Any]]:
    with zipfile.ZipFile(DATA) as z:
        z.extractall(tmp_path)
    service = ProjectService(
        Settings(
            database_url=f"sqlite:///{tmp_path / 'tve.db'}",
            blob_dir=str(tmp_path / "blobs"),
            secret_key="release-data",
            profile="A",
            mfa_required_roles=[],
        )
    )
    return service, json.loads((tmp_path / "index.json").read_text(encoding="utf-8"))


def test_stored_values_and_hashes_do_not_move(stored: tuple[ProjectService, Any]) -> None:
    """새 입력 항목을 더해도 진행 중인 보고서가 '입력이 바뀌었다'고 막히지 않는다."""
    service, index = stored
    user = service.get_user("evaluator")
    for name, was in index.items():
        found, report = (
            service.latest_valuation(user, was["pid"]),
            service.latest_report(user, was["pid"]),
        )
        assert found is not None and report is not None
        _, inp, result = found
        assert result.concluded_value == was["value"], name
        assert evaluate_full(inp).result.concluded_value == pytest.approx(was["value"], rel=1e-12)
        assert input_hash(inp) == was["input_hash"] == report[1].input_hash, name


@pytest.mark.parametrize("purpose", PURPOSES)
@pytest.mark.parametrize("stage", STAGES)
def test_work_in_progress_can_be_finished(
    stored: tuple[ProjectService, Any], purpose: str, stage: str
) -> None:
    service, index = stored
    was = index[f"{purpose}/{stage}"]
    pid = was["pid"]
    ev, rv, ap = (service.get_user(n) for n in ("evaluator", "reviewer", "approver"))
    qa = service.report_view(ev, pid).qa
    assert len(qa.errors) == was["qa_errors"], [i.message for i in qa.errors]
    if stage == "draft":
        return
    if stage == "written":
        service.pass_gate(rv, pid, "review", all_ok())
    if stage in ("written", "reviewed"):
        service.pass_gate(ap, pid, "approval")
    if stage != "issued":
        service.issue(ap, pid)
    assert service.project(ev, pid).locked
    assert service.report_docx(ev, pid).startswith(b"PK")
    assert service.report_hwpx(ev, pid).startswith(b"PK")
    assert service.model_xlsx(ev, pid).startswith(b"PK")


@pytest.mark.parametrize("who", ["evaluator", "reviewer", "approver", "admin"])
def test_every_page_opens(stored: tuple[ProjectService, Any], who: str) -> None:
    service, index = stored
    web = TestClient(create_app(service), follow_redirects=True)
    token = web.get("/login").text.split('name="csrf" value="')[1].split('"')[0]
    web.post("/login", data={"username": who, "password": DEMO_PASSWORD, "csrf": token})
    pages = ["/", *(f"/projects/{was['pid']}" for was in index.values())]
    pages += [f"/projects/{was['pid']}/report" for was in index.values()]
    if who == "evaluator":
        pages += [f"/projects/{was['pid']}/inputs" for was in index.values()]
        pages += [f"/projects/{was['pid']}/history" for was in index.values()]
    for url in pages:
        assert web.get(url).status_code == 200, url
