"""LLM 백엔드 어댑터.

- ``AnthropicBackend``: Anthropic API 또는 AWS Bedrock (Anthropic SDK, 선택 설치)
- ``OpenAICompatibleBackend``: 폐쇄망 로컬 추론 서버 (vLLM 등 OpenAI 호환 API)
- ``FakeBackend``: 스크립트 응답. 테스트·오프라인 시연용

모델 식별자는 코드에 두지 않는다. 설정(BackendConfig.models)으로만 받는다.
"""

from __future__ import annotations

import json
import os
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable
from itertools import count
from typing import Any, Literal

from pydantic import BaseModel, Field

from ..security import DataClass
from .types import (
    LlmRequest,
    LlmResponse,
    Message,
    Part,
    StopReason,
    TextPart,
    Tier,
    ToolCall,
    ToolResult,
    Usage,
)

BackendKind = Literal["anthropic", "bedrock", "openai_compatible", "fake"]


class BackendConfig(BaseModel):
    name: str
    kind: BackendKind
    max_data_class: DataClass = Field(description="이 백엔드로 보낼 수 있는 최고 데이터 등급")
    region: str | None = Field(default=None, description="처리 위치 설명 (예: 서울 리전 내)")
    retention: str | None = Field(default=None, description="데이터 보존 조건 설명")
    models: dict[Tier, str] = Field(
        default_factory=dict, description="등급별 모델 식별자. 'env:변수명'으로 환경 변수 참조"
    )
    api_key_env: str | None = None
    base_url: str | None = None
    aws_region: str | None = None
    timeout_s: float = 600.0
    price_per_mtok: dict[Tier, tuple[float, float]] = Field(
        default_factory=dict, description="등급별 (입력, 출력) 100만 토큰당 비용 (USD)"
    )

    def model_for(self, tier: Tier) -> str | None:
        return resolve_env(self.models.get(tier))


def resolve_env(value: str | None) -> str | None:
    """'env:변수명'이면 환경 변수 값을, 아니면 그대로 돌려준다. 값이 없으면 None."""
    if value is None:
        return None
    if value.startswith("env:"):
        return os.environ.get(value[4:]) or None
    return value


class BackendUnavailableError(RuntimeError):
    """연결 실패·과부하 등 일시적 오류. 게이트웨이는 다음 허용 백엔드로 넘어간다."""


class Backend(ABC):
    def __init__(self, config: BackendConfig) -> None:
        self.config = config

    @property
    def name(self) -> str:
        return self.config.name

    @abstractmethod
    def complete(self, request: LlmRequest, model: str) -> LlmResponse: ...


# ---------------------------------------------------------------------------
# 가짜 백엔드
# ---------------------------------------------------------------------------

Responder = Callable[[LlmRequest], LlmResponse]


class FakeBackend(Backend):
    """미리 정한 응답을 순서대로 돌려준다. 받은 요청은 ``requests``에 남는다."""

    def __init__(
        self,
        config: BackendConfig,
        script: Iterable[LlmResponse | str | Responder] = (),
    ) -> None:
        super().__init__(config)
        self._script = list(script)
        self.requests: list[LlmRequest] = []
        self._ids = count(1)

    def push(self, *items: LlmResponse | str | Responder) -> None:
        self._script.extend(items)

    def complete(self, request: LlmRequest, model: str) -> LlmResponse:
        self.requests.append(request)
        if not self._script:
            raise AssertionError(f"가짜 백엔드 '{self.name}'의 스크립트가 비었습니다")
        item = self._script.pop(0)
        if callable(item) and not isinstance(item, LlmResponse):
            response = item(request)
        elif isinstance(item, str):
            response = self.text(item)
        else:
            response = item
        return response.model_copy(update={"backend": self.name, "model": model})

    def text(self, text: str) -> LlmResponse:
        return LlmResponse(
            parts=[TextPart(text=text)],
            stop_reason="end_turn",
            usage=Usage(input_tokens=100, output_tokens=max(1, len(text) // 2)),
            backend=self.name,
            model="fake",
        )

    def tool(self, name: str, arguments: dict[str, Any], text: str = "") -> LlmResponse:
        parts: list[Part] = [TextPart(text=text)] if text else []
        parts.append(ToolCall(id=f"call_{next(self._ids)}", name=name, arguments=arguments))
        return LlmResponse(
            parts=parts,
            stop_reason="tool_use",
            usage=Usage(input_tokens=100, output_tokens=50),
            backend=self.name,
            model="fake",
        )


# ---------------------------------------------------------------------------
# Anthropic (API·Bedrock)
# ---------------------------------------------------------------------------

_ANTHROPIC_STOP: dict[str, StopReason] = {
    "end_turn": "end_turn",
    "stop_sequence": "end_turn",
    "tool_use": "tool_use",
    "max_tokens": "max_tokens",
    "refusal": "refusal",
    "pause_turn": "pause_turn",
}
_TRANSIENT_ERRORS = {
    "APIConnectionError",
    "APITimeoutError",
    "RateLimitError",
    "InternalServerError",
    "OverloadedError",
}
STREAM_THRESHOLD = 16_000


class AnthropicBackend(Backend):
    def __init__(self, config: BackendConfig, client: Any | None = None) -> None:
        super().__init__(config)
        self._client = client

    @property
    def client(self) -> Any:
        if self._client is None:
            import anthropic

            if self.config.kind == "bedrock":
                self._client = anthropic.AnthropicBedrockMantle(aws_region=self.config.aws_region)
            else:
                key = os.environ.get(self.config.api_key_env) if self.config.api_key_env else None
                self._client = (
                    anthropic.Anthropic(api_key=key, timeout=self.config.timeout_s)
                    if key
                    else anthropic.Anthropic(timeout=self.config.timeout_s)
                )
        return self._client

    def complete(self, request: LlmRequest, model: str) -> LlmResponse:
        params: dict[str, Any] = {
            "model": model,
            "max_tokens": request.max_tokens,
            "messages": [self._message(m) for m in request.messages],
        }
        if request.system:
            params["system"] = request.system
        if request.tools:
            params["tools"] = [
                {"name": t.name, "description": t.description, "input_schema": t.input_schema}
                for t in request.tools
            ]
        if request.effort:
            params["output_config"] = {"effort": request.effort}
        try:
            if request.max_tokens > STREAM_THRESHOLD:
                with self.client.messages.stream(**params) as stream:
                    message = stream.get_final_message()
            else:
                message = self.client.messages.create(**params)
        except Exception as exc:
            if type(exc).__name__ in _TRANSIENT_ERRORS:
                raise BackendUnavailableError(f"{self.name}: {type(exc).__name__}") from exc
            raise
        return self._response(message, request)

    def _message(self, m: Message) -> dict[str, Any]:
        if m.role == "assistant" and m.raw is not None and m.raw_backend == self.name:
            return {"role": "assistant", "content": m.raw}
        content: list[dict[str, Any]] = []
        for p in m.parts:
            if isinstance(p, TextPart):
                if p.text:
                    content.append({"type": "text", "text": p.text})
            elif isinstance(p, ToolCall):
                content.append(
                    {"type": "tool_use", "id": p.id, "name": p.name, "input": p.arguments}
                )
            else:
                content.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": p.call_id,
                        "content": p.content,
                        "is_error": p.is_error,
                    }
                )
        return {"role": m.role, "content": content}

    def _response(self, message: Any, request: LlmRequest) -> LlmResponse:
        parts: list[Part] = []
        raw: list[dict[str, Any]] = []
        for block in message.content:
            raw.append(_block_dict(block))
            if block.type == "text":
                parts.append(TextPart(text=block.text, data_class=request.data_class))
            elif block.type == "tool_use":
                parts.append(ToolCall(id=block.id, name=block.name, arguments=dict(block.input)))
        usage = getattr(message, "usage", None)
        return LlmResponse(
            parts=parts,
            stop_reason=_ANTHROPIC_STOP.get(str(message.stop_reason), "other"),
            usage=Usage(
                input_tokens=int(getattr(usage, "input_tokens", 0) or 0),
                output_tokens=int(getattr(usage, "output_tokens", 0) or 0),
            ),
            backend=self.name,
            model=str(getattr(message, "model", "")),
            raw=raw,
        )


def _block_dict(block: Any) -> dict[str, Any]:
    for attr in ("to_dict", "model_dump"):
        fn = getattr(block, attr, None)
        if callable(fn):
            result = fn()
            if isinstance(result, dict):
                return result
    return dict(vars(block))


# ---------------------------------------------------------------------------
# OpenAI 호환 (로컬 추론 서버)
# ---------------------------------------------------------------------------

_OPENAI_STOP: dict[str, StopReason] = {
    "stop": "end_turn",
    "tool_calls": "tool_use",
    "length": "max_tokens",
    "content_filter": "refusal",
}


class OpenAICompatibleBackend(Backend):
    """폐쇄망 로컬 모델 서버용. ``/chat/completions`` 형식을 쓴다."""

    def __init__(self, config: BackendConfig, transport: Any | None = None) -> None:
        super().__init__(config)
        if not config.base_url:
            raise ValueError(f"백엔드 '{config.name}': base_url이 필요합니다")
        self._transport = transport

    def complete(self, request: LlmRequest, model: str) -> LlmResponse:
        import httpx

        payload: dict[str, Any] = {
            "model": model,
            "max_tokens": request.max_tokens,
            "messages": self._messages(request),
        }
        if request.tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.input_schema,
                    },
                }
                for t in request.tools
            ]
        headers = {}
        if self.config.api_key_env and (key := os.environ.get(self.config.api_key_env)):
            headers["Authorization"] = f"Bearer {key}"
        base_url = resolve_env(self.config.base_url)
        if not base_url:
            raise BackendUnavailableError(f"{self.name}: base_url이 설정되지 않았습니다")
        url = f"{base_url.rstrip('/')}/chat/completions"
        try:
            with httpx.Client(transport=self._transport, timeout=self.config.timeout_s) as http:
                resp = http.post(url, json=payload, headers=headers)
        except httpx.TransportError as exc:
            raise BackendUnavailableError(f"{self.name}: {exc}") from exc
        if resp.status_code in (429, 500, 502, 503, 504):
            raise BackendUnavailableError(f"{self.name}: HTTP {resp.status_code}")
        resp.raise_for_status()
        return self._response(resp.json(), request)

    def _messages(self, request: LlmRequest) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if request.system:
            out.append({"role": "system", "content": request.system})
        for m in request.messages:
            texts = [p.text for p in m.parts if isinstance(p, TextPart) and p.text]
            calls = [p for p in m.parts if isinstance(p, ToolCall)]
            results = [p for p in m.parts if isinstance(p, ToolResult)]
            if m.role == "assistant":
                entry: dict[str, Any] = {"role": "assistant", "content": "\n".join(texts) or None}
                if calls:
                    entry["tool_calls"] = [
                        {
                            "id": c.id,
                            "type": "function",
                            "function": {
                                "name": c.name,
                                "arguments": json.dumps(c.arguments, ensure_ascii=False),
                            },
                        }
                        for c in calls
                    ]
                out.append(entry)
            else:
                out.extend(
                    {"role": "tool", "tool_call_id": r.call_id, "content": r.content}
                    for r in results
                )
                if texts:
                    out.append({"role": "user", "content": "\n".join(texts)})
        return out

    def _response(self, data: dict[str, Any], request: LlmRequest) -> LlmResponse:
        choice = data["choices"][0]
        message = choice.get("message", {})
        parts: list[Part] = []
        if message.get("content"):
            parts.append(TextPart(text=message["content"], data_class=request.data_class))
        for call in message.get("tool_calls") or []:
            fn = call.get("function", {})
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {"_invalid_json": fn.get("arguments")}
            parts.append(ToolCall(id=call.get("id", ""), name=fn.get("name", ""), arguments=args))
        usage = data.get("usage") or {}
        return LlmResponse(
            parts=parts,
            stop_reason=_OPENAI_STOP.get(choice.get("finish_reason", ""), "other"),
            usage=Usage(
                input_tokens=int(usage.get("prompt_tokens", 0)),
                output_tokens=int(usage.get("completion_tokens", 0)),
            ),
            backend=self.name,
            model=str(data.get("model", "")),
        )


def build_backend(config: BackendConfig) -> Backend:
    if config.kind in ("anthropic", "bedrock"):
        return AnthropicBackend(config)
    if config.kind == "openai_compatible":
        return OpenAICompatibleBackend(config)
    return FakeBackend(config)
