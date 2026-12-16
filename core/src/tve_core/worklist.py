"""할 일 목록 (Phase I2): 평가 그래프 상태에서 다음 단계와 그 단계를 할 역할을 정한다.

프로젝트 화면의 "지금 할 일" 칸(N1)은 단계마다 무엇을 어디서 하는지(``HINTS``)를 함께 보인다.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel

from .graph import NodeStatus, ValuationGraph

StepRole = Literal["evaluator", "reviewer", "approver"]


class Step(BaseModel):
    key: str
    label: str
    role: StepRole | None  # None: 할 일 없음 (발행됨)


DONE = {NodeStatus.DONE, NodeStatus.CONFIRMED}


def next_step(graph: ValuationGraph) -> Step:
    """평가 그래프의 다음 단계. 반려 여부는 따로 본다 (``steps``)."""
    if graph.locked:
        return Step(key="issued", label="발행됨", role=None)
    order: list[tuple[str, str, StepRole]] = [
        ("parameters", "입력·파라미터 확정", "evaluator"),
        ("valuation", "가치 산정", "evaluator"),
        ("report", "보고서 초안", "evaluator"),
    ]
    for node, label, role in order:
        if graph.status(node) not in DONE:
            return Step(key=node, label=label, role=role)
    if graph.status("qa") == NodeStatus.FAILED:
        return Step(key="qa", label="QA 오류 해결", role="evaluator")
    if graph.status("qa") not in DONE:
        return Step(key="report", label="보고서 초안", role="evaluator")
    if graph.status("review") not in DONE:
        return Step(key="review", label="검토", role="reviewer")
    if graph.status("approval") not in DONE:
        return Step(key="approval", label="최종 승인", role="approver")
    return Step(key="issue", label="발행", role="approver")


RETURNED = Step(key="returned", label="반려 보완", role="evaluator")


def steps(graph: ValuationGraph, comments: list[dict[str, Any]]) -> list[Step]:
    """지금 할 일들. 반려된 건은 평가자의 "반려 보완"과, 보완을 마쳐 검토 차례면 검토자의
    "재검토"가 함께 있다 (보완을 마쳤다는 표시가 따로 없으므로 둘 다 보여 준다)."""
    step = next_step(graph)
    if last_return(comments) is None or step.role is None:
        return [step]
    if step.role == "reviewer":
        return [RETURNED, Step(key="review", label="재검토 (반려 후)", role="reviewer")]
    if step.role == "evaluator":
        return [RETURNED.model_copy(update={"label": f"반려 보완 · {step.label}"})]
    return [step]


def last_return(comments: list[dict[str, Any]]) -> dict[str, Any] | None:
    """마지막 의견이 반려면 그 의견."""
    if comments and comments[-1].get("kind") == "return":
        return comments[-1]
    return None


class WorkItem(BaseModel):
    project_id: str
    project_name: str
    purpose: str
    step: Step
    since: datetime | None = None
    note: str = ""


# 단계별 안내: (무엇을 하는지, 프로젝트 주소 뒤에 붙는 이동 위치)
HINTS: dict[str, tuple[str, str]] = {
    "parameters": ("입력 화면에서 값을 채운 뒤 '파라미터 확정'을 누릅니다", "#input"),
    "valuation": ("'가치 산정 실행'을 누릅니다", "#valuation"),
    "report": ("'보고서 초안 만들기'를 누릅니다", "#gates"),
    "qa": (
        "보고서 화면에서 아래 QA 오류를 해결합니다 (빈 섹션에는 평가자 문장을 씁니다)",
        "/report",
    ),
    "review": (
        "보고서를 읽고 내부 품질관리 점검표를 채워 검토 승인하거나 보완 요청(반려)합니다",
        "#quality",
    ),
    "approval": ("검토된 보고서를 확인하고 최종 승인하거나 반려합니다", "#gates"),
    "issue": ("'발행'을 누르면 보고서 번호가 매겨지고 평가가 잠깁니다", "#gates"),
    "returned": (
        "반려 사유를 보고 입력·보고서를 고친 뒤 보고서 초안을 다시 만듭니다",
        "#gates",
    ),
    "sections": ("보고서 화면에서 맡은 섹션을 확인하고 '섹션 승인'을 누릅니다", "/report"),
    "line": ("검토자와 최종 승인자를 지정합니다 (기관 결재 정책)", "#approval-line"),
}


class ProjectTodo(BaseModel):
    """프로젝트 화면 "지금 할 일" (N1): 이 사용자의 할 일과, 없으면 누구 차례인지."""

    items: list[WorkItem]
    waiting: list[str]
    locked: bool = False
