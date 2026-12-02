"""에이전트 eval: 실제 LLM 백엔드로 에이전트 품질을 잰다.

    python -m tve_core.agents.evaluate --config llm.yaml --cases cases.yaml --out eval-reports/

케이스 파일 형식 (문서 경로는 케이스 파일 기준 상대 경로):

    cases:
      - id: case-1
        input:
          agent: extraction
          documents: [docs/재무제표.xlsx, docs/사업계획서.docx]
        expected:
          operating.cogs_ratio: 0.6          # 숫자는 상대 오차 tolerance 이내면 정답
          revenue.base_year_revenue: 1500
        tags: [ip_collateral]

지표: key_recall(기대 항목 중 제안된 비율), value_accuracy(제안된 기대 항목 중 값이 맞은 비율),
tool_error_rate. 모든 제안은 인용 검증을 통과해야만 생성되므로 근거 없는 제안은 0이다.
"""

from __future__ import annotations

import argparse
import math
from pathlib import Path
from typing import Any

from ..documents import ingest_path
from ..evals import EvalCase, EvalReport, load_cases, run_eval, save_report
from ..llm.gateway import Gateway, GatewayConfig
from .context import AgentContext
from .registry import run_analysis

DEFAULT_TOLERANCE = 0.02


def _matches(expected: Any, actual: Any, tolerance: float) -> bool:
    if isinstance(expected, int | float) and isinstance(actual, int | float):
        return math.isclose(float(actual), float(expected), rel_tol=tolerance, abs_tol=1e-9)
    if isinstance(expected, list) and isinstance(actual, list) and len(expected) == len(actual):
        return all(_matches(e, a, tolerance) for e, a in zip(expected, actual, strict=True))
    return bool(expected == actual)


def make_task(gateway: Gateway, base_dir: Path, tolerance: float = DEFAULT_TOLERANCE) -> Any:
    def task(case: EvalCase) -> dict[str, Any]:
        docs = [ingest_path(base_dir / p) for p in case.input["documents"]]
        ctx = AgentContext.create(f"eval-{case.id}", docs)
        runs = run_analysis(gateway, ctx, [case.input.get("agent", "extraction")])
        proposals = {p.key: p for p in ctx.proposals if p.status == "proposed"}
        return {
            "proposals": {k: p.value for k, p in proposals.items()},
            "evidence": [{"verified": e.verified} for p in proposals.values() for e in p.evidence],
            "tool_calls": sum(len(r.tool_calls) for r in runs),
            "tool_errors": sum(not c.ok for r in runs for c in r.tool_calls),
            "tolerance": tolerance,
        }

    return task


def proposal_scorer(case: EvalCase, output: dict[str, Any]) -> dict[str, float]:
    expected = case.expected
    proposed = output.get("proposals", {})
    tol = float(output.get("tolerance", DEFAULT_TOLERANCE))
    found = [k for k in expected if k in proposed]
    correct = [k for k in found if _matches(expected[k], proposed[k], tol)]
    calls = output.get("tool_calls", 0) or 0
    return {
        "key_recall": len(found) / len(expected) if expected else 1.0,
        "value_accuracy": len(correct) / len(found) if found else 0.0,
        "tool_success": 1.0 - (output.get("tool_errors", 0) / calls if calls else 0.0),
    }


def run_agent_eval(
    gateway: Gateway, cases_path: Path, *, label: str, tolerance: float = DEFAULT_TOLERANCE
) -> EvalReport:
    cases = load_cases(cases_path)
    return run_eval(
        f"agents-{cases_path.stem}",
        cases,
        make_task(gateway, cases_path.parent, tolerance),
        [proposal_scorer],
        label=label,
        pass_threshold=0.8,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="에이전트 eval (실제 LLM 백엔드)")
    parser.add_argument("--config", type=Path, required=True, help="LLM 게이트웨이 설정")
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--out", type=Path, default=Path("eval-reports"))
    parser.add_argument("--label", default=None, help="보고서 라벨 (기본: 첫 백엔드 이름)")
    parser.add_argument("--tolerance", type=float, default=DEFAULT_TOLERANCE)
    args = parser.parse_args(argv)
    config = GatewayConfig.load(args.config)
    report = run_agent_eval(
        Gateway(config),
        args.cases,
        label=args.label or config.routing.preference[0],
        tolerance=args.tolerance,
    )
    path = save_report(report, args.out)
    print(report.to_markdown())
    print(f"보고서: {path}")
    return 0 if report.summary.get("pass_rate", 0) >= 0.8 else 1


if __name__ == "__main__":
    raise SystemExit(main())
