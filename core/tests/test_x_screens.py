"""Phase X: 화면의 금액도 보고서와 같은 자릿수로 보인다 (억원은 소수 셋째 자리)."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from tve_engine.money import format_money

from tve_core.web.app import create_app

from .test_e1_security import _ready, _users
from .test_workbench import _csrf, _login, service  # noqa: F401


@pytest.mark.parametrize("unit", ["억원", "백만원"])
def test_screens_use_the_digits_of_the_unit(service: Any, unit: str) -> None:  # noqa: F811
    users = _users(service)
    kim = users["kim"]
    pid = _ready(service, kim)
    draft, _ = service.input_draft(kim, pid)
    draft["meta"]["currency_unit"] = unit
    service.set_input(kim, pid, draft)
    service.confirm_parameters(kim, pid)
    result = service.run_valuation(kim, pid)
    client = TestClient(create_app(service), follow_redirects=False)
    _login(client, "kim")
    shown = f"{format_money(result.tech_value, unit)} {unit}"
    for path in (f"/projects/{pid}", f"/projects/{pid}/history"):
        assert shown in client.get(path).text, path
    search = {"csrf": _csrf(client, "/archive"), "from": "2000-01-01"}
    assert shown in client.post("/archive", data=search).text
