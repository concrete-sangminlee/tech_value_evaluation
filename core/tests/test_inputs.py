"""C2 평가자 입력 화면: YAML 없이 폼만으로 세 가지 목적의 평가를 끝까지 입력한다.

브라우저와 같은 폼 제출(application/x-www-form-urlencoded)을 TestClient로 보낸다. 화면은 JS 없이
서버 렌더링이므로 이 테스트가 실제 브라우저 동작과 같다.
"""

from __future__ import annotations

import math
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tve_engine import ValuationInput
from tve_engine.scoring import tech_risk_premium

from tve_core.auth import Role
from tve_core.service import ProjectService
from tve_core.web.app import create_app

from .html_util import visible
from .test_workbench import PASSWORD, _csrf, _login, service  # noqa: F401


def _post(client: TestClient, pid: str, section: str, data: dict[str, Any]) -> str:
    token = _csrf(client, f"/projects/{pid}/inputs")
    r = client.post(f"/projects/{pid}/inputs/{section}", data={"csrf": token, **data})
    assert r.status_code == 303, r.text
    page = client.get(f"/projects/{pid}/inputs").text
    return page


def _new_project(client: TestClient, purpose: str) -> str:
    token = _csrf(client, "/")
    r = client.post(
        "/projects",
        data={
            "csrf": token,
            "name": f"폼 입력 {purpose}",
            "valuation_date": "2026-12-31",
            "purpose": purpose,
        },
    )
    return r.headers["location"].rsplit("/", 1)[-1]


def _sheet(sheet: str, n: int, score: int) -> dict[str, str]:
    return {f"sheet.{sheet}.{i}": str(score) for i in range(n)}


def _common(client: TestClient, pid: str) -> None:
    _post(
        client,
        pid,
        "basics",
        {
            "meta.name": "폼 입력 평가",
            "meta.valuation_date": "2026-12-31",
            "meta.currency_unit": "백만원",
            "meta.methodology": "kr-guide-2021",
        },
    )
    _post(
        client, pid, "life", {"economic_life.method": "direct", "economic_life.rounding": "round"}
    )
    _post(
        client,
        pid,
        "life",
        {
            "economic_life.method": "direct",
            "economic_life.years": "5",
            "economic_life.rounding": "round",
            "economic_life.legal_remaining_years": "12",
        },
    )
    _post(
        client,
        pid,
        "revenue",
        {
            "revenue.method": "explicit",
            "revenue.base_year_revenue": "800",
            "revenue.values": ["1,000", "1200", "1400", "1500", "1500", ""],
        },
    )
    _post(
        client,
        pid,
        "operating",
        {
            "operating.cogs_ratio": ["55", "", ""],
            "operating.sga_ratio": ["20"],
            "operating.depreciation_ratio": ["3"],
            "operating.capex_ratio": ["3"],
            "operating.nwc_ratio": ["10"],
            "operating.investment_recovery": "on",
        },
    )
    _post(client, pid, "tax", {"tax.method": "flat"})
    _post(client, pid, "tax", {"tax.method": "flat", "tax.rate": "22"})
    _post(
        client,
        pid,
        "contribution",
        {
            "contribution.industry_factor.value": "50",
            "contribution.industry_factor.industry_code": "C20",
            **_sheet("strength", 20, 3),
            "memo.strength.0": "선행기술 대비 공정 온도 400℃ 이하",
            "comp.0.name": "소재",
            "comp.0.weight": "60",
            "comp.0.el.0.name": "합성",
            "comp.0.el.0.weight": "50",
            "comp.0.el.0.target": "on",
            "comp.0.el.1.name": "정제",
            "comp.0.el.1.weight": "50",
            "comp.1.name": "공정",
            "comp.1.weight": "40",
            "comp.1.el.0.name": "열처리",
            "comp.1.el.0.weight": "100",
        },
    )
    _post(client, pid, "discount", {"discount_rate.method": "wacc_buildup"})
    _post(
        client,
        pid,
        "discount",
        {
            "discount_rate.method": "wacc_buildup",
            "discount_rate.buildup.risk_free_rate": "3",
            "discount_rate.buildup.beta": "1.1",
            "discount_rate.buildup.market_risk_premium": "6",
            "discount_rate.buildup.size_premium": "2",
            "discount_rate.buildup.tech_risk_method": "scores",
            "discount_rate.buildup.base_cost_of_debt": "4.5",
            "discount_rate.buildup.company_size": "small",
            "discount_rate.buildup.debt_ratio": "30",
            "discount_rate.buildup.marginal_tax_rate": "20.9",
            **_sheet("risk", 10, 3),
        },
    )
    _post(
        client,
        pid,
        "analysis",
        {
            "sensitivity": "on",
            "sc.0.name": "보수",
            "sc.0.description": "할인율 상향",
            "sc.0.rate": "25",
        },
    )


@pytest.fixture
def client(service: ProjectService) -> TestClient:  # noqa: F811
    admin = service.create_user("admin", "관리자", PASSWORD, [Role.ADMIN])
    service.create_user("kim", "kim", PASSWORD, [Role.EVALUATOR], by=admin)
    c = TestClient(create_app(service), follow_redirects=False)
    _login(c, "kim")
    return c


def test_ip_collateral_inputs_without_yaml(client: TestClient, service: ProjectService) -> None:  # noqa: F811
    pid = _new_project(client, "ip_collateral")
    page = client.get(f"/projects/{pid}/inputs").text
    assert "개별기술강도" in page and "로열티공제법" not in visible(page).split("<h2>")[1:][0]
    _common(client, pid)
    kim = service.get_user("kim")
    draft, errors = service.input_draft(kim, pid)
    assert errors == [], errors
    assert draft["operating"]["cogs_ratio"] == 0.55  # 첫 칸만 → 단일 값
    assert draft["revenue"]["values"] == [1000, 1200, 1400, 1500, 1500]
    assert draft["contribution"]["tech_strength"]["technical_scores"] == [3] * 10
    notes = service.input_notes(kim, pid)
    assert notes["strength"]["0"].startswith("선행기술")

    page = client.get(f"/projects/{pid}/inputs").text
    assert "미리 계산" in page and "기술가치(기술요소법)" in page

    service.confirm_parameters(kim, pid)
    result = service.run_valuation(kim, pid)
    assert math.isclose(result.contribution.tech_share or 0, 0.3)  # 기술구성표 60% × 50%
    step = next(s for s in result.trace if s.key == "discount.tech_risk_premium")
    assert math.isclose(step.value, tech_risk_premium(30))
    assert result.sensitivity is not None and result.scenarios[0].name == "보수"


def test_tech_transfer_and_in_kind_sections(client: TestClient, service: ProjectService) -> None:  # noqa: F811
    kim = service.get_user("kim")
    pid = _new_project(client, "tech_transfer")
    _common(client, pid)
    page = _post(
        client,
        pid,
        "royalty",
        {
            "royalty.base_rate.method": "industry_stats",
            "royalty.base_rate.industry.industry_code": "C20",
            "royalty.base_rate.industry.q1": "2",
            "royalty.base_rate.industry.median": "3.5",
            "royalty.base_rate.industry.q3": "5",
            "royalty.base_rate.point": "median",
            "royalty.base_rate.skipped_steps_reason": "공개 거래사례 없음",
            "royalty.pioneering_rate": "100",
            **_sheet("adjustment", 15, 1),
        },
    )
    _post(
        client,
        pid,
        "conclusion",
        {
            "conclusion.method": "selected",
            "conclusion.selected": "로열티공제법",
            "conclusion.rationale": "기술이전 협상 기준",
        },
    )
    _, errors = service.input_draft(kim, pid)
    assert errors == [], errors
    service.confirm_parameters(kim, pid)
    r = service.run_valuation(kim, pid)
    assert r.royalty is not None and math.isclose(r.royalty.adjustment_factor, 1.5)
    assert r.concluded_value == r.royalty.value

    pid2 = _new_project(client, "in_kind_contribution")
    page = client.get(f"/projects/{pid2}/inputs").text
    assert "출자 가액" in page and "조정계수1" not in visible(page)
    _common(client, pid2)
    _post(
        client,
        pid2,
        "in_kind",
        {
            "in_kind.contribution_amount": "100",
            "in_kind.route": "new_shares",
            "in_kind.contributor": "홍길동",
            "in_kind.shares": "10000",
        },
    )
    _, errors = service.input_draft(kim, pid2)
    assert errors == [], errors
    service.confirm_parameters(kim, pid2)
    assert service.run_valuation(kim, pid2).in_kind is not None


def test_form_errors_are_reported(client: TestClient, service: ProjectService) -> None:  # noqa: F811
    pid = _new_project(client, "ip_collateral")
    token = _csrf(client, f"/projects/{pid}/inputs")
    # 점수표 일부만 입력
    r = client.post(
        f"/projects/{pid}/inputs/contribution", data={"csrf": token, "sheet.strength.0": "3"}
    )
    assert r.status_code == 303
    page = client.get(f"/projects/{pid}/inputs").text
    assert "점수가 빠진 항목" in page
    # 숫자가 아닌 값
    token = _csrf(client, f"/projects/{pid}/inputs")
    client.post(
        f"/projects/{pid}/inputs/tax", data={"csrf": token, "tax.method": "flat", "tax.rate": "abc"}
    )
    assert "숫자가 아닙니다" in client.get(f"/projects/{pid}/inputs").text
    # 중간에 빈 칸
    token = _csrf(client, f"/projects/{pid}/inputs")
    client.post(
        f"/projects/{pid}/inputs/revenue",
        data={"csrf": token, "revenue.method": "explicit", "revenue.values": ["1", "", "3"]},
    )
    assert "빈 칸" in client.get(f"/projects/{pid}/inputs").text
    # 알 수 없는 섹션
    token = _csrf(client, f"/projects/{pid}/inputs")
    assert client.post(f"/projects/{pid}/inputs/nope", data={"csrf": token}).status_code == 404


# ---------------------------------------------------------------- 왕복 (저장해도 바뀌지 않음)

from html.parser import HTMLParser  # noqa: E402


class _Forms(HTMLParser):
    """화면의 폼을 브라우저가 제출하는 것과 같은 (이름, 값) 목록으로 읽는다."""

    def __init__(self) -> None:
        super().__init__()
        self.forms: dict[str, list[tuple[str, str]]] = {}
        self._action: str | None = None
        self._select: str | None = None
        self._selected: str | None = None
        self._first_option: str | None = None
        self._textarea: str | None = None
        self._text = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v or "" for k, v in attrs}
        if tag == "form" and "/inputs/" in a.get("action", ""):
            self._action = a["action"].rsplit("/", 1)[-1]
            self.forms[self._action] = []
        if self._action is None:
            return
        fields = self.forms[self._action]
        if tag == "input" and "name" in a:
            kind = a.get("type", "text")
            if kind in ("checkbox", "radio"):
                if "checked" in a:
                    fields.append((a["name"], a.get("value") or "on"))
            else:
                fields.append((a["name"], a.get("value", "")))
        elif tag == "select":
            self._select, self._selected, self._first_option = a["name"], None, None
        elif tag == "option" and self._select is not None:
            if self._first_option is None:
                self._first_option = a.get("value", "")
            if "selected" in a:
                self._selected = a.get("value", "")
        elif tag == "textarea":
            self._textarea, self._text = a["name"], ""

    def handle_data(self, data: str) -> None:
        if self._textarea is not None:
            self._text += data

    def handle_endtag(self, tag: str) -> None:
        if self._action is None:
            return
        if tag == "select" and self._select is not None:
            value = self._selected if self._selected is not None else self._first_option or ""
            self.forms[self._action].append((self._select, value))
            self._select = None
        elif tag == "textarea" and self._textarea is not None:
            self.forms[self._action].append((self._textarea, self._text))
            self._textarea = None
        elif tag == "form":
            self._action = None


@pytest.mark.parametrize(
    ("purpose", "example"),
    [
        ("ip_collateral", "ip_collateral_example.yaml"),
        ("tech_transfer", "tech_transfer_example.yaml"),
        ("in_kind_contribution", "in_kind_example.yaml"),
    ],
)
def test_saving_unchanged_forms_keeps_input(
    client: TestClient,
    service: ProjectService,  # noqa: F811
    purpose: str,
    example: str,
) -> None:
    from pathlib import Path

    from tve_engine.io import read_document

    kim = service.get_user("kim")
    pid = _new_project(client, purpose)
    data = read_document(Path(__file__).parents[2] / "engine" / "examples" / example)
    service.set_input(kim, pid, data)
    before, errors = service.input_draft(kim, pid)
    assert errors == []
    parser = _Forms()
    parser.feed(client.get(f"/projects/{pid}/inputs").text)
    assert set(parser.forms) >= {
        "basics",
        "revenue",
        "operating",
        "life",
        "contribution",
        "discount",
    }
    for section, fields in parser.forms.items():
        token = _csrf(client, f"/projects/{pid}/inputs")
        body: dict[str, list[str]] = {"csrf": [token]}
        for k, v in fields:
            if k != "csrf":
                body.setdefault(k, []).append(v)
        r = client.post(f"/projects/{pid}/inputs/{section}", data=body)
        assert r.status_code == 303
        after, errors = service.input_draft(kim, pid)
        assert errors == [], (section, errors)
        norm_before = ValuationInput.model_validate(before).model_dump(mode="json")
        norm_after = ValuationInput.model_validate(after).model_dump(mode="json")
        assert norm_after == norm_before, (section, _diff(norm_before, norm_after))


def _diff(a: Any, b: Any, path: str = "") -> list[str]:
    if isinstance(a, dict) and isinstance(b, dict):
        out: list[str] = []
        for k in sorted(set(a) | set(b)):
            out += _diff(a.get(k), b.get(k), f"{path}.{k}")
        return out
    return [] if a == b else [f"{path}: {a!r} → {b!r}"]


def test_evidence_viewer_and_history(client: TestClient, service: ProjectService) -> None:  # noqa: F811
    from pathlib import Path

    from tve_engine.io import read_document

    kim = service.get_user("kim")
    pid = _new_project(client, "ip_collateral")
    service.upload(
        kim, pid, "기술설명서.txt", "회사명: 가상소재\n공정 온도는 400도 이하이다.\n".encode()
    )
    doc_id = service.documents(kim, pid)[0].id
    page = client.get(f"/projects/{pid}/documents/{doc_id}?at=line:2")
    assert page.status_code == 200
    assert 'class="block text hit"' in page.text and "400도" in page.text
    assert "찾지 못했습니다" in client.get(f"/projects/{pid}/documents/{doc_id}?at=line:99").text
    assert client.get(f"/projects/{pid}/documents/nope").status_code == 404
    assert any(e.action == "document.view" for e in service.audit.events)

    data = read_document(
        Path(__file__).parents[2] / "engine" / "examples" / "ip_collateral_example.yaml"
    )
    service.set_input(kim, pid, data)
    service.confirm_parameters(kim, pid)
    service.run_valuation(kim, pid)
    data["discount_rate"]["buildup"]["beta"] = 1.4
    service.set_input(kim, pid, data)
    service.confirm_parameters(kim, pid)
    service.run_valuation(kim, pid)
    history = service.valuation_history(kim, pid)
    assert len(history) == 2
    assert [c["path"] for c in history[0]["changes"]] == ["discount_rate.buildup.beta"]
    assert history[0]["changes"][0]["after"] == 1.4
    html = client.get(f"/projects/{pid}/history").text
    assert "discount_rate.buildup.beta" in html and "첫 실행" in html
