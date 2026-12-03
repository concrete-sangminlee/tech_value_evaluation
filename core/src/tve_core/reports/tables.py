"""엔진 결과·입력·근거에서 보고서 표를 만든다 (결정론적, LLM 없음)."""

from __future__ import annotations

from collections.abc import Callable

from tve_engine.models import TraceStep, ValuationInput, ValuationResult, VerificationStatus

from ..evidence.models import Evidence, SourceType
from .models import TableBlock

STATUS_LABEL = {
    VerificationStatus.VERIFIED: "원문 확인",
    VerificationStatus.SECONDARY: "2차 자료 확인",
    VerificationStatus.UNVERIFIED: "확인 필요",
    VerificationStatus.EXAMPLE: "예시값",
}
SOURCE_LABEL = {
    SourceType.DOCUMENT: "제출 문서",
    SourceType.WEB: "웹",
    SourceType.DATABASE: "공공 DB",
    SourceType.EVALUATOR: "평가자 의견",
}


def money(v: float) -> str:
    return f"{v:,.1f}"


def pct(v: float) -> str:
    return f"{v * 100:.2f}%"


def _step_value(step: TraceStep) -> str:
    if step.unit == "비율":
        return pct(step.value)
    if step.unit == "년":
        return f"{step.value:.2f}"
    if step.unit == "배":
        return f"{step.value:.4f}"
    if step.unit == "점":
        return f"{step.value:g}"
    if step.unit.startswith("지수"):
        return f"{step.value:.4f}"
    return money(step.value)


def _trace_table(table_id: str, title: str, result: ValuationResult, prefix: str) -> TableBlock:
    rows = [
        [s.label, _step_value(s), s.formula or ""]
        for s in result.trace
        if s.key.startswith(prefix) and not s.key.startswith(f"{prefix}tct.")
    ]
    tct = [s for s in result.trace if s.key.startswith(f"{prefix}tct.")]
    rows = [[s.label, _step_value(s), "기준값"] for s in tct] + rows
    return TableBlock(id=table_id, title=title, columns=["항목", "값", "산식·비고"], rows=rows)


def life_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    t = _trace_table("life", "경제적 수명 산정", result, "life.")
    if result.economic_life.evaluator_override:
        t.note = "확정 수명은 평가자 합의값이다."
    return t


def discount_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    return _trace_table("discount", "할인율 산정", result, "discount.")


def contribution_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    return _trace_table("contribution", "기술기여도 산정", result, "contribution.")


def cashflow_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    unit = inp.meta.currency_unit.value
    years = [str(r.period.year) for r in result.table]
    lines: list[tuple[str, Callable[..., str], bool]] = [
        ("매출", lambda r: money(r.revenue), True),
        ("영업이익", lambda r: money(r.ebit), True),
        ("법인세", lambda r: money(r.tax), True),
        ("기간 FCF", lambda r: money(r.fcf_period), True),
        ("기술 현금흐름", lambda r: money(r.tech_fcf), True),
        ("할인계수", lambda r: f"{r.discount_factor:.4f}", False),
        ("현재가치", lambda r: money(r.tech_pv), True),
    ]
    rows = []
    for label, fn, summable in lines:
        total = ""
        if label == "현재가치":
            total = money(result.tech_value)
        rows.append([label, *[fn(r) for r in result.table], total if summable else ""])
    lengths = [r.period.length for r in result.table]
    note = f"금액 단위: {unit}."
    if any(x != 1 for x in lengths):
        note += " 마지막 기간은 경제적 수명의 소수 부분만큼 비례 배분했다."
    return TableBlock(
        id="cashflow",
        title="추정 현금흐름과 현재가치",
        columns=["항목", *years, "합계"],
        rows=rows,
        note=note,
    )


def market_size_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    years = [str(r.period.year) for r in result.table]
    n = len(years)
    rev = inp.revenue
    rows = []
    if rev.method == "market_share":
        rows.append(["시장 규모", *[money(v) for v in rev.market_size[:n]]])
        rows.append(["점유율", *[pct(v) for v in rev.market_share[:n]]])
    rows.append(["추정 매출", *[money(r.revenue) for r in result.table]])
    return TableBlock(
        id="market_size",
        title="시장 규모와 추정 매출",
        columns=["항목", *years],
        rows=rows,
        note=f"금액 단위: {inp.meta.currency_unit.value}.",
        source="input",
    )


def revenue_costs_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    years = [str(r.period.year) for r in result.table]
    rows = [
        ["매출", *[money(r.revenue) for r in result.table]],
        ["매출원가", *[money(r.cogs) for r in result.table]],
        ["판매비와관리비", *[money(r.sga) for r in result.table]],
        ["영업이익", *[money(r.ebit) for r in result.table]],
    ]
    return TableBlock(
        id="revenue_costs",
        title="추정 손익",
        columns=["항목", *years],
        rows=rows,
        note=f"금액 단위: {inp.meta.currency_unit.value}.",
    )


def sensitivity_one_way(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    rows = []
    if result.sensitivity:
        for t in result.sensitivity.one_way:
            for p in t.points:
                shift = f"{p.shift:+g}" if t.shift_kind == "delta" else f"×{p.shift:g}"
                rows.append(
                    [
                        t.label,
                        shift,
                        money(p.tech_value) if p.tech_value is not None else "계산 불가",
                    ]
                )
    return TableBlock(
        id="sensitivity_one_way",
        title="민감도 분석 (1차원)",
        columns=["가정", "변화", "기술가치"],
        rows=rows,
        note=None if rows else "민감도 분석을 실행하지 않았다.",
    )


def sensitivity_two_way(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    two = result.sensitivity.two_way if result.sensitivity else None
    if two is None:
        return TableBlock(
            id="sensitivity_two_way",
            title="민감도 분석 (할인율 × 기술기여도)",
            columns=["-"],
            rows=[],
            note="2차원 민감도 분석을 실행하지 않았다.",
        )
    base = result.discount_rate.rate
    rows = [
        [pct(base + d), *[money(v) if v is not None else "-" for v in row]]
        for d, row in zip(two.row_shifts, two.values, strict=True)
    ]
    return TableBlock(
        id="sensitivity_two_way",
        title="민감도 분석 (할인율 × 기술기여도)",
        columns=["할인율 \\ 기여도 배수", *[f"×{m:g}" for m in two.column_shifts]],
        rows=rows,
    )


def assumptions_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    rows = [[a.description, STATUS_LABEL[a.status]] for a in result.assumptions]
    rows += [
        [f"기준표: {r.title} ({r.id} v{r.version})", STATUS_LABEL[r.status]]
        for r in result.references
    ]
    return TableBlock(
        id="assumptions",
        title="사용한 산식·기준표와 검증 상태",
        columns=["내용", "검증 상태"],
        rows=rows,
        source="assumptions",
        note="'확인 필요' 항목은 실무가이드 원문 대조와 자문 검토 전이다.",
    )


def evidence_table(evidence: list[tuple[int, Evidence]]) -> TableBlock:
    rows = []
    for number, e in evidence:
        where = e.title or e.document_id or e.url or e.database or ""
        locator = e.anchor.locator if e.anchor else (e.query or "")
        when = e.retrieved_at.date().isoformat() if e.retrieved_at else ""
        rows.append(
            [
                f"[{number}]",
                SOURCE_LABEL[e.source_type],
                e.reliability.value,
                where,
                locator,
                when,
                (e.quote or e.note or "")[:200],
            ]
        )
    return TableBlock(
        id="evidence",
        title="근거 목록",
        columns=["번호", "출처 유형", "신뢰도", "출처", "위치·질의", "조회일", "인용"],
        rows=rows,
        source="evidence",
    )


def _require_royalty(result: ValuationResult) -> None:
    if result.royalty is None:
        raise ValueError("로열티공제법 결과가 없습니다. 평가 입력에 royalty를 넣으세요")


def royalty_rate_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    _require_royalty(result)
    t = _trace_table("royalty_rate", "로열티율 산정", result, "royalty.")
    t.rows = [r for r in t.rows if "년 " not in r[0]]  # 연도별 행은 현금흐름 표에
    return t


def royalty_cashflow_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    _require_royalty(result)
    assert result.royalty is not None
    rows = [
        [
            str(r.period.year),
            money(r.revenue),
            money(r.royalty),
            money(r.tax),
            money(r.after_tax),
            f"{r.discount_factor:.4f}",
            money(r.pv),
        ]
        for r in result.royalty.table
    ]
    roy = result.royalty
    if roy.model == "model_2" and roy.pv_total is not None and roy.ip_validity is not None:
        rows.append(["현재가치 합계", "", "", "", "", "", money(roy.pv_total)])
        rows.append(["지식재산 유효성", "", "", "", "", "", f"{roy.ip_validity:.1%}"])
        rows.append(["기술가치", "", "", "", "", "", money(roy.value)])
    else:
        rows.append(["합계", "", "", "", "", "", money(roy.value)])
    return TableBlock(
        id="royalty_cashflow",
        title=f"로열티 수입과 현재가치 (단위: {inp.meta.currency_unit.value})",
        columns=["연도", "매출액", "로열티 수입", "법인세", "세후 로열티", "할인계수", "현재가치"],
        rows=rows,
        source="engine",
    )


def royalty_sensitivity_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    _require_royalty(result)
    assert result.royalty is not None
    rows = []
    for s in result.royalty.sensitivity:
        for p in s.points:
            shift = f"×{p.shift:g}" if s.shift_kind == "multiplier" else f"{p.shift:+.2%}"
            rows.append(
                [
                    s.label,
                    shift,
                    pct(p.parameter_value) if p.parameter_value is not None else "",
                    money(p.tech_value) if p.tech_value is not None else "계산 불가",
                ]
            )
    return TableBlock(
        id="royalty_sensitivity",
        title="로열티공제법 민감도",
        columns=["변수", "변화", "적용 값", "기술가치"],
        rows=rows,
        source="engine",
    )


def _require_rnpv(result: ValuationResult) -> None:
    if result.rnpv is None:
        raise ValueError("rNPV 결과가 없습니다. 평가 입력에 rnpv를 넣으세요")


def rnpv_probability_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    """개발 단계별 성공확률과 누적 성공확률."""
    _require_rnpv(result)
    assert result.rnpv is not None and inp.rnpv is not None
    rows = [
        [s.name, f"{s.years}년", pct(s.success_rate), s.source or inp.rnpv.probability_source or ""]
        for s in inp.rnpv.stages
    ]
    rows.append(["출시까지 누적 성공확률", "", pct(result.rnpv.cumulative_probability), ""])
    return TableBlock(
        id="rnpv_probability",
        title="개발 단계별 성공확률",
        columns=["단계", "기간", "성공확률", "출처"],
        rows=rows,
    )


def rnpv_cashflow_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    _require_rnpv(result)
    rnpv = result.rnpv
    assert rnpv is not None
    unit = inp.meta.currency_unit.value
    if rnpv.variant == "royalty":
        columns = [
            "연도", "단계", "경상로열티", "Front", "개발비용", "법인세", "현재가치",
            "승인확률", "위험조정 현재가치",
        ]  # fmt: skip
        rows = [
            [
                str(r.period.year),
                r.stage,
                money(r.running_royalty),
                money(r.front),
                money(r.development_cost),
                money(r.tax),
                money(r.pv),
                pct(r.approval_probability),
                money(r.risk_adjusted_pv),
            ]
            for r in rnpv.table
        ]
    else:
        columns = ["연도", "단계", "기술 현금흐름", "현재가치", "승인확률", "위험조정 현재가치"]
        rows = [
            [
                str(r.period.year),
                r.stage,
                money(r.cash_flow),
                money(r.pv),
                pct(r.approval_probability),
                money(r.risk_adjusted_pv),
            ]
            for r in rnpv.table
        ]
    pad = [""] * (len(columns) - 2)
    rows.append(["합계", *pad, money(rnpv.value)])
    return TableBlock(
        id="rnpv_cashflow",
        title=f"위험조정 현재가치 (단위: {unit})",
        columns=columns,
        rows=rows,
        source="engine",
    )


def cost_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    if result.cost is None:
        raise ValueError("원가접근법 결과가 없습니다. 평가 입력에 cost를 넣으세요")
    c = result.cost
    rows = [
        [i.name, money(i.amount), pct(i.target_share), f"{i.restatement:g}", money(i.cost)]
        for i in c.items
    ]
    rows += [
        ["원가", "", "", "", money(c.cost_base)],
        ["(+) 기회비용", "", "", "", money(c.opportunity_cost)],
        ["(−) 기능적 진부화", "", "", "", money(c.functional_obsolescence)],
        ["(−) 경제적 진부화", "", "", "", money(c.economic_obsolescence)],
        ["기술가치", "", "", "", money(c.value)],
    ]
    return TableBlock(
        id="cost",
        title=f"원가접근법 산정 (단위: {inp.meta.currency_unit.value})",
        columns=["항목", "금액", "대상기술 비중", "환산 배수", "원가"],
        rows=rows,
        source="engine",
    )


def conclusion_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    if result.conclusion is None:
        raise ValueError("복수 방법 결론이 없습니다. 평가 입력에 conclusion을 넣으세요")
    c = result.conclusion
    labels = {"weighted": "가중", "selected": "채택", "manual": "평가자 결정"}
    rows = [
        [o.method, money(o.value), pct(o.weight) if o.weight is not None else ""]
        for o in c.outcomes
    ]
    rows.append([f"최종 평가액 ({labels[c.method]})", money(c.value), ""])
    rows.append(["범위", f"{money(c.low)} ~ {money(c.high)}", ""])
    return TableBlock(
        id="conclusion",
        title="평가방법별 결과와 결론",
        columns=["평가방법", "기술가치", "가중치"],
        rows=rows,
        source="engine",
        note=f"결론 근거: {c.rationale}",
    )


def _require_in_kind(result: ValuationResult) -> None:
    if result.in_kind is None:
        raise ValueError("현물출자 정보가 없습니다. 평가 입력에 in_kind를 넣으세요")


def in_kind_summary_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    _require_in_kind(result)
    ik, ikin = result.in_kind, inp.in_kind
    assert ik is not None and ikin is not None
    route = {
        "establishment": "회사 설립 (상법 제299조의2)",
        "new_shares": "신주발행 (상법 제422조)",
    }
    rows = [
        ["출자 방식", route[ikin.route]],
        ["출자자", ikin.contributor or ""],
        ["출자 대상 회사", ikin.company or ""],
        ["출자 가액", money(ik.contribution_amount)],
        ["평가액 (최종)", money(ik.concluded_value)],
        ["보수적 하한", f"{money(ik.conservative_value)} ({ik.conservative_basis})"],
        ["평가액 ÷ 출자 가액", f"{ik.coverage:.2f}배"],
        ["보수적 하한 ÷ 출자 가액", f"{ik.conservative_coverage:.2f}배"],
    ]
    if ik.price_per_share is not None:
        rows.append(["주당 출자 가액", money(ik.price_per_share)])
    return TableBlock(
        id="in_kind_summary",
        title=f"출자 가액과 평가액 비교 (단위: {inp.meta.currency_unit.value})",
        columns=["항목", "내용"],
        rows=rows,
        source="engine",
        note="보수적 하한: 방법별 결과·민감도·시나리오 결과 중 가장 낮은 값",
    )


def in_kind_checks_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    _require_in_kind(result)
    assert result.in_kind is not None
    label = {"error": "오류", "warning": "주의", "info": "참고"}
    rows = [[label[c.severity], c.code, c.message] for c in result.in_kind.checks]
    if not rows:
        rows = [["통과", "", "출자 가액이 보수적 하한 이내이며 필수 분석을 모두 갖췄습니다"]]
    return TableBlock(
        id="in_kind_checks",
        title="과대평가 방지 점검",
        columns=["판정", "코드", "내용"],
        rows=rows,
        source="engine",
    )


def scenarios_table(inp: ValuationInput, result: ValuationResult) -> TableBlock:
    rows = [
        [
            sc.name,
            sc.description or "",
            money(sc.tech_value),
            f"{sc.economic_life:.2f}",
            pct(sc.discount_rate),
            pct(sc.contribution),
        ]
        for sc in result.scenarios
    ]
    return TableBlock(
        id="scenarios",
        title="시나리오 분석 (기술요소법)",
        columns=["시나리오", "설명", "기술가치", "수명(년)", "할인율", "기술기여도"],
        rows=rows,
        source="engine",
    )


BUILDERS: dict[str, Callable[[ValuationInput, ValuationResult], TableBlock]] = {
    "life": life_table,
    "discount": discount_table,
    "contribution": contribution_table,
    "cashflow": cashflow_table,
    "market_size": market_size_table,
    "revenue_costs": revenue_costs_table,
    "sensitivity_one_way": sensitivity_one_way,
    "sensitivity_two_way": sensitivity_two_way,
    "assumptions": assumptions_table,
    "royalty_rate": royalty_rate_table,
    "royalty_cashflow": royalty_cashflow_table,
    "royalty_sensitivity": royalty_sensitivity_table,
    "rnpv_probability": rnpv_probability_table,
    "rnpv_cashflow": rnpv_cashflow_table,
    "cost": cost_table,
    "conclusion": conclusion_table,
    "in_kind_summary": in_kind_summary_table,
    "in_kind_checks": in_kind_checks_table,
    "scenarios": scenarios_table,
}
