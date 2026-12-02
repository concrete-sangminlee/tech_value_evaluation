"""Eval 하네스.

골든 케이스를 작업 함수에 넣고, 채점 함수로 지표를 계산해 보고서를 만든다. 같은 케이스를
LLM 백엔드마다 돌려 보안 프로파일별 품질을 비교하는 데 쓴다 (PLAN §9).

    report = run_eval("financial-extract", cases, task, [exact_fields("revenue")], label="local")
    print(report.to_markdown())
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field


class EvalCase(BaseModel):
    id: str
    input: dict[str, Any]
    expected: dict[str, Any] = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)


class EvalResult(BaseModel):
    case_id: str
    passed: bool
    scores: dict[str, float] = Field(default_factory=dict)
    output: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    seconds: float = 0.0


class EvalReport(BaseModel):
    name: str
    label: str
    started_at: datetime
    pass_threshold: float
    results: list[EvalResult]

    @property
    def summary(self) -> dict[str, float]:
        metrics: dict[str, list[float]] = {}
        for r in self.results:
            for k, v in r.scores.items():
                metrics.setdefault(k, []).append(v)
        out = {k: sum(v) / len(v) for k, v in metrics.items()}
        out["pass_rate"] = (
            sum(r.passed for r in self.results) / len(self.results) if self.results else 0.0
        )
        out["error_rate"] = (
            sum(r.error is not None for r in self.results) / len(self.results)
            if self.results
            else 0.0
        )
        return out

    def to_markdown(self) -> str:
        lines = [
            f"# Eval: {self.name} ({self.label})",
            "",
            f"- 실행: {self.started_at.isoformat(timespec='seconds')}",
            f"- 케이스: {len(self.results)}개, 통과 기준: 모든 지표 ≥ {self.pass_threshold}",
            "",
            "| 지표 | 평균 |",
            "|---|---|",
        ]
        lines += [f"| {k} | {v:.3f} |" for k, v in sorted(self.summary.items())]
        lines += ["", "| 케이스 | 통과 | 지표 | 오류 |", "|---|---|---|---|"]
        for r in self.results:
            scores = ", ".join(f"{k}={v:.2f}" for k, v in sorted(r.scores.items()))
            lines.append(
                f"| {r.case_id} | {'✅' if r.passed else '❌'} | {scores} | {r.error or ''} |"
            )
        return "\n".join(lines) + "\n"


Task = Callable[[EvalCase], dict[str, Any]]
Scorer = Callable[[EvalCase, dict[str, Any]], dict[str, float]]


def run_eval(
    name: str,
    cases: Sequence[EvalCase],
    task: Task,
    scorers: Sequence[Scorer],
    *,
    label: str = "default",
    pass_threshold: float = 1.0,
) -> EvalReport:
    started = datetime.now(UTC)
    results: list[EvalResult] = []
    for case in cases:
        t0 = time.monotonic()
        try:
            output = task(case)
        except Exception as exc:  # 케이스 하나의 실패가 전체를 멈추지 않게 한다
            results.append(
                EvalResult(
                    case_id=case.id,
                    passed=False,
                    error=f"{type(exc).__name__}: {exc}",
                    seconds=time.monotonic() - t0,
                )
            )
            continue
        scores: dict[str, float] = {}
        for scorer in scorers:
            scores.update(scorer(case, output))
        results.append(
            EvalResult(
                case_id=case.id,
                passed=all(v >= pass_threshold for v in scores.values()),
                scores=scores,
                output=output,
                seconds=time.monotonic() - t0,
            )
        )
    return EvalReport(
        name=name, label=label, started_at=started, pass_threshold=pass_threshold, results=results
    )


def load_cases(path: str | Path) -> list[EvalCase]:
    p = Path(path)
    text = p.read_text(encoding="utf-8")
    if p.suffix == ".jsonl":
        return [EvalCase.model_validate_json(line) for line in text.splitlines() if line.strip()]
    data = yaml.safe_load(text)
    items = data["cases"] if isinstance(data, dict) else data
    return [EvalCase.model_validate(item) for item in items]


# ---------------------------------------------------------------------------
# 기본 채점 함수
# ---------------------------------------------------------------------------


def exact_fields(*fields: str) -> Scorer:
    def score(case: EvalCase, output: dict[str, Any]) -> dict[str, float]:
        hits = [output.get(f) == case.expected.get(f) for f in fields]
        return {"exact": sum(hits) / len(hits) if hits else 1.0}

    return score


def numeric_within(field: str, rel_tol: float = 0.01) -> Scorer:
    def score(case: EvalCase, output: dict[str, Any]) -> dict[str, float]:
        expected, actual = case.expected.get(field), output.get(field)
        ok = (
            isinstance(expected, int | float)
            and isinstance(actual, int | float)
            and math.isclose(float(actual), float(expected), rel_tol=rel_tol)
        )
        return {f"{field}_within_{rel_tol:g}": 1.0 if ok else 0.0}

    return score


def evidence_accepted(field: str = "evidence") -> Scorer:
    """출력의 근거 목록 중 인용 검증을 통과한 비율. 근거가 없으면 0."""

    def score(case: EvalCase, output: dict[str, Any]) -> dict[str, float]:
        items = output.get(field) or []
        if not items:
            return {"evidence_accepted": 0.0}
        accepted = sum(1 for e in items if e.get("verified"))
        return {"evidence_accepted": accepted / len(items)}

    return score


def save_report(report: EvalReport, directory: str | Path) -> Path:
    d = Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    stamp = report.started_at.strftime("%Y%m%dT%H%M%S")
    base = d / f"{report.name}-{report.label}-{stamp}"
    base.with_suffix(".json").write_text(
        json.dumps(
            {**report.model_dump(mode="json"), "summary": report.summary},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    base.with_suffix(".md").write_text(report.to_markdown(), encoding="utf-8")
    return base.with_suffix(".md")
