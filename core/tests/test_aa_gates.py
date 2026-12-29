"""Phase AA: 결재 사고를 막는다 (Enter 승인, 확인 없는 발행, 다른 값으로 보이는 최종 평가액)."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tve_core.auth import User
from tve_core.demo import example_input
from tve_core.headline import headline
from tve_core.quality import all_ok
from tve_core.service import ProjectService
from tve_core.web.app import create_app

from .test_e1_security import _ready, _users
from .test_workbench import _login, service  # noqa: F401


def _client(svc: ProjectService, username: str) -> tuple[TestClient, str]:
    client = TestClient(create_app(svc), follow_redirects=False)
    return client, _login(client, username)


class _Forms(HTMLParser):
    """폼마다 제출 단추를 나온 차례대로 모은다 (글 칸이 있는지도)."""

    def __init__(self) -> None:
        super().__init__()
        self.forms: list[dict[str, Any]] = []
        self.inside = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if tag == "form":
            self.forms.append({"action": a.get("action"), "buttons": [], "text": 0})
            self.inside = True
        elif self.inside and tag == "button" and a.get("type", "submit") == "submit":
            self.forms[-1]["buttons"].append(a)
        elif self.inside and tag == "input" and a.get("type", "text") == "text":
            self.forms[-1]["text"] += 1

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self.inside = False


def _reviewed(svc: ProjectService, u: dict[str, User]) -> str:
    pid = _ready(svc, u["kim"])
    svc.pass_gate(u["lee"], pid, "review", all_ok())
    return pid


def test_enter_in_a_text_field_never_decides(service: ProjectService) -> None:  # noqa: F811
    """브라우저는 Enter를 폼의 첫 제출 단추로 처리한다. 결정이 둘인 폼은 보내지 않는다."""
    u = _users(service)
    pid = _ready(service, u["kim"])
    client, _ = _client(service, "lee")
    parser = _Forms()
    parser.feed(client.get(f"/projects/{pid}").text)
    quality = next(f for f in parser.forms if str(f["action"]).endswith("/gates/review"))
    assert quality["text"] > 1
    assert "disabled" in quality["buttons"][0] and "hidden" in quality["buttons"][0]
    for form in parser.forms:
        live = [b for b in form["buttons"] if "disabled" not in b]
        if form["text"] and len(live) > 1:
            assert "disabled" in form["buttons"][0], form["action"]


def test_issue_needs_the_confirmation_page(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    pid = _reviewed(service, u)
    client, token = _client(service, "park")
    assert "아직 최종 승인하지 않았습니다" in client.get(f"/projects/{pid}/issue").text
    service.pass_gate(u["park"], pid, "approval")

    page = client.get(f"/projects/{pid}/issue").text
    found = service.latest_valuation(u["park"], pid)
    assert found is not None
    assert f"{found[2].concluded_value:,.1f}" in page and "이 평가는 잠깁니다" in page
    # 확인란이 없는 요청은 발행하지 않는다
    r = client.post(f"/projects/{pid}/issue", data={"csrf": token})
    assert r.status_code == 303 and r.headers["location"].endswith("/issue")
    assert not service.project(u["park"], pid).locked
    r = client.post(f"/projects/{pid}/issue", data={"csrf": token, "agree": "yes"})
    assert r.status_code == 303 and service.project(u["park"], pid).locked


def test_only_the_approver_sees_the_confirmation_page(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    pid = _reviewed(service, u)
    for name in ("kim", "lee"):
        client, _ = _client(service, name)
        assert client.get(f"/projects/{pid}/issue").status_code in (303, 403), name


@pytest.mark.parametrize("method", ["weighted", "selected", "manual"])
def test_message_and_step_show_the_concluded_value(
    service: ProjectService,  # noqa: F811
    method: str,
) -> None:
    u = _users(service)
    pid = _ready(service, u["kim"])
    inp = example_input()
    external = {"method": "원가법", "value": 300.0, "weight": 0.5}
    choice: dict[str, Any] = {
        "weighted": {"weights": {"기술요소법": 0.5}, "external": [external]},
        "selected": {"selected": "원가법", "external": [{**external, "weight": 0}]},
        "manual": {"value": 350.0, "external": [{**external, "weight": 0}]},
    }[method]
    inp["conclusion"] = {"method": method, "rationale": "두 결과를 함께 검토함", **choice}
    service.set_input(u["kim"], pid, inp)
    client, token = _client(service, "kim")
    assert "입력이 바뀌었습니다" in client.get(f"/projects/{pid}").text  # 이전 값에 표시를 단다
    service.confirm_parameters(u["kim"], pid)
    client.post(f"/projects/{pid}/valuation", data={"csrf": token})
    page = client.get(f"/projects/{pid}").text
    found = service.latest_valuation(u["kim"], pid)
    assert found is not None
    result = found[2]
    assert result.concluded_value != result.tech_value
    text = headline(result)
    assert f"{result.concluded_value:,.1f}" in text
    assert page.count(text) == 2, "알림과 단계 표"
    assert "입력이 바뀌었습니다" not in page


def test_buttons_of_other_roles_are_not_drawn(service: ProjectService) -> None:  # noqa: F811
    u = _users(service)
    pid = _ready(service, u["kim"])
    evaluator_only = ("파라미터 확정", "가치 산정 실행", "분석 실행", "올리기")
    for name in ("lee", "park"):
        client, _ = _client(service, name)
        page = client.get(f"/projects/{pid}").text
        forms = re.sub(r"<li>.*?</li>", "", page, flags=re.S)
        assert not [
            b for b in evaluator_only if re.search(rf"<button[^>]*>{b.strip('><')}<", forms)
        ]
    client, _ = _client(service, "kim")
    page = client.get(f"/projects/{pid}").text
    assert all(re.search(rf"<button[^>]*>{b}<", page) for b in evaluator_only)
    assert "발행 (승인자)" not in page and "검토 승인 (검토자)" not in page
