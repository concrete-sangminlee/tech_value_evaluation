"""Phase T: 결론 방식을 정하지 않은 복수 방법 평가의 화면 표시."""

from __future__ import annotations

import copy
from pathlib import Path

from fastapi.testclient import TestClient
from tve_engine.io import read_document

from tve_core.service import ProjectService

from .html_util import visible
from .test_inputs import _new_project, client  # noqa: F401
from .test_workbench import service  # noqa: F401

EXAMPLE = Path(__file__).parents[2] / "engine" / "examples" / "tech_transfer_example.yaml"


def test_project_page_says_when_conclusion_is_undecided(
    client: TestClient,  # noqa: F811
    service: ProjectService,  # noqa: F811
) -> None:
    kim = service.get_user("kim")
    pid = _new_project(client, "tech_transfer")
    data = copy.deepcopy(read_document(EXAMPLE))
    data.pop("conclusion", None)
    service.set_input(kim, pid, data)
    service.confirm_parameters(kim, pid)
    service.run_valuation(kim, pid)
    page = visible(client.get(f"/projects/{pid}").text)
    assert "최종 평가액 (결론 방식 미정: 기술요소법 값)" in page
    assert "최종 평가액을 정하는 방식" in page

    # 기술요소법 하나면 미정 표시가 없다
    data.pop("royalty")
    service.set_input(kim, pid, data)
    service.confirm_parameters(kim, pid)
    service.run_valuation(kim, pid)
    page = visible(client.get(f"/projects/{pid}").text)
    assert "결론 방식 미정" not in page and "최종 평가액을 정하는 방식" not in page
