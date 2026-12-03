from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import docx
import pytest
from tve_engine import ValuationInput, evaluate
from tve_engine.io import read_document

from tve_core.agents.context import AgentContext
from tve_core.agents.tools import OUTPUT_TOOLS
from tve_core.documents import ingest
from tve_core.evidence import CitationCheck, CitationStatus, Reliability
from tve_core.llm import (
    BackendConfig,
    FakeBackend,
    Gateway,
    GatewayConfig,
    LlmRequest,
    LlmResponse,
    RoutingConfig,
    Tier,
)
from tve_core.reports import (
    ReportDraft,
    ReportSpec,
    Sentence,
    build_report,
    check_report,
    render_docx,
)
from tve_core.reports.placeholders import Resolver
from tve_core.security import DataClass

from .builders import make_docx, make_hwpx, make_pdf
from .conftest_engine import EXAMPLE

SPEC = ReportSpec.builtin("ip_collateral")
CLAIM_1 = (
    "청구항 1. 리튬 함유 전구체를 400도 이하에서 열처리하는 단계를 포함하는 고체전해질 제조방법."
)

FINDINGS: list[tuple[str, str, str, str]] = [
    # (문서, topic, 서술, 인용)
    (
        "기술설명서.docx",
        "tech.overview",
        "대상 기술은 황화물계 고체전해질을 저온에서 합성하는 공정이다.",
        "본 기술은 황화물계 고체전해질을 400도 이하 저온에서 합성하는 공정이다.",
    ),
    (
        "기술설명서.docx",
        "tech.differentiation",
        "의뢰기업은 기존 고온 공정 대비 에너지 사용량을 30% 줄인다고 제시하였다.",
        "기존 고온 공정 대비 에너지 사용량을 30% 줄인다.",
    ),
    (
        "특허공보.hwpx",
        "patent.rights",
        "대상 특허는 2022년 등록되었으며 독립항은 400도 이하 열처리 단계를 포함한다.",
        CLAIM_1,
    ),
    (
        "특허공보.hwpx",
        "patent.collateral",
        "등록 특허로서 권리가 확정되어 있어 담보 처분의 전제 조건을 갖추었다.",
        "등록번호 10-2370000 (2022.03.02 등록)",
    ),
    (
        "시장자료.pdf",
        "market.overview",
        "국내 고체전해질 시장 규모는 2025년 1,250억 원으로 추정된다.",
        "국내 고체전해질 시장 규모는 2025년 1,250억 원으로 추정된다.",
    ),
    (
        "시장자료.pdf",
        "market.competition",
        "국내 시장은 주요 경쟁사 3개사가 점유율 62%를 차지한다.",
        "주요 경쟁사는 3개사이며 국내 점유율은 합계 62%이다.",
    ),
    (
        "사업계획서.docx",
        "business.plan",
        "의뢰기업은 2027년 매출 140억 원을 목표로 제시하였다.",
        "2027년 매출 140억 원을 목표로 한다.",
    ),
    (
        "사업계획서.docx",
        "business.risks",
        "양산 설비 투자가 2026년 하반기에 완료될 예정이어서 일정 지연 위험이 있다.",
        "양산 설비 투자는 2026년 하반기에 완료할 예정이다.",
    ),
]


@pytest.fixture(scope="module")
def setup() -> dict[str, Any]:
    docs = [
        ingest(
            make_docx(
                "기술설명서",
                [
                    "본 기술은 황화물계 고체전해질을 400도 이하 저온에서 합성하는 공정이다.",
                    "기존 고온 공정 대비 에너지 사용량을 30% 줄인다.",
                ],
            ),
            "기술설명서.docx",
        ),
        ingest(
            make_hwpx(
                [
                    "발명의 명칭: 고체전해질 제조방법",
                    "등록번호 10-2370000 (2022.03.02 등록)",
                    CLAIM_1,
                ]
            ),
            "특허공보.hwpx",
        ),
        ingest(
            make_pdf(
                [
                    [
                        "시장 현황",
                        "국내 고체전해질 시장 규모는 2025년 1,250억 원으로 추정된다.",
                        "주요 경쟁사는 3개사이며 국내 점유율은 합계 62%이다.",
                    ]
                ]
            ),
            "시장자료.pdf",
        ),
        ingest(
            make_docx(
                "사업계획서",
                [
                    "2027년 매출 140억 원을 목표로 한다.",
                    "양산 설비 투자는 2026년 하반기에 완료할 예정이다.",
                ],
            ),
            "사업계획서.docx",
        ),
    ]
    ctx = AgentContext.create("prj", docs)
    by_name = {d.filename: d.id for d in docs}
    record = next(t for t in OUTPUT_TOOLS if t.name == "record_finding")
    for filename, topic, text, quote in FINDINGS:
        out = record.invoke(
            {
                "topic": topic,
                "text": text,
                "citations": [{"document_id": by_name[filename], "quote": quote}],
            },
            ctx,
        )
        assert not out.is_error, out.content
    inp = ValuationInput.model_validate(read_document(EXAMPLE))
    return {"ctx": ctx, "inp": inp, "result": evaluate(inp)}


def _build(setup: dict[str, Any], gateway: Gateway | None = None) -> ReportDraft:
    ctx = setup["ctx"]
    return build_report(
        SPEC,
        setup["inp"],
        setup["result"],
        findings=ctx.findings,
        evidence=ctx.evidence.values(),
        gateway=gateway,
    )


def test_clean_draft_has_no_errors(setup: dict[str, Any]) -> None:
    draft = _build(setup)
    qa = check_report(draft, SPEC, setup["inp"], setup["result"])
    assert qa.passed, [i.model_dump() for i in qa.errors]
    # 예시 입력은 실무가이드 원문으로 확인된 산식만 쓴다 (가이드 외 방식이 없으면 경고도 없다)
    assert {"EVALUATOR_REVIEW", "FORM_UNVERIFIED"} <= qa.codes()
    assert "UNVERIFIED_ASSUMPTIONS" not in qa.codes()
    # 발행 시점에는 종합 의견 승인이 필요하다
    assert not check_report(draft, SPEC, setup["inp"], setup["result"], for_issue=True).passed
    draft.section("opinion").approved = True
    assert check_report(draft, SPEC, setup["inp"], setup["result"], for_issue=True).passed


def test_draft_structure_and_evidence_numbering(setup: dict[str, Any]) -> None:
    draft = _build(setup)
    # 로열티공제법·결론 섹션은 해당 결과가 있을 때만 들어간다
    assert [s.id for s in draft.sections] == [s.id for s in SPEC.sections if not s.requires_result]
    assert {x.clause for _, x in draft.sentences() if x.clause} == {
        "usage_restriction",
        "validity",
        "ai_notice",
    }
    assert {t.id for t in draft.section("valuation").tables} == {
        "life",
        "discount",
        "contribution",
        "cashflow",
    }
    evidence_rows = next(t for t in draft.section("appendix").tables if t.id == "evidence").rows
    assert [r[0] for r in evidence_rows] == [f"[{i}]" for i in range(1, len(evidence_rows) + 1)]
    assert len(draft.evidence) == len(evidence_rows) == 8


def test_render_docx(setup: dict[str, Any], tmp_path: Path) -> None:
    draft = _build(setup)
    path = render_docx(draft, SPEC, setup["inp"], setup["result"], tmp_path / "report.docx")
    d = docx.Document(str(path))
    text = "\n".join(p.text for p in d.paragraphs)
    assert "AI 활용 초안" in d.sections[0].header.paragraphs[0].text
    assert f"{setup['result'].tech_value:,.1f}백만원" in text
    assert "{{" not in text and "미해결" not in text
    assert "지식재산(IP) 담보대출 심사 목적으로만" in text
    assert "[1]" in text
    headings = [p.text for p in d.paragraphs if p.style.name.startswith("Heading")]
    assert headings[:3] == ["평가 개요", "평가 대상 기술 개요", "권리성 분석"]
    assert len(d.tables) >= 9


# --- 결함 주입: QA가 모두 잡아야 한다 ------------------------------------------------

Defect = Callable[[ReportDraft, dict[str, Any]], tuple[ReportDraft, ValuationInput]]


def _sec(draft: ReportDraft, sid: str) -> Any:
    return draft.section(sid)


def raw_number(d: ReportDraft, s: dict[str, Any]) -> Any:
    ev = _sec(d, "market").sentences[0].evidence_ids
    _sec(d, "market").sentences.append(
        Sentence(id="x1", text="시장은 매년 25% 성장한다.", evidence_ids=ev)
    )
    return d, s["inp"]


def missing_evidence(d: ReportDraft, s: dict[str, Any]) -> Any:
    _sec(d, "technology").sentences.append(Sentence(id="x2", text="이 기술은 세계 최고 수준이다."))
    return d, s["inp"]


def unknown_evidence(d: ReportDraft, s: dict[str, Any]) -> Any:
    _sec(d, "rights").sentences.append(
        Sentence(id="x3", text="권리범위가 넓다.", evidence_ids=["ev_999"])
    )
    return d, s["inp"]


def unverified_evidence(d: ReportDraft, s: dict[str, Any]) -> Any:
    eid = _sec(d, "market").sentences[0].evidence_ids[0]
    bad = CitationCheck(status=CitationStatus.NOT_FOUND)
    d.evidence[eid] = d.evidence[eid].model_copy(update={"check": bad})
    return d, s["inp"]


def missing_clause(d: ReportDraft, s: dict[str, Any]) -> Any:
    ov = _sec(d, "overview")
    ov.sentences = [x for x in ov.sentences if x.clause != "usage_restriction"]
    return d, s["inp"]


def altered_clause(d: ReportDraft, s: dict[str, Any]) -> Any:
    for x in _sec(d, "overview").sentences:
        if x.clause == "validity":
            x.text = "본 보고서는 기한 없이 유효하다."
    return d, s["inp"]


def bad_placeholder(d: ReportDraft, s: dict[str, Any]) -> Any:
    _sec(d, "valuation").sentences[0].text = "기술가치는 {{v:tech_valeu}}이다."
    return d, s["inp"]


def tampered_table(d: ReportDraft, s: dict[str, Any]) -> Any:
    table = next(t for t in _sec(d, "valuation").tables if t.id == "cashflow")
    pv = next(r for r in table.rows if r[0] == "현재가치")
    pv[1] = "999.9"
    return d, s["inp"]


def stale_input(d: ReportDraft, s: dict[str, Any]) -> Any:
    changed = s["inp"].model_copy(
        update={"discounting": s["inp"].discounting.model_copy(update={"convention": "mid_year"})}
    )
    return d, changed


def empty_section(d: ReportDraft, s: dict[str, Any]) -> Any:
    _sec(d, "rights").sentences = []
    return d, s["inp"]


def missing_disclosure(d: ReportDraft, s: dict[str, Any]) -> Any:
    ap = _sec(d, "appendix")
    ap.tables = [t for t in ap.tables if t.id != "assumptions"]
    # 가이드 외 방식(기중 할인)을 써서 원문 확인 전 산식이 생기게 한다
    data = s["inp"].model_dump(mode="json")
    data["discounting"]["convention"] = "mid_year"
    return d, ValuationInput.model_validate(data)


def low_reliability(d: ReportDraft, s: dict[str, Any]) -> Any:
    for eid in [e for x in _sec(d, "market").sentences for e in x.evidence_ids]:
        d.evidence[eid] = d.evidence[eid].model_copy(update={"reliability": Reliability.C})
    return d, s["inp"]


@pytest.mark.parametrize(
    ("defect", "code", "is_error"),
    [
        (raw_number, "RAW_NUMBER", True),
        (missing_evidence, "MISSING_EVIDENCE", True),
        (unknown_evidence, "UNKNOWN_EVIDENCE", True),
        (unverified_evidence, "UNVERIFIED_EVIDENCE", True),
        (missing_clause, "MISSING_CLAUSE", True),
        (altered_clause, "CLAUSE_ALTERED", True),
        (bad_placeholder, "UNRESOLVED_PLACEHOLDER", True),
        (tampered_table, "TABLE_MISMATCH", True),
        (stale_input, "STALE_INPUT", True),
        (empty_section, "EMPTY_SECTION", True),
        (missing_disclosure, "MISSING_DISCLOSURE", True),
        (low_reliability, "LOW_RELIABILITY", False),
    ],
    ids=lambda v: v.__name__ if callable(v) else None,
)
def test_qa_detects_injected_defects(
    setup: dict[str, Any], defect: Defect, code: str, is_error: bool
) -> None:
    draft, inp = defect(_build(setup), setup)
    qa = check_report(
        draft, SPEC, inp, evaluate(inp) if inp is not setup["inp"] else setup["result"]
    )
    assert code in qa.codes()
    assert (not qa.passed) == is_error


def test_conservatism_warning(setup: dict[str, Any]) -> None:
    data = read_document(EXAMPLE)
    data["revenue"]["market_share"] = [0.01, 0.02, 0.04, 0.06, 0.08, 0.09, 0.1, 0.1, 0.1]
    inp = ValuationInput.model_validate(data)
    result = evaluate(inp)
    draft = build_report(SPEC, inp, result, findings=setup["ctx"].findings)
    codes = [
        i.message for i in check_report(draft, SPEC, inp, result).issues if i.code == "CONSERVATISM"
    ]
    assert any("성장률" in m for m in codes) and any("점유율" in m for m in codes)


# --- LLM 초안 --------------------------------------------------------------------


def _gateway(fake: FakeBackend) -> Gateway:
    return Gateway(
        GatewayConfig(backends=[fake.config], routing=RoutingConfig(preference=["fake"])),
        backends={"fake": fake},
    )


def test_llm_drafting_keeps_only_allowed_evidence(setup: dict[str, Any]) -> None:
    cfg = BackendConfig(
        name="fake",
        kind="fake",
        max_data_class=DataClass.C3,
        models={Tier.LIGHT: "l", Tier.STANDARD: "s", Tier.HEAVY: "h"},
    )
    fake = FakeBackend(cfg)

    def submit(request: LlmRequest) -> LlmResponse:
        payload = json.loads(request.messages[0].parts[0].text)  # type: ignore[union-attr]
        ids = [e["id"] for f in payload["findings"] for e in f["evidence"]]
        return fake.tool(
            "submit_section",
            {
                "sentences": [
                    {
                        "text": f"{payload['section']} 초안 문장이다.",
                        "evidence_ids": [ids[0], "ev_forged"],
                    },
                ]
            },
        )

    narrative = [s for s in SPEC.sections if s.kind == "narrative"]
    fake.push(*[submit] * (len(narrative) - 1), "도구 없이 답함")  # 마지막 섹션은 대체 경로
    draft = _build(setup, _gateway(fake))
    assert all(r.purpose == "draft" and r.data_class == DataClass.C3 for r in fake.requests)
    tech = draft.section("technology").sentences
    assert tech[0].origin == "ai" and "ev_forged" not in tech[0].evidence_ids
    assert any("허용되지 않은 근거" in w for w in draft.warnings)
    assert any("LLM 초안을 받지 못해" in w for w in draft.warnings)
    assert draft.section("opinion").sentences[0].origin == "finding"


def test_placeholder_formatting(setup: dict[str, Any]) -> None:
    r = Resolver(setup["inp"], setup["result"], SPEC.clauses, SPEC.validity)
    assert r.resolve("{{p:operating.cogs_ratio}}") == "62.00%"
    assert r.resolve("{{p:revenue.base_year_revenue}}") == "1,200"
    assert r.resolve("{{m:purpose_label}}") == "지식재산(IP) 담보대출"
    assert r.resolve("{{v:economic_life}}") == "8년(산정 8.45년)"
    assert r.unresolved("{{p:missing.path}} {{v:x}}") == ["{{p:missing.path}}", "{{v:x}}"]
    assert r.unresolved("{{p:한글.경로}}") == ["형식이 잘못된 자리표시자"]  # 키는 영문 경로만
