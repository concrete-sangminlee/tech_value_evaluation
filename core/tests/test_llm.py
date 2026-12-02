from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from tve_core.audit import AuditLog
from tve_core.llm import (
    AnthropicBackend,
    BackendConfig,
    BackendUnavailableError,
    BudgetConfig,
    BudgetExceededError,
    FakeBackend,
    Gateway,
    GatewayConfig,
    LlmRequest,
    Message,
    OpenAICompatibleBackend,
    PolicyViolationError,
    RoutingConfig,
    TextPart,
    Tier,
    ToolCall,
    ToolResult,
    ToolSpec,
)
from tve_core.security import DataClass

CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"
MODELS = {Tier.LIGHT: "m-light", Tier.STANDARD: "m-std", Tier.HEAVY: "m-heavy"}


def _cfg(name: str, max_class: DataClass, kind: str = "fake", **kw: Any) -> BackendConfig:
    return BackendConfig(name=name, kind=kind, max_data_class=max_class, models=MODELS, **kw)  # type: ignore[arg-type]


def _gateway(*backends: FakeBackend, budgets: BudgetConfig | None = None) -> Gateway:
    config = GatewayConfig(
        backends=[b.config for b in backends],
        routing=RoutingConfig(preference=[b.name for b in backends]),
        budgets=budgets or BudgetConfig(),
    )
    return Gateway(config, backends={b.name: b for b in backends})


def _req(text: str = "질문", dc: DataClass = DataClass.C3, **kw: Any) -> LlmRequest:
    return LlmRequest(
        purpose=kw.pop("purpose", "analyze"),
        system="당신은 평가 보조자입니다.",
        system_data_class=DataClass.C1,
        messages=[Message.user(text, dc)],
        project_id=kw.pop("project_id", "prj_1"),
        step=kw.pop("step", "market_research"),
        **kw,
    )


# --- 데이터 등급 정책 ---------------------------------------------------------


def test_request_data_class_is_highest_part() -> None:
    req = LlmRequest(
        purpose="analyze",
        system="s",
        system_data_class=DataClass.C1,
        messages=[
            Message.user("공개 통계", DataClass.C1),
            Message(
                role="user",
                parts=[ToolResult(call_id="c1", content="재무", data_class=DataClass.C2)],
            ),
        ],
    )
    assert req.data_class == DataClass.C2
    # 등급을 지정하지 않은 텍스트는 C3
    assert (
        LlmRequest(
            purpose="x", messages=[Message(role="user", parts=[TextPart(text="?")])]
        ).data_class
        == DataClass.C3
    )


def test_c3_request_skips_backends_that_do_not_allow_it() -> None:
    public_only = FakeBackend(_cfg("public", DataClass.C1), ["X"])
    trusted = FakeBackend(_cfg("trusted", DataClass.C3), ["확인했습니다"])
    gw = _gateway(public_only, trusted)
    response = gw.complete(_req("의뢰기업 기술설명서 요약", DataClass.C3))
    assert response.backend == "trusted"
    assert public_only.requests == []  # 기밀 요청은 아예 전달되지 않음


def test_blocked_when_no_backend_allows_class() -> None:
    gw = _gateway(FakeBackend(_cfg("public", DataClass.C1), ["X"]))
    with pytest.raises(PolicyViolationError, match="C3"):
        gw.complete(_req(dc=DataClass.C3))
    blocked = [e for e in gw.audit.events if e.action == "llm.blocked"]
    assert len(blocked) == 1
    assert blocked[0].data["data_class"] == "C3"
    assert "의뢰기업" not in json.dumps(blocked[0].data, ensure_ascii=False)


def test_public_request_can_use_public_backend() -> None:
    gw = _gateway(FakeBackend(_cfg("public", DataClass.C1), ["공개 답변"]))
    assert gw.complete(_req("전고체 배터리 시장 규모", DataClass.C1)).text() == "공개 답변"


# --- 라우팅·모델 설정 ----------------------------------------------------------


@pytest.mark.parametrize(
    ("purpose", "model"),
    [("extract", "m-light"), ("analyze", "m-std"), ("draft", "m-heavy"), ("unknown", "m-std")],
)
def test_purpose_routes_to_tier(purpose: str, model: str) -> None:
    fake = FakeBackend(_cfg("b", DataClass.C3), ["ok"])
    assert _gateway(fake).complete(_req(purpose=purpose)).model == model


def test_model_ids_come_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    config = BackendConfig(
        name="b",
        kind="fake",
        max_data_class=DataClass.C3,
        models={Tier.STANDARD: "env:TEST_TVE_MODEL"},
    )
    fake = FakeBackend(config, ["ok", "ok"])
    gw = _gateway(fake)
    monkeypatch.delenv("TEST_TVE_MODEL", raising=False)
    with pytest.raises(PolicyViolationError, match="모델 미설정"):
        gw.complete(_req())
    monkeypatch.setenv("TEST_TVE_MODEL", "configured-model")
    assert gw.complete(_req()).model == "configured-model"


def test_falls_back_on_unavailable_backend() -> None:
    def down(_: LlmRequest) -> Any:
        raise BackendUnavailableError("primary: 연결 실패")

    primary = FakeBackend(_cfg("primary", DataClass.C3), [down])
    secondary = FakeBackend(_cfg("secondary", DataClass.C3), ["대체 응답"])
    gw = _gateway(primary, secondary)
    assert gw.complete(_req()).backend == "secondary"
    assert [e.action for e in gw.audit.events] == ["llm.unavailable", "llm.call"]


# --- 예산·기록 ------------------------------------------------------------------


def test_budget_blocks_when_exceeded() -> None:
    fake = FakeBackend(_cfg("b", DataClass.C3), ["ok"] * 5)
    gw = _gateway(fake, budgets=BudgetConfig(project_tokens=20_000))
    gw.complete(_req(max_tokens=1_000))
    with pytest.raises(BudgetExceededError, match="프로젝트 토큰 예산"):
        gw.complete(_req(max_tokens=30_000))
    step_gw = _gateway(
        FakeBackend(_cfg("b", DataClass.C3), ["ok"]),
        budgets=BudgetConfig(step_tokens={"market_research": 500}),
    )
    with pytest.raises(BudgetExceededError, match="market_research"):
        step_gw.complete(_req(max_tokens=1_000))


def test_call_record_has_hash_not_content() -> None:
    fake = FakeBackend(_cfg("b", DataClass.C3, price_per_mtok={Tier.STANDARD: (3.0, 15.0)}), ["답"])
    gw = _gateway(fake)
    gw.complete(_req("A사 비공개 매출 1,234억"))
    record = gw.calls[0]
    assert len(record.prompt_hash) == 64
    assert record.data_class == DataClass.C3
    assert record.cost_usd == pytest.approx((100 * 3.0 + 1 * 15.0) / 1e6)
    dumped = json.dumps([e.model_dump(mode="json") for e in gw.audit.events], ensure_ascii=False)
    assert "1,234억" not in dumped and "A사" not in dumped
    assert gw.usage_summary("prj_1")["calls"] == 1


def test_unknown_backend_in_routing_rejected() -> None:
    with pytest.raises(ValueError, match="정의되지 않은"):
        Gateway(GatewayConfig(backends=[], routing=RoutingConfig(preference=["ghost"])))


# --- 설정 파일 --------------------------------------------------------------------


@pytest.mark.parametrize("profile", ["s", "p", "a"])
def test_profile_examples_load(profile: str) -> None:
    config = GatewayConfig.load(CONFIG_DIR / f"llm.profile-{profile}.example.yaml")
    assert config.routing.preference
    for backend in config.backends:
        for value in backend.models.values():
            assert value.startswith("env:"), "모델 식별자는 저장소에 두지 않는다"


# --- Anthropic 어댑터 (가짜 클라이언트) -----------------------------------------


class _FakeAnthropicClient:
    def __init__(self, message: Any) -> None:
        self.calls: list[dict[str, Any]] = []
        self.streamed = False
        self._message = message
        self.messages = SimpleNamespace(create=self._create, stream=self._stream)

    def _create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return self._message

    def _stream(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        self.streamed = True
        outer = self

        class _Ctx:
            def __enter__(self) -> Any:
                return SimpleNamespace(get_final_message=lambda: outer._message)

            def __exit__(self, *a: Any) -> None:
                return None

        return _Ctx()


def _block(**kw: Any) -> Any:
    return SimpleNamespace(**kw, to_dict=lambda: dict(kw))


def test_anthropic_mapping_tools_and_raw_replay() -> None:
    message = SimpleNamespace(
        content=[
            _block(type="thinking", thinking="", signature="sig"),
            _block(type="text", text="검색하겠습니다."),
            _block(type="tool_use", id="toolu_1", name="search_documents", input={"query": "시장"}),
        ],
        stop_reason="tool_use",
        usage=SimpleNamespace(input_tokens=120, output_tokens=30),
        model="served-model",
    )
    client = _FakeAnthropicClient(message)
    backend = AnthropicBackend(_cfg("anthropic", DataClass.C3, kind="anthropic"), client=client)
    tool = ToolSpec(
        name="search_documents", description="문서 검색", input_schema={"type": "object"}
    )
    req = _req(tools=[tool], effort="high")
    response = backend.complete(req, "configured")

    sent = client.calls[0]
    assert sent["model"] == "configured"
    assert sent["system"] == "당신은 평가 보조자입니다."
    assert sent["tools"][0]["name"] == "search_documents"
    assert sent["output_config"] == {"effort": "high"}
    assert response.stop_reason == "tool_use"
    assert response.tool_calls()[0].arguments == {"query": "시장"}
    assert response.text() == "검색하겠습니다."
    assert response.usage.total == 150
    assert response.parts[0].data_class == DataClass.C3  # type: ignore[union-attr]

    # 다음 턴: 사고 블록을 포함한 원본을 그대로 재생하고, 도구 결과를 tool_result로 보낸다
    follow = req.model_copy(
        update={
            "messages": [
                *req.messages,
                response.as_message(),
                Message(role="user", parts=[ToolResult(call_id="toolu_1", content="결과")]),
            ]
        }
    )
    backend.complete(follow, "configured")
    replayed = client.calls[1]["messages"]
    assert replayed[1]["content"][0]["type"] == "thinking"
    assert replayed[2]["content"][0] == {
        "type": "tool_result",
        "tool_use_id": "toolu_1",
        "content": "결과",
        "is_error": False,
    }


def test_anthropic_streams_large_outputs_and_maps_errors() -> None:
    message = SimpleNamespace(
        content=[_block(type="text", text="긴 보고서")],
        stop_reason="max_tokens",
        usage=SimpleNamespace(input_tokens=1, output_tokens=2),
        model="m",
    )
    client = _FakeAnthropicClient(message)
    backend = AnthropicBackend(_cfg("anthropic", DataClass.C3, kind="anthropic"), client=client)
    assert backend.complete(_req(max_tokens=64_000), "m").stop_reason == "max_tokens"
    assert client.streamed

    class RateLimitError(Exception):
        pass

    def boom(**_: Any) -> Any:
        raise RateLimitError("429")

    client.messages = SimpleNamespace(create=boom, stream=boom)
    with pytest.raises(BackendUnavailableError):
        backend.complete(_req(), "m")


# --- OpenAI 호환 어댑터 -------------------------------------------------------------


def test_openai_compatible_tool_roundtrip() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        if len(seen) == 1:
            return httpx.Response(
                200,
                json={
                    "model": "local-model",
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "c1",
                                        "type": "function",
                                        "function": {
                                            "name": "lookup",
                                            "arguments": '{"q": "전해질"}',
                                        },
                                    }
                                ],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                },
            )
        return httpx.Response(
            200,
            json={
                "model": "local-model",
                "choices": [{"finish_reason": "stop", "message": {"content": "완료"}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 3},
            },
        )

    config = _cfg(
        "local", DataClass.C3, kind="openai_compatible", base_url="http://llm.internal/v1"
    )
    backend = OpenAICompatibleBackend(config, transport=httpx.MockTransport(handler))
    tool = ToolSpec(name="lookup", description="d", input_schema={"type": "object"})
    req = _req(tools=[tool])
    first = backend.complete(req, "local-model")
    assert first.stop_reason == "tool_use"
    assert first.tool_calls()[0] == ToolCall(id="c1", name="lookup", arguments={"q": "전해질"})
    assert seen[0]["messages"][0] == {"role": "system", "content": "당신은 평가 보조자입니다."}
    assert seen[0]["tools"][0]["function"]["name"] == "lookup"

    follow = req.model_copy(
        update={
            "messages": [
                *req.messages,
                first.as_message(),
                Message(role="user", parts=[ToolResult(call_id="c1", content="값")]),
            ]
        }
    )
    second = backend.complete(follow, "local-model")
    assert second.text() == "완료"
    assert seen[1]["messages"][2]["tool_calls"][0]["function"]["name"] == "lookup"
    assert seen[1]["messages"][3] == {"role": "tool", "tool_call_id": "c1", "content": "값"}


def test_openai_compatible_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    config = _cfg("local", DataClass.C3, kind="openai_compatible", base_url="http://x/v1")
    backend = OpenAICompatibleBackend(config, transport=httpx.MockTransport(handler))
    with pytest.raises(BackendUnavailableError, match="503"):
        backend.complete(_req(), "m")


def test_audit_log_type_is_shared() -> None:
    audit = AuditLog()
    gw = Gateway(
        GatewayConfig(backends=[_cfg("b", DataClass.C3)], routing=RoutingConfig(preference=["b"])),
        backends={"b": FakeBackend(_cfg("b", DataClass.C3), ["ok"])},
        audit=audit,
    )
    gw.complete(_req())
    assert audit.verify().ok and audit.events[0].action == "llm.call"
