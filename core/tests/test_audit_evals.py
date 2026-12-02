from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tve_core.audit import AuditEvent, AuditLog, verify_events
from tve_core.evals import (
    EvalCase,
    evidence_accepted,
    exact_fields,
    load_cases,
    numeric_within,
    run_eval,
    save_report,
)


def _log(n: int = 3, path: Path | None = None) -> AuditLog:
    log = AuditLog(path)
    for i in range(n):
        log.append("user:평가자", "parameter.confirm", "prj_1", {"key": f"p{i}", "value": i})
    return log


def test_chain_verifies() -> None:
    log = _log()
    assert log.verify().ok
    assert log.events[1].prev_hash == log.events[0].hash


def test_tampered_content_detected() -> None:
    events = _log().events
    forged = events[1].model_copy(update={"data": {"key": "p1", "value": 999}})
    result = verify_events([events[0], forged, events[2]])
    assert not result.ok and result.broken_at == 2 and "해시" in (result.reason or "")


def test_deleted_event_detected() -> None:
    events = _log(4).events
    result = verify_events([events[0], events[2], events[3]])
    assert not result.ok and result.broken_at == 2


def test_rehashed_forgery_breaks_next_link() -> None:
    """내용을 바꾸고 해시까지 다시 계산해도 다음 이벤트의 prev_hash가 맞지 않는다."""
    from tve_core.audit import compute_hash

    events = _log(3).events
    body = events[1].body() | {"data": {"key": "p1", "value": 999}}
    forged = AuditEvent(**body, hash=compute_hash(body))  # type: ignore[arg-type]
    result = verify_events([events[0], forged, events[2]])
    assert not result.ok and result.broken_at == 3


def test_jsonl_persistence_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    _log(2, path)
    reopened = AuditLog(path)
    reopened.append("user:검토자", "gate.approve", "prj_1")
    assert len(reopened.events) == 3 and reopened.verify().ok
    lines = path.read_text(encoding="utf-8").splitlines()
    lines[0] = lines[0].replace('"value":0', '"value":7')
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert not AuditLog(path).verify().ok


def test_run_eval_and_report(tmp_path: Path) -> None:
    cases = [
        EvalCase(id="ok", input={"x": 100}, expected={"revenue": 100.0, "unit": "천원"}),
        EvalCase(id="off", input={"x": 103}, expected={"revenue": 100.0, "unit": "천원"}),
        EvalCase(id="boom", input={"x": -1}, expected={}),
    ]

    def task(case: EvalCase) -> dict[str, Any]:
        if case.input["x"] < 0:
            raise ValueError("입력 오류")
        return {
            "revenue": float(case.input["x"]),
            "unit": "천원",
            "evidence": [{"verified": True}, {"verified": case.id == "ok"}],
        }

    report = run_eval(
        "fin",
        cases,
        task,
        [exact_fields("unit"), numeric_within("revenue", 0.01), evidence_accepted()],
        label="fake",
    )
    by_id = {r.case_id: r for r in report.results}
    assert by_id["ok"].passed
    assert not by_id["off"].passed and by_id["off"].scores["revenue_within_0.01"] == 0.0
    assert by_id["boom"].error == "ValueError: 입력 오류"
    assert report.summary["pass_rate"] == pytest.approx(1 / 3)
    assert report.summary["evidence_accepted"] == pytest.approx(0.75)
    md = save_report(report, tmp_path)
    assert "| ok | ✅" in md.read_text(encoding="utf-8")
    assert md.with_suffix(".json").exists()


def test_load_cases_yaml_and_jsonl(tmp_path: Path) -> None:
    y = tmp_path / "c.yaml"
    y.write_text("cases:\n  - id: a\n    input: {q: 1}\n    expected: {v: 2}\n", encoding="utf-8")
    j = tmp_path / "c.jsonl"
    j.write_text('{"id": "b", "input": {}, "expected": {}}\n', encoding="utf-8")
    assert [c.id for c in load_cases(y)] == ["a"]
    assert [c.id for c in load_cases(j)] == ["b"]
