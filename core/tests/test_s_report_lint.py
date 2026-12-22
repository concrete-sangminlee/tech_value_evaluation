"""Phase S: 세 목적 × 단일·복수 방법 보고서의 문장 점검 (회귀 방지).

보고서를 실제 서비스로 만들어 DOCX·HWPX까지 내보내고, 모든 문장에서 빈 치환 흔적과
방법의 역할을 고정한 옛 문구가 없는지 본다.
"""

from __future__ import annotations

import copy
import io
import zipfile
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from docx import Document
from tve_engine.io import read_document

from tve_core.auth import Role
from tve_core.service import ProjectService

from .test_workbench import PASSWORD, service  # noqa: F401

EXAMPLES = Path(__file__).parents[2] / "engine" / "examples"
EXAMPLE = {
    "ip_collateral": "ip_collateral",
    "tech_transfer": "tech_transfer",
    "in_kind_contribution": "in_kind",
}

# 빈 자리표시자·고정 문구가 남으면 나타나는 조각
FORBIDDEN = (
    "{{",
    "}}",
    ", 에 따라",
    "((",
    "()",
    "로부터 평가기준일",
    "0.0백만원을 더",
    "(비교)",
    "(교차 검증)",
    "주된 평가 방법은 로열티공제법",
    "원가접근법 (보조)",
    "원가접근법(보조)",
)


def _document(purpose: str, multi: bool) -> dict[str, Any]:
    d = copy.deepcopy(read_document(EXAMPLES / f"{EXAMPLE[purpose]}_example.yaml"))
    tech = read_document(EXAMPLES / "tech_transfer_example.yaml")
    d.pop("conclusion", None)
    if multi:
        d["royalty"] = copy.deepcopy(tech["royalty"])
        d["cost"] = {
            "method": "historical",
            "rationale": "참고",
            "items": [{"name": "개발비", "amount": 250, "source": "결산"}],
        }
        d["market"] = {
            "rationale": "유사 거래",
            "comparables": [
                {"name": "A", "price": 400, "source": "NTB"},
                {"name": "B", "price": 450, "source": "NTB"},
            ],
        }
        d["conclusion"] = {
            "method": "selected",
            "selected": "로열티공제법",
            "rationale": "로열티 자료가 충실",
        }
    elif purpose == "tech_transfer":
        d.pop("royalty", None)  # 기술이전도 기술요소법 하나로 보고서를 만들 수 있다
    return d


def _texts(svc: ProjectService, user: Any, pid: str) -> list[str]:
    doc = Document(io.BytesIO(svc.report_docx(user, pid)))
    lines = [p.text for p in doc.paragraphs]
    lines += [c.text for t in doc.tables for row in t.rows for c in row.cells]
    return [x for x in lines if x.strip()]


@pytest.mark.parametrize("purpose", list(EXAMPLE))
@pytest.mark.parametrize("multi", [False, True], ids=["single", "multi"])
def test_report_sentences_are_clean(
    service: ProjectService,  # noqa: F811
    purpose: str,
    multi: bool,
) -> None:
    admin = service.create_user("admin", "관리자", PASSWORD, [Role.ADMIN])
    kim = service.create_user("kim", "kim", PASSWORD, [Role.EVALUATOR], by=admin)
    pid = service.create_project(kim, "점검", date(2026, 12, 31), purpose)
    service.set_input(kim, pid, _document(purpose, multi))
    service.confirm_parameters(kim, pid)
    result = service.run_valuation(kim, pid)
    draft, _ = service.build_report(kim, pid)

    ids = [s.id for s in draft.sections]
    assert len(ids) == len(set(ids))
    titles = [s.title for s in draft.sections]
    assert "가치 산정 — 기술요소법" in titles
    assert "가치 산정" not in titles  # 방법 이름 없는 제목은 없다

    texts = _texts(service, kim, pid)
    for fragment in FORBIDDEN:
        hits = [t for t in texts if fragment in t]
        assert not hits, (fragment, hits[:3])

    joined = "\n".join(texts)
    table_titles = [t.title for s in draft.sections for t in s.tables]
    if multi:
        assert result.royalty is not None
        assert "로열티공제법에 의한" in joined and "최종 평가액으로 채택하였다" in joined
        assert any(t.startswith("민감도 분석 — 로열티공제법") for t in table_titles)
    else:
        assert "평가 결과 대상 기술의 가치는" in joined
        assert not any("로열티공제법" in t for t in table_titles)
    if purpose == "in_kind_contribution":
        assert "평가기준일로부터 평가기준일" not in joined
        # 자격을 등록하지 않았으면 무엇이 빠졌는지 문장에 적힌다 (발행은 QA가 막는다)
        assert "근거 법령 미등록" in joined

    with zipfile.ZipFile(io.BytesIO(service.report_hwpx(kim, pid))) as z:
        body = "".join(
            z.read(n).decode("utf-8") for n in z.namelist() if n.startswith("Contents/section")
        )
    assert "{{" not in body and "로부터 평가기준일" not in body
