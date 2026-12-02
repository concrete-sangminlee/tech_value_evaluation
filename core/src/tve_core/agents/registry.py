"""도구 등록부와 분석 실행 순서."""

from __future__ import annotations

from collections.abc import Sequence

from ..connectors.public_data import CONNECTOR_TOOLS
from ..connectors.web import SearchProvider, WebFetch, WebSearch
from ..llm.gateway import Gateway
from .context import AgentContext
from .runtime import AgentRun, AgentRunner
from .specs import AGENTS, DEFAULT_TASKS
from .tools import DOCUMENT_TOOLS, OUTPUT_TOOLS, Tool

ANALYSIS_ORDER = ["extraction", "patent", "market", "finance"]


def all_tools(search_provider: SearchProvider | None = None) -> list[Tool]:
    return [
        *DOCUMENT_TOOLS,
        *OUTPUT_TOOLS,
        *CONNECTOR_TOOLS,
        WebFetch(),
        WebSearch(search_provider),
    ]


def run_analysis(
    gateway: Gateway,
    ctx: AgentContext,
    agents: Sequence[str] = ANALYSIS_ORDER,
    *,
    search_provider: SearchProvider | None = None,
    tasks: dict[str, str] | None = None,
) -> list[AgentRun]:
    """에이전트를 순서대로 실행한다. 앞선 에이전트의 제안·발견은 컨텍스트로 공유된다."""
    runner = AgentRunner(gateway, all_tools(search_provider))
    runs = []
    for name in agents:
        spec = AGENTS[name]
        task = (tasks or {}).get(name, DEFAULT_TASKS[name])
        runs.append(runner.run(spec, ctx, task))
    return runs
