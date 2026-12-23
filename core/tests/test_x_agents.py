"""에이전트·LLM·외부 연동 결함의 회귀 테스트 (ai-01~22 가운데 도구·LLM 쪽). 자료는 가상이다."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from tve_engine import ValuationInput
from tve_engine.io import read_document

from tve_core.agents.context import AgentContext
from tve_core.agents.proposals import (
    PARAMETERS,
    Proposal,
    apply_proposals,
    coerce_value,
)
from tve_core.agents.runtime import AgentRunner, AgentSpec
from tve_core.agents.specs import AGENTS
from tve_core.agents.tools import DOCUMENT_TOOLS, OUTPUT_TOOLS, Tool, ToolOutput
from tve_core.audit import AuditLog
from tve_core.auth import Role
from tve_core.confidential import ConfidentialQueryError
from tve_core.connectors.base import EgressPolicy
from tve_core.connectors.public_data import CONNECTOR_TOOLS, PUBLIC_DATA_HOSTS
from tve_core.connectors.web import WebFetch
from tve_core.documents import ingest
from tve_core.livecheck import check_llm
from tve_core.llm import (
    AnthropicBackend,
    BackendConfig,
    BudgetConfig,
    BudgetExceededError,
    FakeBackend,
    Gateway,
    GatewayConfig,
    LlmRequest,
    LlmResponse,
    Message,
    OpenAICompatibleBackend,
    RoutingConfig,
    TextPart,
    Tier,
    ToolResult,
    Usage,
)
from tve_core.security import DataClass
from tve_core.service import ProjectService, Settings

from .builders import INCOME_STATEMENT_ROWS, make_xlsx
from .conftest_engine import EXAMPLE
from .test_workbench import BLOB_KEY, PASSWORD, _database_url

MODELS = {Tier.LIGHT: "l", Tier.STANDARD: "s", Tier.HEAVY: "h"}
TOOLS = DOCUMENT_TOOLS + OUTPUT_TOOLS


def _fake(*script: Any, name: str = "fake") -> FakeBackend:
    cfg = BackendConfig(name=name, kind="fake", max_data_class=DataClass.C3, models=MODELS)
    return FakeBackend(cfg, script)


def _gateway(*backends: Any, **kwargs: Any) -> Gateway:
    config = GatewayConfig(
        backends=[b.config for b in backends],
        routing=RoutingConfig(preference=[b.name for b in backends]),
        budgets=kwargs.pop("budgets", BudgetConfig()),
    )
    return Gateway(config, backends={b.name: b for b in backends}, **kwargs)


def _ctx(**kwargs: Any) -> AgentContext:
    doc = ingest(make_xlsx({"손익계산서": INCOME_STATEMENT_ROWS}), "재무제표.xlsx")
    return AgentContext.create("prj_test", [doc], **kwargs)


def _tool(name: str) -> Tool:
    return next(t for t in [*TOOLS, *CONNECTOR_TOOLS] if t.name == name)


def _propose(ctx: AgentContext, key: str, value: Any, **extra: Any) -> dict[str, Any]:
    doc = next(iter(ctx.documents.values()))
    row = next(b.text for b in doc.blocks if "매출액" in b.text)
    out = _tool("propose_parameter").invoke(
        {
            "key": key,
            "value": value,
            "rationale": "가상 근거에 따른 값",
            "citations": [{"document_id": doc.id, "quote": row}],
            **extra,
        },
        ctx,
    )
    result: dict[str, Any] = json.loads(out.content)
    assert out.is_error == ("error" in result)
    return result


def _spec(*tools: str) -> AgentSpec:
    return AgentSpec(
        name="extraction",
        label="자료 추출",
        step="extraction",
        purpose="extract",
        system_prompt="테스트",
        tools=list(tools),
        max_turns=6,
    )


# --- ai-01·16·17: 제안 값 검사 ---------------------------------------------------


@pytest.mark.parametrize("key", [k for k, (kind, _) in PARAMETERS.items() if kind == "int_list"])
def test_integer_scores_are_accepted_through_the_tool(key: str) -> None:
    ctx = _ctx()
    assert "proposal_id" in _propose(ctx, key, [3, 4, 5])
    value = ctx.proposals[0].value
    assert value == [3, 4, 5] and isinstance(value, list)
    assert all(type(v) is int for v in value)
    assert "정수 목록이어야 합니다" in _propose(ctx, key, [3.5, 4])["error"]


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("operating.sga_ratio", float("nan")),
        ("operating.sga_ratio", float("inf")),
        ("discount_rate.buildup.beta", float("nan")),
        ("revenue.growth_rates", [0.1, float("nan")]),
        ("economic_life.factor_scores", [3, float("inf")]),
        ("operating.sga_ratio", True),
        ("economic_life.factor_scores", [3, True]),
        ("revenue.growth_rates", [0.1, False]),
    ],
)
def test_nan_and_booleans_are_not_proposed(key: str, value: Any) -> None:
    ctx = _ctx()
    assert "쓸 수 없습니다" in _propose(ctx, key, value)["error"]
    assert ctx.proposals == []


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("operating.cogs_ratio", 60.0),
        ("discount_rate.buildup.risk_free_rate", 2.9),
        ("discount_rate.buildup.size_premium", 0.5),
        ("revenue.market_share", [0.1, 3.0]),
        ("royalty.base_rate.industry.median", 5.0),
        ("operating.nwc_ratio", -0.1),
    ],
)
def test_percent_values_are_sent_back(key: str, value: Any) -> None:
    ctx = _ctx()
    assert "60%는 0.6으로" in _propose(ctx, key, value)["error"]
    assert ctx.proposals == []


def test_real_but_unusual_ratios_are_kept() -> None:
    ctx = _ctx()
    assert _propose(ctx, "operating.cogs_ratio", 1.4)["warnings"] == []
    # 초기 기업의 급성장은 실제로 있으므로 받되, 다시 확인하도록 알린다
    result = _propose(ctx, "revenue.growth_rates", [2.0, 0.5])
    assert "200%" in result["warnings"][0] and "3%는 0.03으로" in result["warnings"][0]
    assert ctx.proposals[-1].value == [2.0, 0.5]
    assert "-100%" in _propose(ctx, "revenue.growth_rates", [-5.0])["error"]


def test_ratio_limits_only_refuse_what_the_engine_refuses() -> None:
    """비율 상한은 엔진 입력이 거부하는 값과 같아야 한다."""
    from tve_core.agents.proposals import RATIO_MAX

    base = read_document(EXAMPLE)
    base["revenue"] |= {"market_size": [100.0], "market_share": [0.1]}
    base["contribution"]["industry_factor"] = {"value": 0.5}

    def errors(key: str, number: float) -> str:
        value: Any = [number] if PARAMETERS[key][0] == "number_list" else number
        p = Proposal(id="p", key=key, value=value, rationale="x", evidence=[], agent="a")
        p.status = "accepted"
        try:
            ValuationInput.model_validate(apply_proposals(base, [p]))
        except ValueError as exc:
            return str(exc)
        return ""

    checked = 0
    for key, upper in RATIO_MAX.items():
        if key.startswith("royalty."):
            continue  # 예시 입력에 로열티공제법이 없다
        assert coerce_value(key, [upper] if key == "revenue.market_share" else upper)
        assert errors(key, upper) == "", key
        assert errors(key, upper + 1e-9) != "", key
        checked += 1
    assert checked == 15


# --- ai-02: 평가 조건과 금액 단위 -------------------------------------------------


def test_project_facts_lead_the_first_message() -> None:
    facts = "금액 단위: 천원\n평가기준일: 2025-12-31\n평가 목적: IP 담보"
    fake = _fake("끝", "끝")
    runner = AgentRunner(_gateway(fake), TOOLS)
    runner.run(_spec("list_documents"), _ctx(project_facts=facts), "과제 문장")
    part = fake.requests[0].messages[0].parts[0]
    assert isinstance(part, TextPart)
    assert part.text == f"[평가 조건]\n{facts}\n\n[과제]\n과제 문장"
    assert fake.requests[0].data_class == DataClass.C3
    runner.run(_spec("list_documents"), _ctx(), "과제 문장")
    assert fake.requests[1].messages[0].parts[0].text == "과제 문장"  # type: ignore[union-attr]


def test_extracted_revenue_uses_the_project_unit() -> None:
    ctx = _ctx(currency_unit="천원")
    out = json.loads(_tool("extract_financials").invoke({}, ctx).content)
    s = next(x for x in out["suggestions"] if x["key"] == "revenue.base_year_revenue")
    assert (s["value"], s["unit"]) == (1_500_000, "천원")
    assert "unit" not in out  # 원문 단위를 제안값의 단위로 잘못 읽지 않게 이름을 나눴다
    # 모델이 다른 단위를 골라도 제안은 프로젝트 단위로 저장된다
    out = json.loads(_tool("extract_financials").invoke({"target_unit": "백만원"}, ctx).content)
    s = next(x for x in out["suggestions"] if x["key"] == "revenue.base_year_revenue")
    assert (s["value"], s["unit"]) == (1500, "백만원")
    _propose(ctx, s["key"], s["value"], unit=s["unit"])
    p = ctx.proposals[0]
    assert (p.value, p.unit) == (1_500_000, "천원")
    assert "1500.0 백만원 → 1500000.0 천원" in p.rationale


def test_money_without_a_known_unit_is_refused() -> None:
    ctx = _ctx(currency_unit="백만원")
    for unit in (None, "", "USD", "비율"):
        error = _propose(ctx, "revenue.market_size", [1250.0], unit=unit)["error"]
        assert "원, 천원, 백만원, 억원 중 하나" in error and "금액 단위는 백만원" in error
    assert ctx.proposals == []
    _propose(ctx, "revenue.market_size", [1250.0, 1300.0], unit="억 원")
    assert ctx.proposals[0].value == [125_000.0, 130_000.0]
    _propose(ctx, "revenue.values", [10.0], unit="백만원")
    assert ctx.proposals[1].value == [10.0] and "환산" not in ctx.proposals[1].rationale
    assert "proposal_id" in _propose(ctx, "operating.cogs_ratio", 0.6)  # 비율은 단위가 필요 없다


# --- 추가 2: IPC만 제안해 입력이 불완전해지는 문제 ---------------------------------


def test_ipc_is_proposed_only_with_tct_quartiles() -> None:
    ctx = _ctx()
    assert "record_finding" in _propose(ctx, "economic_life.tct.ipc", "H01M")["error"]
    for name, value in (("q1", 5), ("median", 8), ("q3", 12)):
        _propose(ctx, f"economic_life.tct.{name}", value)
    assert "proposal_id" in _propose(ctx, "economic_life.tct.ipc", "H01M")
    prompt = AGENTS["patent"].system_prompt
    assert "대표 IPC를 economic_life.tct.ipc로 제안한다" not in prompt
    assert '대표 IPC는 record_finding(topic="tech.overview")' in prompt


# --- ai-07: 일시적 오류의 대체 백엔드 ----------------------------------------------


def _request(**kwargs: Any) -> LlmRequest:
    return LlmRequest(purpose="analyze", messages=[Message.user("가상 질문")], **kwargs)


def _anthropic_raising(exc: Exception) -> AnthropicBackend:
    def create(**_: Any) -> Any:
        raise exc

    cfg = BackendConfig(name="cloud", kind="anthropic", max_data_class=DataClass.C3, models=MODELS)
    return AnthropicBackend(cfg, client=SimpleNamespace(messages=SimpleNamespace(create=create)))


@pytest.mark.parametrize("status", [408, 409, 429, 500, 502, 503, 504, 529])
def test_transient_status_falls_back(status: int) -> None:
    class ServiceUnavailableError(Exception):
        status_code = status

    gw = _gateway(_anthropic_raising(ServiceUnavailableError()), _fake("대체 응답", name="local"))
    assert gw.complete(_request()).backend == "local"
    assert [e.action for e in gw.audit.events] == ["llm.unavailable", "llm.call"]


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_request_errors_do_not_fall_back(status: int) -> None:
    class BadRequestError(Exception):
        status_code = status

    gw = _gateway(_anthropic_raising(BadRequestError()), _fake("대체 응답", name="local"))
    with pytest.raises(BadRequestError):
        gw.complete(_request())


# --- ai-12·13: 기밀어 검사와 주소의 질의 -------------------------------------------


def _web_ctx(monkeypatch: pytest.MonkeyPatch, sent: list[str], body: str = "[]") -> AgentContext:
    monkeypatch.setenv("TVE_KOSIS_API_KEY", "KEY123")
    monkeypatch.setenv("TVE_ECOS_API_KEY", "KEY123")

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        return httpx.Response(200, text=body)

    ctx = _ctx(
        policy=EgressPolicy(allowed_hosts=PUBLIC_DATA_HOSTS),
        transport=httpx.MockTransport(handler),
    )
    ctx.terms.add("한빛소재", "AL", "js")
    return ctx


@pytest.mark.parametrize(
    "url",
    [
        "https://kosis.kr/search/한빛소재",
        "https://kosis.kr/search/%ED%95%9C%EB%B9%9B%EC%86%8C%EC%9E%AC",
        "https://kosis.kr/search/%25ED%2595%259C%25EB%25B9%259B%25EC%2586%258C%25EC%259E%25AC",
        "https://kosis.kr/search?q=%ED%95%9C%EB%B9%9B+%EC%86%8C%EC%9E%AC",
        "https://kosis.kr/search?q=%C7%D1%BA%FB%BC%D2%C0%E7",  # EUC-KR
        "https://kosis.kr/search#%ED%95%9C%EB%B9%9B%EC%86%8C%EC%9E%AC",
        "https://%ED%95%9C%EB%B9%9B%EC%86%8C%EC%9E%AC@kosis.kr/search",
    ],
)
def test_encoded_confidential_terms_are_blocked(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    sent: list[str] = []
    out = WebFetch().invoke({"url": url}, _web_ctx(monkeypatch, sent))
    assert out.is_error and "기밀어" in json.loads(out.content)["error"]
    assert sent == []


@pytest.mark.parametrize(
    "field", ["org_id", "tbl_id", "itm_id", "obj_l1", "obj_l2", "start", "end"]
)
def test_statistics_parameters_are_checked(monkeypatch: pytest.MonkeyPatch, field: str) -> None:
    sent: list[str] = []
    ctx = _web_ctx(monkeypatch, sent)
    args = {"org_id": "101", "tbl_id": "DT_1", "start": "2024", "end": "2025"}
    out = _tool("statistics_data").invoke({**args, field: "한빛 소재"}, ctx)
    assert "기밀어" in json.loads(out.content)["error"] and sent == []
    # 짧은 기밀어(AL, js)가 도구의 고정값(ALL, json)에 걸려 조회를 막지 않는다
    assert not _tool("statistics_data").invoke(args, ctx).is_error and len(sent) == 1


def test_web_fetch_sends_the_query_it_cites(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []
    ctx = _web_ctx(monkeypatch, sent, "<p>가상 통계표 본문</p>")
    url = "https://kosis.kr/statHtml/statHtml.do?orgId=101&tblId=DT_1"
    doc_id = json.loads(WebFetch().invoke({"url": url}, ctx).content)["document_id"]
    assert sent == [url] and ctx.web_pages[doc_id][0] == url
    # 주소의 질의와 따로 준 값을 함께 보낸다
    ctx.egress.get("web", url, {"page": 2})
    assert dict(httpx.URL(sent[1]).params) == {"orgId": "101", "tblId": "DT_1", "page": "2"}
    with pytest.raises(ConfidentialQueryError):
        ctx.egress.get(
            "web", url, {"q": "%ED%95%9C%EB%B9%9B%EC%86%8C%EC%9E%AC"}, query_params=["q"]
        )


# --- ai-14: 빈 응답과 예상 밖 도구 오류 --------------------------------------------

_KIPRIS_OK = "<header><successYN>Y</successYN></header>"


@pytest.mark.parametrize(
    "body",
    [
        "<body/>",
        "<body><item/></body>",
        "<body><items/></body>",
        "<body><item><biblioSummaryInfoArray/><ipcInfoArray/></item></body>",
        "<body><item><biblioSummaryInfoArray><biblioSummaryInfo/></biblioSummaryInfoArray>"
        "</item></body>",
    ],
)
def test_empty_kipris_answers_are_tool_errors(monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    monkeypatch.setenv("TVE_KIPRIS_ACCESS_KEY", "KEY123")
    ctx = _web_ctx(monkeypatch, [], f"<response>{_KIPRIS_OK}{body}</response>")
    number = {"application_number": "10-2020-0000001"}
    assert _tool("patent_lookup").invoke(number, ctx).is_error
    assert ctx.evidence == {}  # 내용 없는 근거를 남기지 않는다
    assert json.loads(_tool("patent_claims").invoke(number, ctx).content)["count"] == 0


@pytest.mark.parametrize("body", ['["x", null]', '{"StatisticSearch": null}', '{"RESULT": "x"}'])
def test_unexpected_json_shapes_do_not_raise(monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    monkeypatch.setenv("TVE_DART_API_KEY", "KEY123")
    ctx = _web_ctx(monkeypatch, [], body)
    period = {"start": "2024", "end": "2025"}
    _tool("statistics_data").invoke({"org_id": "101", "tbl_id": "DT_1", **period}, ctx)
    assert _tool("interest_rates").invoke({**period, "cycle": "A"}, ctx).is_error
    assert (
        _tool("disclosure_financials").invoke({"corp_code": "00000000", "year": 2025}, ctx).is_error
    )


class _BrokenTool(Tool):
    name = "list_documents"
    description = "고장 난 도구"
    Args = DOCUMENT_TOOLS[0].Args

    def run(self, args: Any, ctx: AgentContext) -> ToolOutput:
        raise AttributeError("비공개 매출 1,234억")


def test_unexpected_tool_exception_goes_back_to_the_model(
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = _fake()
    fake.push(fake.tool("list_documents", {}), "끝")
    with caplog.at_level(logging.ERROR, logger="tve.agents"):
        run = AgentRunner(_gateway(fake), [_BrokenTool()]).run(_spec("list_documents"), _ctx(), "x")
    assert run.stop_reason == "end_turn" and [c.ok for c in run.tool_calls] == [False]
    part = fake.requests[1].messages[-1].parts[0]
    assert isinstance(part, ToolResult) and part.is_error
    assert "예상하지 못한 오류" in part.content and "1,234억" not in part.content
    assert "AttributeError" in caplog.text and "1,234억" not in caplog.text


# --- ai-15: 로컬 서버의 여러 응답 형식 ---------------------------------------------


def _local(respond: Callable[[httpx.Request], httpx.Response]) -> OpenAICompatibleBackend:
    cfg = BackendConfig(
        name="local",
        kind="openai_compatible",
        max_data_class=DataClass.C3,
        models=MODELS,
        base_url="http://llm.internal/v1",
    )
    return OpenAICompatibleBackend(cfg, transport=httpx.MockTransport(respond))


def _local_message(message: Any) -> LlmResponse:
    body = {"choices": [{"message": message}], "usage": {"prompt_tokens": None}}
    return _local(lambda _: httpx.Response(200, json=body)).complete(_request(), "m")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"k": 3}', {"k": 3}),
        ({"k": 3}, {"k": 3}),
        (json.dumps('{"k": 3}'), {"k": 3}),
        (None, {}),
        ("null", {}),
        ("", {}),
        ("[1]", {"_invalid_json": "[1]"}),
        ([1], {"_invalid_json": [1]}),
        ('{"k": ', {"_invalid_json": '{"k": '}),
    ],
)
def test_local_tool_argument_shapes(raw: Any, expected: dict[str, Any]) -> None:
    call = {"id": "c1", "function": {"name": "search_documents", "arguments": raw}}
    response = _local_message({"content": None, "tool_calls": [call]})
    assert response.tool_calls()[0].arguments == expected


def test_local_missing_ids_and_list_content() -> None:
    call = {"id": None, "function": {"name": "list_documents", "arguments": "{}"}}
    content = [{"type": "text", "text": "가상 "}, "답변", {"type": "image"}]
    first = _local_message({"content": content, "tool_calls": [call, call]})
    second = _local_message({"tool_calls": [{"function": None}]})
    assert first.text() == "가상 답변"
    ids = [c.id for r in (first, second) for c in r.tool_calls()]
    assert all(ids) and len(set(ids)) == 3


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"error": {"message": "비공개 내용"}}),
        httpx.Response(200, json={"choices": []}),
        httpx.Response(200, json=["x"]),
        httpx.Response(200, text="<html>가상 오류</html>"),
    ],
)
def test_local_error_bodies_fall_back(response: httpx.Response) -> None:
    gw = _gateway(_local(lambda _: response), _fake("대체 응답", name="second"))
    assert gw.complete(_request()).backend == "second"
    assert gw.audit.events[0].action == "llm.unavailable"
    assert "비공개" not in str(gw.audit.events[0].data)


def test_unreadable_arguments_are_an_explicit_error() -> None:
    fake = _fake()
    # 인자가 모두 선택인 도구도 인자를 읽지 못했으면 실행하지 않는다
    fake.push(fake.tool("list_documents", {"_invalid_json": "{"}), "끝")
    run = AgentRunner(_gateway(fake), TOOLS).run(_spec("list_documents"), _ctx(), "x")
    assert "올바른 JSON 객체가 아닙니다" in (run.tool_calls[0].error or "")


# --- ai-21: 재시작·프로세스를 넘는 토큰 예산 ----------------------------------------


def _service(tmp_path: Path, url: str, **budget: Any) -> ProjectService:
    fake = _fake()
    fake.push(*[fake.text("끝").model_copy(update={"usage": Usage(input_tokens=4000)})] * 3)
    settings = Settings(
        database_url=url,
        blob_dir=str(tmp_path / "blobs"),
        secret_key="test-secret",
        profile="A",
        mfa_required_roles=[],
        force_password_change=False,
        blob_key=BLOB_KEY,
    )
    return ProjectService(settings, gateway=_gateway(fake, budgets=BudgetConfig(**budget)))


@pytest.mark.parametrize(
    ("budget", "match"),
    [
        ({"project_tokens": 12_000}, "프로젝트 토큰 예산 초과: 사용 8,000"),
        ({"step_tokens": {"extraction": 12_000}}, "'extraction' 단계 토큰 예산 초과: 사용 8,000"),
    ],
)
def test_budget_counts_stored_usage(tmp_path: Path, budget: dict[str, Any], match: str) -> None:
    """웹과 워커가 나뉘거나 다시 시작해도 감사 기록에 남은 사용량부터 센다."""
    url = _database_url(tmp_path)
    web, worker = (_service(tmp_path, url, **budget) for _ in range(2))
    web.create_user("ev", "가상", PASSWORD, [Role.EVALUATOR])
    request = _request(project_id="p1", step="extraction", max_tokens=1000)
    for svc in (web, worker):
        assert svc.gateway is not None
        svc.gateway.complete(request)
    assert web.gateway is not None
    with pytest.raises(BudgetExceededError, match=match):
        web.gateway.complete(request.model_copy(update={"max_tokens": 5000}))
    web.gateway.complete(request.model_copy(update={"project_id": "p2"}))  # 다른 평가는 따로 센다


def test_gateway_takes_used_tokens() -> None:
    limit = BudgetConfig(project_tokens=9_000)
    gw = _gateway(_fake("끝"), budgets=limit, used_tokens=lambda _: {"a": 5000, "b": 3000})
    with pytest.raises(BudgetExceededError, match="사용 8,000"):
        gw.complete(_request(project_id="p1", max_tokens=1000))
    # 저장된 값이 늦게 반영돼도 이 프로세스가 쓴 양은 센다
    used = LlmResponse(
        parts=[], stop_reason="end_turn", usage=Usage(input_tokens=8500), backend="f", model="f"
    )
    gw = _gateway(_fake(used), budgets=limit, audit=AuditLog(), used_tokens=lambda _: {})
    gw.complete(_request(project_id="p1", max_tokens=100))
    with pytest.raises(BudgetExceededError, match="사용 8,500"):
        gw.complete(_request(project_id="p1", max_tokens=1000))


# --- ai-22: 실사용 점검 ----------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "stop", "status"),
    [
        ("확인", "end_turn", "ok"),
        ("확인", "max_tokens", "ok"),
        ("", "end_turn", "fail"),
        ("", "max_tokens", "fail"),
        ("", "refusal", "fail"),
        ("답할 수 없습니다", "refusal", "fail"),
    ],
)
def test_live_check_needs_an_answer(text: str, stop: Any, status: str) -> None:
    fake = _fake()
    fake.push(fake.text(text).model_copy(update={"stop_reason": stop}))
    config = GatewayConfig(backends=[fake.config], routing=RoutingConfig(preference=["fake"]))
    result = check_llm(config, {"fake": fake})[0]
    assert result.status == status
    assert (stop in result.detail) == (stop != "end_turn" or status == "fail")
    assert fake.requests[0].max_tokens >= 1000
