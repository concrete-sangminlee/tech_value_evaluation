"""에이전트 실행 루프.

게이트웨이를 통해 모델을 호출하고, 도구 호출이 끝날 때까지 반복한다. 도구 결과는 데이터
등급을 달고 대화에 들어가므로, 게이트웨이가 다음 호출에서도 등급 정책을 적용한다.
"""

from __future__ import annotations

import json
from collections.abc import Iterable

from pydantic import BaseModel, Field

from ..llm.gateway import Gateway
from ..llm.types import Effort, LlmRequest, Message, ToolResult
from ..security import DataClass
from .context import AgentContext
from .tools import Tool, error


class AgentSpec(BaseModel):
    name: str
    label: str
    step: str = Field(description="평가 그래프 단계 이름 (예산·기록 단위)")
    purpose: str = Field(description="게이트웨이 작업 유형 (모델 등급 결정)")
    system_prompt: str
    tools: list[str]
    max_turns: int = 16
    max_tokens: int = 8000
    effort: Effort | None = None


class ToolCallLog(BaseModel):
    name: str
    ok: bool
    error: str | None = None


class AgentRun(BaseModel):
    agent: str
    turns: int
    stop_reason: str
    final_text: str
    proposal_ids: list[str]
    finding_ids: list[str]
    tool_calls: list[ToolCallLog]


class AgentRunner:
    def __init__(self, gateway: Gateway, tools: Iterable[Tool]) -> None:
        self.gateway = gateway
        self.tools = {t.name: t for t in tools}

    def run(self, spec: AgentSpec, ctx: AgentContext, task: str) -> AgentRun:
        missing = [t for t in spec.tools if t not in self.tools]
        if missing:
            raise ValueError(f"에이전트 '{spec.name}'에 등록되지 않은 도구: {missing}")
        tools = [self.tools[name] for name in spec.tools]
        before_p = {p.id for p in ctx.proposals}
        before_f = {f.id for f in ctx.findings}
        ctx.current_agent = spec.name
        ctx.audit.append(f"agent:{spec.name}", "agent.start", ctx.project_id, {"step": spec.step})

        messages = [Message.user(task, DataClass.C3)]
        logs: list[ToolCallLog] = []
        stop_reason = "max_turns"
        final_text = ""
        turns = 0
        for turn in range(1, spec.max_turns + 1):
            turns = turn
            response = self.gateway.complete(
                LlmRequest(
                    purpose=spec.purpose,
                    system=spec.system_prompt,
                    system_data_class=DataClass.C1,
                    messages=messages,
                    tools=[t.spec() for t in tools],
                    max_tokens=spec.max_tokens,
                    effort=spec.effort,
                    project_id=ctx.project_id,
                    step=spec.step,
                )
            )
            messages.append(response.as_message())
            final_text = response.text() or final_text
            calls = response.tool_calls()
            if calls:
                results = []
                for call in calls:
                    tool = self.tools.get(call.name)
                    output = (
                        tool.invoke(call.arguments, ctx)
                        if tool is not None and call.name in spec.tools
                        else error(f"사용할 수 없는 도구입니다: {call.name}")
                    )
                    logs.append(
                        ToolCallLog(
                            name=call.name,
                            ok=not output.is_error,
                            error=json.loads(output.content).get("error")
                            if output.is_error
                            else None,
                        )
                    )
                    results.append(
                        ToolResult(
                            call_id=call.id,
                            content=output.content,
                            is_error=output.is_error,
                            data_class=output.data_class,
                        )
                    )
                messages.append(Message(role="user", parts=list(results)))
                continue
            if response.stop_reason == "pause_turn":
                continue
            stop_reason = response.stop_reason
            break

        run = AgentRun(
            agent=spec.name,
            turns=turns,
            stop_reason=stop_reason,
            final_text=final_text,
            proposal_ids=[p.id for p in ctx.proposals if p.id not in before_p],
            finding_ids=[f.id for f in ctx.findings if f.id not in before_f],
            tool_calls=logs,
        )
        ctx.audit.append(
            f"agent:{spec.name}",
            "agent.finish",
            ctx.project_id,
            {
                "step": spec.step,
                "turns": run.turns,
                "stop_reason": run.stop_reason,
                "proposals": len(run.proposal_ids),
                "findings": len(run.finding_ids),
                "tool_errors": sum(not c.ok for c in logs),
            },
        )
        return run
