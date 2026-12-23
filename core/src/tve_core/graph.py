"""평가 그래프 (docs/architecture/system.md §3).

평가 1건을 단계(노드)와 의존 관계로 관리한다. 상위 단계가 바뀌면 하위 단계는 무효(stale)가
되어 다시 실행해야 한다. 게이트 단계는 사람만 통과시킬 수 있고, 발행 후에는 잠긴다.
"""

from __future__ import annotations

from collections import deque
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class NodeStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    CONFIRMED = "confirmed"  # 게이트 통과
    FAILED = "failed"
    STALE = "stale"

    @property
    def label(self) -> str:
        return {
            "pending": "대기",
            "running": "실행 중",
            "done": "완료",
            "confirmed": "승인",
            "failed": "실패",
            "stale": "다시 실행 필요",
        }[self.value]


class NodeSpec(BaseModel):
    id: str
    label: str
    depends_on: list[str] = Field(default_factory=list)
    gate: bool = False
    role: str | None = Field(default=None, description="게이트를 통과시킬 수 있는 역할")


class NodeState(BaseModel):
    status: NodeStatus = NodeStatus.PENDING
    updated_at: datetime | None = None
    by: str | None = None
    note: str | None = None


class GraphLockedError(RuntimeError):
    pass


class GraphOrderError(RuntimeError):
    pass


IP_COLLATERAL_GRAPH: list[NodeSpec] = [
    NodeSpec(id="documents", label="자료함"),
    NodeSpec(id="extraction", label="자료 추출", depends_on=["documents"]),
    NodeSpec(id="tech_analysis", label="특허·기술 분석", depends_on=["documents"]),
    NodeSpec(id="market_research", label="시장 리서치", depends_on=["documents"]),
    NodeSpec(id="business_analysis", label="재무·사업성 분석", depends_on=["documents"]),
    NodeSpec(
        id="parameters",
        label="파라미터 확정",
        depends_on=["extraction", "tech_analysis", "market_research", "business_analysis"],
        gate=True,
        role="evaluator",
    ),
    NodeSpec(id="valuation", label="가치 산정", depends_on=["parameters"]),
    NodeSpec(id="report", label="보고서 초안", depends_on=["valuation"]),
    NodeSpec(id="qa", label="QA 검사", depends_on=["report"]),
    NodeSpec(id="review", label="검토 승인", depends_on=["qa"], gate=True, role="reviewer"),
    NodeSpec(id="approval", label="최종 승인", depends_on=["review"], gate=True, role="approver"),
    NodeSpec(id="issued", label="발행", depends_on=["approval"]),
]

# 기술이전·현물출자도 같은 단계를 쓴다 (가치 산정 노드에서 목적별 방법이 함께 계산된다)
GRAPHS: dict[str, list[NodeSpec]] = {
    "ip_collateral": IP_COLLATERAL_GRAPH,
    "tech_transfer": IP_COLLATERAL_GRAPH,
    "in_kind_contribution": IP_COLLATERAL_GRAPH,
}

# 선택 단계: 실행하지 않아도 게이트를 통과할 수 있다 (평가자가 직접 입력한 경우)
OPTIONAL = {"extraction", "tech_analysis", "market_research", "business_analysis"}


class ValuationGraph:
    def __init__(self, specs: list[NodeSpec], state: dict[str, Any] | None = None) -> None:
        self.specs = {s.id: s for s in specs}
        self.order = [s.id for s in specs]
        raw = state or {}
        self.state = {n: NodeState.model_validate(raw.get(n, {})) for n in self.order}

    @classmethod
    def for_purpose(cls, purpose: str, state: dict[str, Any] | None = None) -> ValuationGraph:
        return cls(GRAPHS.get(purpose, IP_COLLATERAL_GRAPH), state)

    def dump(self) -> dict[str, Any]:
        return {n: s.model_dump(mode="json") for n, s in self.state.items()}

    @property
    def locked(self) -> bool:
        return self.state["issued"].status == NodeStatus.DONE if "issued" in self.state else False

    def status(self, node: str) -> NodeStatus:
        return self.state[node].status

    def downstream(self, node: str) -> list[str]:
        children: dict[str, list[str]] = {n: [] for n in self.order}
        for s in self.specs.values():
            for d in s.depends_on:
                children[d].append(s.id)
        seen: list[str] = []
        queue = deque(children[node])
        while queue:
            n = queue.popleft()
            if n not in seen:
                seen.append(n)
                queue.extend(children[n])
        return [n for n in self.order if n in seen]

    def ready(self, node: str) -> bool:
        """의존 단계가 모두 끝났는가 (선택 단계는 대기·실패·오래됨이어도 통과)."""
        return all(self._ok(d) for d in self.specs[node].depends_on)

    def _set(self, node: str, status: NodeStatus, by: str | None, note: str | None) -> None:
        self.state[node] = NodeState(status=status, updated_at=datetime.now(UTC), by=by, note=note)

    def mark(
        self, node: str, status: NodeStatus, *, by: str | None = None, note: str | None = None
    ) -> list[str]:
        """단계 상태를 바꾼다. 무효가 된 하위 단계 목록을 돌려준다.

        완료로 바꾸거나, 끝났던 단계가 실패로 바뀌면 하위 단계를 무효로 만든다. 끝난 적 없는
        단계의 실패(선택 단계인 AI 분석 등)는 하위 단계에 영향을 주지 않는다.
        """
        if self.locked:
            raise GraphLockedError("발행된 평가는 바꿀 수 없습니다. 새 버전을 만드세요")
        if status in (NodeStatus.DONE, NodeStatus.CONFIRMED, NodeStatus.RUNNING) and not self.ready(
            node
        ):
            blocking = ", ".join(
                self.specs[d].label for d in self.specs[node].depends_on if not self._ok(d)
            )
            raise GraphOrderError(f"'{self.specs[node].label}' 전에 끝내야 할 단계: {blocking}")
        finished = (NodeStatus.DONE, NodeStatus.CONFIRMED)
        was_finished = self.status(node) in finished
        self._set(node, status, by, note)
        if status in finished or (status == NodeStatus.FAILED and was_finished):
            return self.invalidate_downstream(node)
        return []

    def _ok(self, d: str) -> bool:
        st = self.state[d].status
        # 선택 단계(AI 분석)가 실패했거나 자료가 바뀌어 오래됐어도 평가자가 직접 입력해
        # 진행할 수 있어야 한다 (분석 상태는 화면에 그대로 보인다)
        return st in (NodeStatus.DONE, NodeStatus.CONFIRMED) or (
            d in OPTIONAL and st in (NodeStatus.PENDING, NodeStatus.FAILED, NodeStatus.STALE)
        )

    def invalidate_downstream(self, node: str) -> list[str]:
        changed = []
        for n in self.downstream(node):
            if self.state[n].status in (NodeStatus.DONE, NodeStatus.CONFIRMED, NodeStatus.FAILED):
                self._set(n, NodeStatus.STALE, None, f"'{self.specs[node].label}' 변경")
                changed.append(n)
        return changed

    def progress(self) -> tuple[int, int]:
        """(끝난 단계 수, 셀 단계 수).

        선택 단계는 끝냈을 때만 센다 (건너뛰어도 진행이 막히지 않는다).
        """
        finished = (NodeStatus.DONE, NodeStatus.CONFIRMED)
        counted = [n for n in self.order if n not in OPTIONAL or self.state[n].status in finished]
        return sum(self.state[n].status in finished for n in counted), len(counted)

    def summary(self) -> list[dict[str, Any]]:
        return [
            {
                "id": n,
                "label": self.specs[n].label,
                "status": self.state[n].status.value,
                "status_label": self.state[n].status.label,
                "gate": self.specs[n].gate,
                "optional": n in OPTIONAL,
                "ready": self.ready(n),
                "by": self.state[n].by,
                "note": self.state[n].note,
            }
            for n in self.order
        ]
