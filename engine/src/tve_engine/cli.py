"""명령줄 도구.

tve-engine run examples/ip_collateral_example.yaml --json out.json --xlsx out.xlsx
tve-engine validate input.yaml
tve-engine schema > input.schema.json
tve-engine assumptions
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

from pydantic import ValidationError

from . import __version__, assumptions
from .io import read_document
from .models import ValuationInput, ValuationResult, VerificationStatus
from .reference import ReferenceError, ReferenceStore
from .valuation import evaluate_full
from .xlsx import export_xlsx

EXIT_OK, EXIT_ERROR, EXIT_INVALID = 0, 1, 2

STATUS_LABEL = {
    VerificationStatus.VERIFIED: "원문 확인",
    VerificationStatus.SECONDARY: "2차 자료 확인",
    VerificationStatus.UNVERIFIED: "확인 필요",
    VerificationStatus.EXAMPLE: "예시값",
}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tve-engine", description="기술가치평가 가치산정 엔진")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="평가를 실행하고 결과를 출력한다")
    run.add_argument("input", type=Path, help="평가 입력 파일 (YAML 또는 JSON)")
    run.add_argument("--json", type=Path, help="결과 JSON 저장 경로")
    run.add_argument("--xlsx", type=Path, help="수식 보존 엑셀 저장 경로")
    run.add_argument("--reference-dir", type=Path, help="기준표 덮어쓰기 디렉터리")
    run.add_argument("--trace", action="store_true", help="계산 추적 전체 출력")

    validate = sub.add_parser("validate", help="입력 파일만 검증한다")
    validate.add_argument("input", type=Path)

    sub.add_parser("schema", help="입력 JSON 스키마를 출력한다")
    sub.add_parser("assumptions", help="엔진 산식·처리 방식과 검증 상태를 출력한다")

    args = parser.parse_args(argv)

    if args.command == "schema":
        print(json.dumps(ValuationInput.model_json_schema(), ensure_ascii=False, indent=2))
        return EXIT_OK
    if args.command == "assumptions":
        for note in assumptions.catalog():
            print(f"[{STATUS_LABEL[note.status]}] {note.id}: {note.description}")
        return EXIT_OK

    try:
        inp = ValuationInput.model_validate(read_document(args.input))
    except ValidationError as exc:
        _print_validation_error(exc)
        return EXIT_INVALID
    except (OSError, ValueError) as exc:
        print(f"입력 파일을 읽을 수 없습니다: {exc}", file=sys.stderr)
        return EXIT_INVALID

    if args.command == "validate":
        print(f"입력이 올바릅니다: {inp.meta.name}")
        return EXIT_OK

    try:
        store = ReferenceStore.with_overrides(args.reference_dir)
        evaluation = evaluate_full(inp, store)
    except (ValueError, ReferenceError) as exc:
        print(f"계산 오류: {exc}", file=sys.stderr)
        return EXIT_ERROR

    result = evaluation.result
    _print_summary(result)
    if args.trace:
        _print_trace(result)
    if args.json:
        args.json.write_text(result.model_dump_json(indent=2), encoding="utf-8")
        print(f"\n결과 JSON: {args.json}")
    if args.xlsx:
        export_xlsx(evaluation, args.xlsx)
        print(f"엑셀 모델: {args.xlsx}")
    return EXIT_OK


def _print_validation_error(exc: ValidationError) -> None:
    print("입력 검증 실패:", file=sys.stderr)
    for err in exc.errors():
        location = ".".join(str(part) for part in err["loc"]) or "(전체)"
        message = err["msg"].removeprefix("Value error, ")
        print(f"  - {location}: {message}", file=sys.stderr)


def _money(value: float | None) -> str:
    return "계산 불가" if value is None else f"{value:,.2f}"


def _print_summary(r: ValuationResult) -> None:
    unit = r.meta.currency_unit.value
    life = r.economic_life
    print(f"평가: {r.meta.name}")
    print(
        f"기준일 {r.meta.valuation_date} · 목적 {r.meta.purpose.value} · "
        f"방법론 {r.meta.methodology.value} · 단위 {unit}"
    )
    print()
    label = "기술요소법      " if r.royalty is not None else "기술가치        "
    print(f"  {label}  {_money(r.tech_value):>16} {unit}")
    print(f"  사업가치 (참고)   {_money(r.business_value):>16} {unit}")
    print(f"  기술기여도        {r.contribution.value:>16.4%}")
    print(f"  할인율            {r.discount_rate.rate:>16.4%}")
    override = " (평가자 합의값)" if life.evaluator_override else ""
    applied = sum(p.length for p in life.periods) - life.lead_years
    if abs(applied - life.years) > 1e-9:
        override += f" → 적용 {applied:g}년 ({life.rounding})"
    if life.lead_years:
        override += f" · 사업화 준비기간 {life.lead_years}년 별도"
    print(f"  경제적 수명       {life.years:>15.2f}년{override}")
    if r.royalty is not None:
        print(f"  로열티공제법      {_money(r.royalty.value):>16} {unit}")
        print(f"  최종 로열티율     {r.royalty.final_rate:>16.4%}")
    if r.conclusion is not None:
        print(
            f"  최종 평가액       {_money(r.conclusion.value):>16} {unit} ({r.conclusion.method})"
        )
    if r.in_kind is not None:
        ik = r.in_kind
        print(f"  출자 가액         {_money(ik.contribution_amount):>16} {unit}")
        low = _money(ik.conservative_value)
        print(f"  보수적 하한       {low:>16} {unit} ({ik.conservative_basis})")
        verdict = f"오류 {len(ik.errors)}건" if ik.errors else "통과"
        print(f"  현물출자 점검     {verdict:>16}")
    print()
    columns = [("연도", 6), ("기간", 5), ("매출", 12), ("영업이익", 12), ("기간 FCF", 12)]
    columns += [("기술 CF", 12), ("할인계수", 9), ("현재가치", 12)]
    print(" ".join(f"{name:>{width}}" for name, width in columns))
    for row in r.table:
        cells = [
            f"{row.period.year:>6}",
            f"{row.period.length:>5.2f}",
            f"{row.revenue:>12,.2f}",
            f"{row.ebit:>12,.2f}",
            f"{row.fcf_period:>12,.2f}",
            f"{row.tech_fcf:>12,.2f}",
            f"{row.discount_factor:>9.4f}",
            f"{row.tech_pv:>12,.2f}",
        ]
        print(" ".join(cells))

    if r.sensitivity:
        print("\n민감도 (기술가치)")
        for table in r.sensitivity.one_way:
            points = ", ".join(
                f"{p.shift:+g}→{_money(p.tech_value)}"
                if table.shift_kind == "delta"
                else f"×{p.shift:g}→{_money(p.tech_value)}"
                for p in table.points
            )
            print(f"  {table.label}: {points}")
        if any(p.tech_value is None for t in r.sensitivity.one_way for p in t.points):
            print(
                "  (계산 불가: 값이 허용 범위를 벗어났거나, 늘어난 수명만큼 "
                "연도별 입력(매출 등)이 없음)"
            )
    if r.scenarios:
        print("\n시나리오")
        for s in r.scenarios:
            detail = (
                f"수명 {s.economic_life:.2f}년, 할인율 {s.discount_rate:.2%}, "
                f"기여도 {s.contribution:.2%}"
            )
            print(f"  {s.name}: 기술가치 {_money(s.tech_value)} {unit} ({detail})")

    counts = Counter(a.status for a in r.assumptions)
    summary = ", ".join(f"{STATUS_LABEL[s]} {counts[s]}건" for s in VerificationStatus if counts[s])
    print(f"\n사용한 산식·처리 방식: {summary}  (자세히: --trace 또는 결과 JSON의 assumptions)")
    if r.warnings:
        print("\n경고")
        for w in r.warnings:
            print(f"  ! {w}")


def _print_trace(r: ValuationResult) -> None:
    print("\n계산 추적")
    for step in r.trace:
        formula = f"  = {step.formula}" if step.formula else ""
        print(f"  {step.key:<36} {step.value:>18,.6f} {step.unit}{formula}")
    print("\n산식·처리 방식")
    for a in r.assumptions:
        print(f"  [{STATUS_LABEL[a.status]}] {a.id}: {a.description}")


if __name__ == "__main__":
    raise SystemExit(main())
