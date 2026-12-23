"""백엔드 중립 메시지 타입.

모든 텍스트·도구 결과는 데이터 등급을 가진다. 등급을 따로 지정하지 않으면 **C3(기밀)**로
본다. 요청의 등급은 포함된 모든 부분의 최고 등급이며, 게이트웨이는 이 등급을 허용하는
백엔드에만 요청을 보낸다 (ADR-0003).
"""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

from ..security import DataClass, highest


class Tier(StrEnum):
    LIGHT = "light"  # 분류·추출
    STANDARD = "standard"  # 분석·조사
    HEAVY = "heavy"  # 보고서 작성·검토


class TextPart(BaseModel):
    type: Literal["text"] = "text"
    text: str
    data_class: DataClass = DataClass.C3


# 모델이 보낸 도구 인자를 JSON 객체로 읽지 못했을 때, 받은 원문을 담는 인자 이름
INVALID_JSON = "_invalid_json"


class ToolCall(BaseModel):
    type: Literal["tool_call"] = "tool_call"
    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolResult(BaseModel):
    type: Literal["tool_result"] = "tool_result"
    call_id: str
    content: str
    is_error: bool = False
    data_class: DataClass = DataClass.C3


Part = Annotated[TextPart | ToolCall | ToolResult, Field(discriminator="type")]


class Message(BaseModel):
    role: Literal["user", "assistant"]
    parts: list[Part]
    # 백엔드 고유 형식의 원본 (예: 사고 블록). 같은 백엔드로 다시 보낼 때 그대로 재생한다.
    raw: list[dict[str, Any]] | None = None
    raw_backend: str | None = None

    @classmethod
    def user(cls, text: str, data_class: DataClass = DataClass.C3) -> Message:
        return cls(role="user", parts=[TextPart(text=text, data_class=data_class)])

    @property
    def data_class(self) -> DataClass:
        return highest(p.data_class for p in self.parts if isinstance(p, TextPart | ToolResult))


class ToolSpec(BaseModel):
    name: str
    description: str
    input_schema: dict[str, Any]


class Usage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def total(self) -> int:
        return self.input_tokens + self.output_tokens


StopReason = Literal["end_turn", "tool_use", "max_tokens", "refusal", "pause_turn", "other"]
Effort = Literal["low", "medium", "high", "xhigh", "max"]


class LlmRequest(BaseModel):
    purpose: str = Field(
        description="작업 유형: classify, extract, analyze, research, draft, review"
    )
    system: str = ""
    system_data_class: DataClass = DataClass.C3
    messages: list[Message]
    tools: list[ToolSpec] = Field(default_factory=list)
    max_tokens: int = Field(default=8000, gt=0)
    effort: Effort | None = None
    project_id: str | None = None
    step: str | None = None

    @property
    def data_class(self) -> DataClass:
        classes = [m.data_class for m in self.messages]
        if self.system:
            classes.append(self.system_data_class)
        return highest(classes)


class LlmResponse(BaseModel):
    parts: list[Part]
    stop_reason: StopReason
    usage: Usage = Field(default_factory=Usage)
    backend: str
    model: str
    raw: list[dict[str, Any]] | None = None

    def text(self) -> str:
        return "".join(p.text for p in self.parts if isinstance(p, TextPart))

    def tool_calls(self) -> list[ToolCall]:
        return [p for p in self.parts if isinstance(p, ToolCall)]

    def as_message(self) -> Message:
        return Message(role="assistant", parts=self.parts, raw=self.raw, raw_backend=self.backend)
