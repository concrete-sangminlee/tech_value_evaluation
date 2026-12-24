"""에이전트 실행 루프.

게이트웨이를 통해 모델을 호출하고, 도구 호출이 끝날 때까지 반복한다. 도구 결과는 데이터
등급을 달고 대화에 들어가므로, 게이트웨이가 다음 호출에서도 등급 정책을 적용한다.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable

from pydantic import BaseModel, Field

from ..llm.gateway import Gateway
from ..llm.types import INVALID_JSON, Effort, LlmRequest, Message, ToolCall, ToolResult
from ..security import DataClass
from .context import AgentContext
from .tools import Tool, ToolOutput, error

log = logging.getLogger("tve.agents")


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

    def _invoke(self, spec: AgentSpec, call: ToolCall, ctx: AgentContext) -> ToolOutput:
        tool = self.tools.get(call.name)
        if tool is None or call.name not in spec.tools:
            return error(f"사용할 수 없는 도구입니다: {call.name}")
        if INVALID_JSON in call.arguments:
            return error("도구 인자가 올바른 JSON 객체가 아닙니다. 형식을 고쳐 다시 호출하세요")
        try:
            return tool.invoke(call.arguments, ctx)
        except Exception as exc:
            # 도구 하나의 예상 밖 오류로 앞선 결과까지 잃지 않게 한다. 예외 문구에는 문서 내용이나
            # 인자가 들어 있을 수 있으므로 종류만 남긴다.
            log.error("도구 '%s' 실행 중 예상하지 못한 오류: %s", call.name, type(exc).__name__)
            return error(
                f"'{call.name}' 도구가 예상하지 못한 오류로 결과를 돌려주지 못했습니다. "
                "다른 방법을 쓰거나, 확인하지 못한 내용을 마지막 요약에 적으세요"
            )

    def run(self, spec: AgentSpec, ctx: AgentContext, task: str) -> AgentRun:
        missing = [t for t in spec.tools if t not in self.tools]
        if missing:
            raise ValueError(f"에이전트 '{spec.name}'에 등록되지 않은 도구: {missing}")
        tools = [self.tools[name] for name in spec.tools]
        before_p = {p.id for p in ctx.proposals}
        before_f = {f.id for f in ctx.findings}
        ctx.current_agent = spec.name
        ctx.audit.append(f"agent:{spec.name}", "agent.start", ctx.project_id, {"step": spec.step})

        if ctx.project_facts:
            task = f"[평가 조건]\n{ctx.project_facts}\n\n[과제]\n{task}"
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
                    output = self._invoke(spec, call, ctx)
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
