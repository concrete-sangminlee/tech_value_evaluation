from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from tve_engine import ValuationInput, evaluate

from tve_core.agents.context import AgentContext
from tve_core.agents.proposals import Proposal, apply_proposals, coerce_value
from tve_core.agents.runtime import AgentRunner, AgentSpec
from tve_core.agents.tools import DOCUMENT_TOOLS, OUTPUT_TOOLS
from tve_core.confidential import ConfidentialQueryError, ConfidentialTerms
from tve_core.connectors.base import (
    EgressBlockedError,
    EgressDisabledError,
    EgressPolicy,
    EgressProxy,
)
from tve_core.documents import ingest
from tve_core.llm import (
    BackendConfig,
    FakeBackend,
    Gateway,
    GatewayConfig,
    LlmRequest,
    LlmResponse,
    PolicyViolationError,
    RoutingConfig,
    Tier,
    ToolResult,
)
from tve_core.security import DataClass

from .builders import INCOME_STATEMENT_ROWS, make_docx, make_pdf, make_xlsx

MODELS = {Tier.LIGHT: "l", Tier.STANDARD: "s", Tier.HEAVY: "h"}


@pytest.fixture
def ctx() -> AgentContext:
    docs = [
        ingest(make_xlsx({"손익계산서": INCOME_STATEMENT_ROWS}), "재무제표.xlsx"),
        ingest(
            make_pdf(
                [["시장 현황", "국내 고체전해질 시장 규모는 2025년 1,250억 원으로 추정된다."]]
            ),
            "시장자료.pdf",
        ),
        ingest(
            make_docx(
                "사업계획서",
                [
                    "회사명: 한빛소재",
                    "(주)한빛소재는 2027년 매출 140억 원을 목표로 한다.",
                    "대표이사 김하늘",
                ],
            ),
            "사업계획서.docx",
        ),
    ]
    return AgentContext.create("prj_test", docs)


def _gateway(backend: FakeBackend) -> Gateway:
    config = GatewayConfig(
        backends=[backend.config], routing=RoutingConfig(preference=[backend.name])
    )
    return Gateway(config, backends={backend.name: backend})


def _backend(*script: Any, max_class: DataClass = DataClass.C3) -> FakeBackend:
    cfg = BackendConfig(name="fake", kind="fake", max_data_class=max_class, models=MODELS)
    return FakeBackend(cfg, script)


def _last_tool_result(request: LlmRequest) -> dict[str, Any]:
    part = request.messages[-1].parts[-1]
    assert isinstance(part, ToolResult)
    return json.loads(part.content)  # type: ignore[no-any-return]


SPEC = AgentSpec(
    name="extraction",
    label="자료 추출",
    step="extraction",
    purpose="extract",
    system_prompt="테스트 에이전트",
    tools=[t.name for t in DOCUMENT_TOOLS + OUTPUT_TOOLS],
    max_turns=8,
)


def test_extraction_flow_creates_verified_proposal(ctx: AgentContext) -> None:
    fake = _backend()

    def propose_from_extract(request: LlmRequest) -> LlmResponse:
        result = _last_tool_result(request)
        s = next(x for x in result["suggestions"] if x["key"] == "operating.cogs_ratio")
        return fake.tool(
            "propose_parameter",
            {
                "key": s["key"],
                "value": s["value"],
                "unit": "비율",
                "rationale": f"재무제표 {result['period']} 기준 {s['formula']}",
                "citations": s["citations"],
            },
        )

    fake.push(
        fake.tool("extract_financials", {"target_unit": "백만원"}),
        propose_from_extract,
        "매출원가율 0.6을 제안했습니다.",
    )
    run = AgentRunner(_gateway(fake), DOCUMENT_TOOLS + OUTPUT_TOOLS).run(SPEC, ctx, "재무 분석")
    assert run.stop_reason == "end_turn"
    assert len(run.proposal_ids) == 1
    proposal = ctx.proposals[0]
    assert proposal.key == "operating.cogs_ratio"
    assert proposal.value == pytest.approx(0.6)
    assert proposal.agent == "extraction"
    assert all(e.verified for e in proposal.evidence)
    assert {e.anchor.locator for e in proposal.evidence if e.anchor} == {
        "sheet:손익계산서!A4:D4",
        "sheet:손익계산서!A5:D5",
    }
    assert [e.action for e in ctx.audit.events if e.action.startswith("agent")] == [
        "agent.start",
        "agent.finish",
    ]


def test_fabricated_and_altered_quotes_are_rejected(ctx: AgentContext) -> None:
    market = next(d for d in ctx.documents.values() if d.filename == "시장자료.pdf")
    fake = _backend()
    fake.push(
        fake.tool(
            "propose_parameter",
            {
                "key": "revenue.market_size",
                "value": [1350.0],
                "rationale": "시장 자료 인용",
                "citations": [
                    {
                        "document_id": market.id,
                        "quote": "국내 고체전해질 시장 규모는 2025년 1,350억 원으로 추정된다.",
                    }
                ],
            },
        ),
        fake.tool(
            "propose_parameter",
            {
                "key": "revenue.market_size",
                "value": [1350.0],
                "rationale": "근거 없이 제안",
                "citations": [{"document_id": market.id, "quote": "시장은 매년 두 배로 성장한다"}],
            },
        ),
        fake.tool(
            "propose_parameter",
            {
                "key": "revenue.market_size",
                "value": [1250.0],
                "rationale": "시장 자료 원문 인용",
                "citations": [
                    {
                        "document_id": market.id,
                        "quote": "국내 고체전해질 시장 규모는 2025년 1,250억 원으로 추정된다.",
                    }
                ],
            },
        ),
        "끝",
    )
    run = AgentRunner(_gateway(fake), DOCUMENT_TOOLS + OUTPUT_TOOLS).run(
        SPEC.model_copy(update={"tools": ["propose_parameter"]}), ctx, "시장 규모"
    )
    assert [c.ok for c in run.tool_calls] == [False, False, True]
    assert "숫자 불일치" in (run.tool_calls[0].error or "")
    assert "원문에 없음" in (run.tool_calls[1].error or "")
    assert len(ctx.proposals) == 1 and ctx.proposals[0].value == [1250.0]
    assert sum(e.action == "proposal.rejected" for e in ctx.audit.events) == 2


def test_invalid_key_and_unknown_tool(ctx: AgentContext) -> None:
    fake = _backend()
    fake.push(
        fake.tool(
            "propose_parameter",
            {"key": "tech_value", "value": 999.0, "rationale": "가치 직접 제안"},
        ),
        fake.tool("delete_everything", {}),
        "끝",
    )
    run = AgentRunner(_gateway(fake), DOCUMENT_TOOLS + OUTPUT_TOOLS).run(SPEC, ctx, "x")
    assert [c.ok for c in run.tool_calls] == [False, False]
    assert "제안할 수 없는 파라미터" in (run.tool_calls[0].error or "")
    assert "사용할 수 없는 도구" in (run.tool_calls[1].error or "")
    assert ctx.proposals == []


def test_record_finding_requires_evidence(ctx: AgentContext) -> None:
    plan = next(d for d in ctx.documents.values() if d.filename == "사업계획서.docx")
    fake = _backend()
    fake.push(
        fake.tool(
            "record_finding", {"topic": "business.plan", "text": "근거 없는 낙관적 서술입니다."}
        ),
        fake.tool(
            "record_finding",
            {
                "topic": "business.plan",
                "text": "의뢰기업은 2027년 매출 140억 원을 목표로 제시했다.",
                "citations": [
                    {"document_id": plan.id, "quote": "2027년 매출 140억 원을 목표로 한다"}
                ],
            },
        ),
        "끝",
    )
    run = AgentRunner(_gateway(fake), DOCUMENT_TOOLS + OUTPUT_TOOLS).run(SPEC, ctx, "x")
    assert [c.ok for c in run.tool_calls] == [False, True]
    assert ctx.findings[0].evidence[0].reliability.value == "C"  # 의뢰기업 자체 계획


def test_document_content_keeps_conversation_confidential(ctx: AgentContext) -> None:
    """문서 검색 결과(C3)가 대화에 들어가면, C1만 허용하는 백엔드로는 다음 호출이 차단된다."""
    trusted = _backend()
    trusted.push(trusted.tool("search_documents", {"query": "시장 규모"}), "요약")
    AgentRunner(_gateway(trusted), DOCUMENT_TOOLS + OUTPUT_TOOLS).run(SPEC, ctx, "검색")
    assert trusted.requests[1].data_class == DataClass.C3

    public = _backend(max_class=DataClass.C1)
    with pytest.raises(PolicyViolationError):
        AgentRunner(_gateway(public), DOCUMENT_TOOLS + OUTPUT_TOOLS).run(
            SPEC, ctx, "검색"
        )  # 과제 자체가 C3


def test_max_turns(ctx: AgentContext) -> None:
    fake = _backend()
    fake.push(*[fake.tool("list_documents", {}) for _ in range(3)])
    run = AgentRunner(_gateway(fake), DOCUMENT_TOOLS + OUTPUT_TOOLS).run(
        SPEC.model_copy(update={"max_turns": 3}), ctx, "x"
    )
    assert run.stop_reason == "max_turns" and run.turns == 3


def test_tool_schema_has_no_refs() -> None:
    for tool in DOCUMENT_TOOLS + OUTPUT_TOOLS:
        assert "$ref" not in json.dumps(tool.spec().input_schema)


# --- 기밀어·외부 연동 ------------------------------------------------------------


def test_confidential_terms_from_documents(ctx: AgentContext) -> None:
    assert {"한빛소재", "김하늘"} <= set(ctx.terms.terms)
    assert ctx.terms.matches("한빛 소재 고체전해질 시장") == ["한빛소재"]
    with pytest.raises(ConfidentialQueryError) as exc:
        ctx.terms.check("고체전해질 시장 규모", "한빛소재 매출")
    assert exc.value.matched == ["한빛소재"]
    ctx.terms.check("고체전해질 시장 규모")  # 일반 용어는 통과


def _proxy(policy: EgressPolicy, terms: ConfidentialTerms, handler: Any) -> EgressProxy:
    return EgressProxy(policy, terms, transport=httpx.MockTransport(handler), project_id="p")


def test_egress_filters_queries_and_hosts() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"ok": True})

    proxy = _proxy(
        EgressPolicy(allowed_hosts=["kosis.kr"]), ConfidentialTerms(["한빛소재"]), handler
    )
    snap = proxy.get(
        "kosis",
        "https://kosis.kr/openapi/x",
        {"q": "고체전해질", "apiKey": "SECRET"},
        secret_params=["apiKey"],
        query_params=["q"],
    )
    assert snap.params["apiKey"] == "***" and "SECRET" not in json.dumps(
        snap.model_dump(mode="json")
    )
    assert len(calls) == 1
    proxy.get(
        "kosis",
        "https://kosis.kr/openapi/x",
        {"q": "고체전해질", "apiKey": "SECRET"},
        secret_params=["apiKey"],
        query_params=["q"],
    )
    assert len(calls) == 1  # 캐시

    with pytest.raises(ConfidentialQueryError):
        proxy.get("kosis", "https://kosis.kr/openapi/x", {"q": "한빛소재 매출"}, query_params=["q"])
    with pytest.raises(EgressBlockedError):
        proxy.get("evil", "https://evil.example.com/x", {})
    actions = [e.action for e in proxy.audit.events]
    assert actions == ["egress.request", "egress.blocked_confidential", "egress.blocked_host"]
    assert len(calls) == 1  # 차단된 요청은 나가지 않음


def test_egress_disabled_in_air_gapped_profile() -> None:
    proxy = _proxy(
        EgressPolicy(enabled=False, allowed_hosts=["kosis.kr"]),
        ConfidentialTerms(),
        lambda r: httpx.Response(200),
    )
    with pytest.raises(EgressDisabledError):
        proxy.get("kosis", "https://kosis.kr/x", {})


# --- 제안 반영 -------------------------------------------------------------------


def test_coerce_value() -> None:
    assert coerce_value("operating.cogs_ratio", 1) == 1.0
    assert coerce_value("economic_life.factor_scores", [3, 4]) == [3, 4]
    with pytest.raises(ValueError):
        coerce_value("economic_life.factor_scores", [3.5])
    with pytest.raises(ValueError):
        coerce_value("operating.cogs_ratio", "0.6")


def test_apply_accepted_proposals_to_engine_input() -> None:
    from tve_engine.io import read_document

    from .conftest_engine import EXAMPLE

    base = read_document(EXAMPLE)
    accepted = Proposal(
        id="p1",
        key="operating.cogs_ratio",
        value=0.55,
        rationale="검증됨",
        evidence=[],
        agent="t",
        status="accepted",
    )
    pending = Proposal(
        id="p2", key="operating.sga_ratio", value=0.9, rationale="미검토", evidence=[], agent="t"
    )
    merged = apply_proposals(base, [accepted, pending])
    assert merged["operating"]["cogs_ratio"] == 0.55
    assert merged["operating"]["sga_ratio"] == base["operating"]["sga_ratio"]
    assert evaluate(ValuationInput.model_validate(merged)).tech_value > 0


def test_agent_eval_with_fake_backend(tmp_path) -> None:  # type: ignore[no-untyped-def]
    import yaml

    from tve_core.agents.evaluate import run_agent_eval

    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "fs.xlsx").write_bytes(make_xlsx({"IS": INCOME_STATEMENT_ROWS}))
    (tmp_path / "cases.yaml").write_text(
        yaml.safe_dump(
            {
                "cases": [
                    {
                        "id": "c1",
                        "input": {"agent": "extraction", "documents": ["docs/fs.xlsx"]},
                        "expected": {"operating.cogs_ratio": 0.6, "operating.sga_ratio": 0.2},
                    }
                ]
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    fake = _backend()

    def propose_cogs(request: LlmRequest) -> LlmResponse:
        s = next(
            x
            for x in _last_tool_result(request)["suggestions"]
            if x["key"] == "operating.cogs_ratio"
        )
        return fake.tool(
            "propose_parameter",
            {
                "key": s["key"],
                "value": s["value"],
                "rationale": s["formula"],
                "citations": s["citations"],
            },
        )

    fake.push(fake.tool("extract_financials", {}), propose_cogs, "완료")
    report = run_agent_eval(_gateway(fake), tmp_path / "cases.yaml", label="fake")
    scores = report.results[0].scores
    assert (
        scores["key_recall"] == 0.5
        and scores["value_accuracy"] == 1.0
        and scores["tool_success"] == 1.0
    )
