"""Phase V: 입력 화면은 값을 잃거나 바꾸지 않는다."""

from __future__ import annotations

import copy
import html
import json
import re
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tve_engine import ValuationInput
from tve_engine.io import read_document

from tve_core.service import ProjectService
from tve_core.web import forms

from .test_inputs import _new_project, client  # noqa: F401
from .test_rnpv import _form_body
from .test_workbench import service  # noqa: F401

EXAMPLES = Path(__file__).parents[2] / "engine" / "examples"


def _full_input(purpose: str) -> dict[str, Any]:
    """표마다 옛 화면 한도(8줄)를 넘기고, 화면에 없는 값과 자릿수가 긴 값을 넣은 입력."""
    name = "in_kind" if purpose == "in_kind_contribution" else purpose
    d = copy.deepcopy(read_document(EXAMPLES / f"{name}_example.yaml"))
    tech = read_document(EXAMPLES / "tech_transfer_example.yaml")
    d["royalty"] = copy.deepcopy(tech["royalty"])
    d["royalty"]["base_rate"] = {
        "method": "comparable",
        "comparables": [
            {"name": f"거래 {i}", "rate": 0.0312345678 + i / 1000, "note": f"메모 {i}"}
            for i in range(10)
        ],
    }
    d["contribution"].pop("tech_share", None)
    d["contribution"]["tech_share_table"] = [
        {
            "name": f"구성 {c}",
            "weight": 0.1,
            "elements": [{"name": f"요소 {e}", "weight": 0.1, "target": e < 6} for e in range(10)],
        }
        for c in range(10)
    ]
    for key in ("cogs_ratio", "sga_ratio"):
        d["operating"].pop(key, None)
    d["operating"]["peers"] = {
        "rationale": "동일 제품군",
        "apply": ["cogs_ratio", "sga_ratio"],
        "companies": [
            {
                "name": f"기업 {c}",
                "source": "DART",
                "note": f"선정 사유 {c}",
                "years": [
                    {"year": y, "cogs_ratio": 0.6123456789, "sga_ratio": 0.2}
                    for y in range(2022, 2026)
                ],
            }
            for c in range(5)
        ],
    }
    d["rnpv"] = {
        "variant": "royalty",
        "royalty_rate": 0.04,
        "stages": [{"name": f"단계 {i}", "years": 1, "success_rate": 0.9} for i in range(9)],
        "front_payments": [{"period": 1 + i % 5, "amount": 1234567.89 + i} for i in range(9)],
        "development_costs": [{"period": 1, "amount": 10.5}],
    }
    d["cost"] = {
        "method": "historical",
        "rationale": "참고",
        "items": [{"name": f"항목 {i}", "amount": 12345678.9 + i} for i in range(10)],
    }
    d["market"] = {
        "rationale": "유사 거래",
        "comparables": [
            {
                "name": f"사례 {i}",
                "price": 87654321.5 + i,
                "source": "NTB",
                "note": f"참고 메모 {i}",
                "time_factor": 1.0234567,
                "time_basis": "생산자물가지수",
                "adjustments": [
                    {"factor": "기술성", "ratio": 1.1, "rationale": "성능 우위"},
                    {"factor": "시장성", "ratio": 0.9, "rationale": "시장 규모"},
                    {"factor": "기타 요소", "ratio": 1.05, "rationale": "화면에 없는 요소"},
                ],
            }
            for i in range(10)
        ],
    }
    d["conclusion"] = {
        "method": "weighted",
        "weights": {"기술요소법": 1},
        "external": [
            {"method": f"외부 {i}", "value": 7654321.5, "weight": 2, "rationale": "감정평가서"}
            for i in range(9)
        ],
        "rationale": "병행",
    }
    d["scenarios"] = [
        {"name": f"시나리오 {i}", "overrides": {"economic_life": {"final_years": 4}}}
        for i in range(6)
    ]
    return d


def _meaning(draft: dict[str, Any]) -> dict[str, Any]:
    """기본값을 채운 입력. 외부 방법의 가중치는 어느 칸에 적혔든 같은 뜻이므로 한곳에 모은다."""
    d = ValuationInput.model_validate(draft).model_dump(mode="json")
    for ext in d["conclusion"]["external"]:
        weight = ext.pop("weight")
        if weight:
            d["conclusion"]["weights"][ext["method"]] = weight
    return d


@pytest.mark.parametrize("purpose", ["ip_collateral", "tech_transfer", "in_kind_contribution"])
def test_saving_every_section_unchanged_keeps_the_input(
    client: TestClient,  # noqa: F811
    service: ProjectService,  # noqa: F811
    purpose: str,
) -> None:
    kim = service.get_user("kim")
    pid = _new_project(client, purpose)
    service.set_input(kim, pid, _full_input(purpose))
    draft, errors = service.input_draft(kim, pid)
    assert errors == []
    before = _meaning(draft)
    for section in forms.sections_for(service.project(kim, pid).purpose):
        r = client.post(
            f"/projects/{pid}/inputs/{section.id}", data=_form_body(client, pid, section.id)
        )
        assert r.status_code == 303, (section.id, re.findall(r"저장하지 못했습니다[^<]*", r.text))
        draft, errors = service.input_draft(kim, pid)
        assert errors == [], section.id
        after = _meaning(draft)
        for key in before:
            assert after[key] == before[key], (section.id, key)


@pytest.mark.parametrize(
    ("section", "cell", "message"),
    [
        ("contribution", "comp.0.weight", "구성 0 비중: 값을 넣으세요"),
        ("contribution", "comp.0.el.1.weight", "구성 0 요소 1 비중: 값을 넣으세요"),
        ("royalty", "cmp.2.rate", "거래 2 로열티율: 값을 넣으세요"),
        ("rnpv", "stg.1.rate", "단계 1 성공확률: 값을 넣으세요"),
        ("rnpv", "stg.1.years", "단계 1 기간: 값을 넣으세요"),
        ("rnpv", "rcf.0.amount", "현금 항목 1 금액: 값을 넣으세요"),
        ("cost", "cst.3.amount", "항목 3 금액: 값을 넣으세요"),
        ("market", "mkt.4.price", "사례 4 거래금액: 값을 넣으세요"),
        ("conclusion", "ext.0.value", "외부 방법 '외부 0': 결과 금액을 넣으세요"),
        ("analysis", "sc.0.name", "시나리오 1: 이름을 넣으세요"),
    ],
)
def test_blank_cell_is_reported_not_saved_as_zero(
    client: TestClient,  # noqa: F811
    service: ProjectService,  # noqa: F811
    section: str,
    cell: str,
    message: str,
) -> None:
    kim = service.get_user("kim")
    pid = _new_project(client, "tech_transfer")
    service.set_input(kim, pid, _full_input("tech_transfer"))
    before = service.input_draft(kim, pid)[0]
    body = _form_body(client, pid, section)
    assert body[cell] != [""], cell
    r = client.post(f"/projects/{pid}/inputs/{section}", data={**body, cell: [""]})
    assert r.status_code == 422 and message in html.unescape(r.text)
    assert service.input_draft(kim, pid)[0] == before
    # 방금 보낸 값이 화면에 그대로 실려 돌아온다
    found = re.search(r"data-restore='([^']*)'", r.text)
    assert found
    sent = json.loads(found[1])
    assert [cell, ""] in sent and not [k for k, _ in sent if k == "csrf"]


def test_market_reasons_change_only_where_shown() -> None:
    """근거 칸을 고치면 그 칸이 보여 준 근거만 바뀌고, 따로 적힌 근거는 남는다."""
    old = _full_input("tech_transfer")["market"]["comparables"][0]
    assert forms.market_basis(old) == "성능 우위" and forms.market_other_bases(old)
    draft = {"market": {"comparables": [old]}}
    form = {
        "mkt.0.name": "이름 바꿈",
        "mkt.0.orig": old["name"],
        "mkt.0.price": "100",
        "mkt.0.time": "1.02",
        "mkt.0.adopted": "on",
        "mkt.0.basis": "성능 20% 우위",
        **{
            f"mkt.0.f{i}": "1.2"
            for i, factor in enumerate(forms.MARKET_FACTORS)
            if factor in ("기술성", "시장성")
        },
    }
    forms._market_rows(draft, form)
    row = draft["market"]["comparables"][0]
    reasons = {a["factor"]: a["rationale"] for a in row["adjustments"]}
    assert reasons["기술성"] == "성능 20% 우위" and reasons["시장성"] == "시장 규모"
    assert reasons["기타 요소"] == "화면에 없는 요소"
    assert row["time_basis"] == "생산자물가지수" and row["note"] == "참고 메모 0"


@pytest.mark.parametrize("value", [0.1, 1 / 3, 0.052, 12345678.9, 987654321012.25, 1e-7, 0, 40, -5])
@pytest.mark.parametrize("percent", [False, True])
def test_displayed_number_reads_back_exactly(value: float, percent: bool) -> None:
    shown = forms.num(value, percent)
    assert "e" not in shown.lower()
    assert forms._number(shown, "칸", percent=percent) == value
