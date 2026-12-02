from __future__ import annotations

import pytest

from tve_core.graph import GraphLockedError, GraphOrderError, NodeStatus, ValuationGraph


def _graph() -> ValuationGraph:
    return ValuationGraph.for_purpose("ip_collateral")


def test_order_enforced_and_optional_analyses() -> None:
    g = _graph()
    with pytest.raises(GraphOrderError, match="documents"):
        g.mark("extraction", NodeStatus.DONE)
    g.mark("documents", NodeStatus.DONE)
    # 분석 단계를 건너뛰고도 평가자가 직접 입력해 확정할 수 있다
    g.mark("parameters", NodeStatus.CONFIRMED, by="eval")
    with pytest.raises(GraphOrderError):
        g.mark("report", NodeStatus.DONE)


def test_invalidation_cascades() -> None:
    g = _graph()
    for node, status in [
        ("documents", NodeStatus.DONE),
        ("extraction", NodeStatus.DONE),
        ("parameters", NodeStatus.CONFIRMED),
        ("valuation", NodeStatus.DONE),
        ("report", NodeStatus.DONE),
        ("qa", NodeStatus.DONE),
    ]:
        g.mark(node, status)
    stale = g.mark("documents", NodeStatus.DONE)  # 새 문서
    assert stale == ["extraction", "parameters", "valuation", "report", "qa"]
    assert g.status("valuation") == NodeStatus.STALE
    with pytest.raises(GraphOrderError):
        g.mark("valuation", NodeStatus.DONE)  # 파라미터를 다시 확정해야 한다


def test_issued_graph_is_locked_and_roundtrips() -> None:
    g = _graph()
    for node in [
        "documents",
        "parameters",
        "valuation",
        "report",
        "qa",
        "review",
        "approval",
        "issued",
    ]:
        g.mark(
            node,
            NodeStatus.CONFIRMED
            if node in ("parameters", "review", "approval")
            else NodeStatus.DONE,
        )
    assert g.locked
    with pytest.raises(GraphLockedError):
        g.mark("documents", NodeStatus.DONE)
    restored = ValuationGraph.for_purpose("ip_collateral", g.dump())
    assert restored.locked and restored.summary()[0]["status"] == "done"
